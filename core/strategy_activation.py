"""Host-authorized activation of exact snapshots with transactional restoration."""
from copy import deepcopy
import hashlib
import io
import json
import os
from pathlib import Path
import stat
import tempfile
import zipfile

from core.database import DatabaseClient
from core.evaluation_evidence import EvaluationEvidenceClient
from core.signals import SignalPulse
from core.strategy import StrategyProposal
from core.vault import Vault


class StrategyActivationConfig:
    def __init__(self, *, max_evidence_bytes=64 * 1024 * 1024, suite="text-v1"):
        if type(max_evidence_bytes) is not int or max_evidence_bytes <= 0:
            raise ValueError("Evidence budget must be a positive integer")
        if suite != "text-v1":
            raise ValueError("Unsupported activation policy")
        self.max_evidence_bytes = max_evidence_bytes
        self.suite = suite


class StrategySnapshotClient:
    def __init__(self, database_path, *, config=None, authorize_evidence=None):
        self.database = DatabaseClient(database_path)
        self.config = config if config is not None else StrategyActivationConfig()
        self.authorize_evidence = authorize_evidence

    @staticmethod
    def encoded(snapshot):
        if not isinstance(snapshot, dict):
            raise ValueError("Strategy snapshot must be a JSON object")
        StrategyProposal(logic_description="Accepted snapshot", prompt_weights=snapshot)
        return json.dumps(snapshot, sort_keys=True, allow_nan=False)

    @staticmethod
    def digest(encoded):
        return hashlib.sha256(encoded.encode()).hexdigest()

    @staticmethod
    def _identity(operation_id):
        if not isinstance(operation_id, str) or not operation_id.strip():
            raise ValueError("A stable operation identity is required")

    @classmethod
    def _active(cls, connection):
        row = connection.execute("SELECT s.* FROM strategy_pointer p "
                                 "JOIN strategy_snapshots s USING(version) WHERE singleton = 1").fetchone()
        if row is None:
            if connection.execute("SELECT 1 FROM strategy_snapshots").fetchone():
                raise ValueError("Accepted strategy pointer is missing; execution blocked")
            return None
        snapshot = json.loads(row["snapshot"], object_pairs_hook=StrategyProposal.unique_object)
        if cls.digest(cls.encoded(snapshot)) != row["snapshot_hash"]:
            raise ValueError("Accepted strategy snapshot is corrupt; execution blocked")
        return {"version": row["version"], "hash": row["snapshot_hash"], "snapshot": snapshot,
                "kind": row["kind"]}

    def active(self):
        with self.database.connect() as connection:
            return self._active(connection)

    def initialize(self, snapshot, *, expected_legacy_update_id=0):
        """Explicit host migration to snapshot mode, never automatic reflection adoption."""
        encoded = self.encoded(snapshot)
        with self.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if self._active(connection) is not None:
                raise ValueError("Snapshot mode is already initialized")
            if connection.execute("SELECT 1 FROM agent_sessions WHERE status = 'RUNNING'").fetchone():
                raise ValueError("Stop execution before initializing snapshot mode")
            cursor = connection.execute("SELECT COALESCE(MAX(update_id), 0) FROM knowledge_updates").fetchone()[0]
            if type(expected_legacy_update_id) is not int or cursor != expected_legacy_update_id:
                raise ValueError("Legacy configuration changed before initialization")
            connection.execute("INSERT INTO strategy_snapshots VALUES (0, 'INITIAL', NULL, 'INITIAL', ?, ?, ?, NULL, NULL)",
                               (encoded, self.digest(encoded), self.digest(encoded)))
            connection.execute("INSERT INTO strategy_pointer VALUES (1, 0)")
            Vault._record(connection, SignalPulse(source_agent="strategy-activation", action_type="REFLECTION",
                payload={"operation_id": "INITIAL", "version": 0, "snapshot_hash": self.digest(encoded),
                         "legacy_update_id": cursor, "kind": "INITIAL"}))
        return self.active()

    def _retain(self, directory):
        """Verify a private copy; retain those exact bytes atomically in SQLite."""
        root = Path(directory).resolve(strict=True)
        total = 0
        files = {}
        def read(name):
            nonlocal total
            if not isinstance(name, str) or Path(name).name != name or name in ("", ".", ".."):
                raise ValueError("Unsafe evidence path")
            descriptor = os.open(root / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(descriptor, "rb") as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    raise ValueError("Evidence must be regular files")
                data = stream.read(self.config.max_evidence_bytes - total + 1)
            total += len(data)
            if total > self.config.max_evidence_bytes:
                raise ValueError("Evaluation evidence exceeds budget")
            files[name] = data
            return data
        manifest = json.loads(read("manifest.json"), object_pairs_hook=StrategyProposal.unique_object)
        if not isinstance(manifest, dict) or manifest.get("suite") != self.config.suite:
            raise ValueError("Evaluation policy changed")
        for name in manifest["artifacts"]:
            if name == "manifest.json":
                raise ValueError("Invalid evidence inventory")
            read(name)
        with tempfile.TemporaryDirectory(prefix="smelt-activation-") as temporary:
            staging = Path(temporary)
            for name, data in files.items():
                (staging / name).write_bytes(data)
            report = EvaluationEvidenceClient().verify(staging)
        if report.get("decision") != "IMPROVEMENT":
            raise ValueError("Only a verified IMPROVEMENT may activate a strategy")
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_STORED) as archive:
            for name, data in sorted(files.items()):
                archive.writestr(name, data)
        return manifest, buffer.getvalue()

    def _existing(self, connection, operation_id, request_hash):
        row = connection.execute("SELECT version, request_hash FROM strategy_snapshots WHERE operation_id = ?",
                                 (operation_id,)).fetchone()
        if row is not None:
            if row["request_hash"] != request_hash:
                raise ValueError("Operation identity was reused for a different request")
            return row["version"]
        return None

    def _append(self, connection, operation_id, kind, snapshot, request_hash, evidence=None):
        active = self._active(connection)
        encoded = self.encoded(snapshot)
        version = active["version"] + 1
        evidence_hash = hashlib.sha256(evidence).hexdigest() if evidence is not None else None
        connection.execute("INSERT INTO strategy_snapshots VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (version, operation_id, active["version"], kind, encoded, self.digest(encoded), request_hash,
             evidence, evidence_hash))
        connection.execute("UPDATE strategy_pointer SET version = ? WHERE singleton = 1", (version,))
        Vault._record(connection, SignalPulse(source_agent="strategy-activation", action_type="REFLECTION",
            payload={"operation_id": operation_id, "version": version, "previous_version": active["version"],
                     "snapshot_hash": self.digest(encoded), "kind": kind, "evidence_hash": evidence_hash,
                     "policy": self.config.suite, "decision": "ACCEPTED"}))
        return version

    def activate(self, operation_id, expected_version, directory):
        self._identity(operation_id)
        request_hash = self.digest(json.dumps({"kind": "ACTIVATE", "expected_version": expected_version,
            "directory": str(Path(directory).absolute()), "policy": self.config.suite},
            sort_keys=True, allow_nan=False))
        try:
            with self.database.connect() as connection:
                existing = self._existing(connection, operation_id, request_hash)
                if existing is not None:
                    row = connection.execute("SELECT evidence, evidence_hash FROM strategy_snapshots "
                                             "WHERE operation_id = ?", (operation_id,)).fetchone()
                    if hashlib.sha256(row[0]).hexdigest() != row[1]:
                        raise ValueError("Retained activation evidence is corrupt")
                    with zipfile.ZipFile(io.BytesIO(row[0])) as archive:
                        saved = json.loads(archive.read("manifest.json"))
                    if self.authorize_evidence is None or self.authorize_evidence(saved) is not True:
                        raise PermissionError("Host execution-provenance authorization is required")
                    return existing
            manifest, evidence = self._retain(directory)
            if self.authorize_evidence is None or self.authorize_evidence(deepcopy(manifest)) is not True:
                raise PermissionError("Host execution-provenance authorization is required")
            baseline = self.encoded(manifest["strategies"]["baseline"])
            with self.database.connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                existing = self._existing(connection, operation_id, request_hash)
                if existing is not None:
                    return existing
                active = self._active(connection)
                if (type(expected_version) is not int or active is None or active["version"] != expected_version
                        or active["hash"] != self.digest(baseline)):
                    raise ValueError("Evaluated baseline is stale")
                return self._append(connection, operation_id, "ACTIVATE", manifest["strategies"]["candidate"],
                                    request_hash, evidence)
        except (ValueError, TypeError, KeyError, OSError) as error:
            Vault(self.database.config.database_path).record(SignalPulse(
                source_agent="strategy-activation", action_type="OBSERVATION",
                payload={"operation_id": operation_id, "decision": "REJECTED", "reason": type(error).__name__}))
            raise

    def restore(self, operation_id, expected_version, *, reason):
        """Restore the snapshot immediately preceding the named activation."""
        self._identity(operation_id)
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("A host restoration reason is required")
        if type(expected_version) is not int:
            raise ValueError("Expected version must be an integer")
        request_hash = self.digest(json.dumps({"kind": "RESTORE", "version": expected_version, "reason": reason},
                                             sort_keys=True, allow_nan=False))
        with self.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            existing = self._existing(connection, operation_id, request_hash)
            if existing is not None:
                return existing
            active = self._active(connection)
            if active is None or active["version"] != expected_version or active["kind"] != "ACTIVATE":
                raise ValueError("Restoration is stale or does not name an activation")
            row = connection.execute("SELECT prior.snapshot, prior.snapshot_hash FROM strategy_snapshots current "
                "JOIN strategy_snapshots prior ON prior.version = current.previous_version "
                "WHERE current.version = ?", (expected_version,)).fetchone()
            snapshot = json.loads(row[0], object_pairs_hook=StrategyProposal.unique_object)
            if self.digest(self.encoded(snapshot)) != row[1]:
                raise ValueError("Prior accepted snapshot is corrupt")
            version = self._append(connection, operation_id, "RESTORE", snapshot, request_hash)
            Vault._record(connection, SignalPulse(source_agent="strategy-activation", action_type="OBSERVATION",
                payload={"operation_id": operation_id, "restored_version": version, "reason": reason}))
            return version
