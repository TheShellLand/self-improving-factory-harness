"""Consistent vault/Git capture and isolated restore without execution startup."""
from contextlib import ExitStack, contextmanager
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import sqlite3
import stat
import tempfile
import time
from typing import Any, Literal
from uuid import UUID, uuid4

import git
from pydantic import BaseModel, ConfigDict, Field, model_validator

from core.database import DatabaseClient
from core.database_fence import DatabaseFenceClient
from core.gatekeeper import GitClient
from core.proposal_verification import ProposalCheckoutClient
from core.signals import SignalPulse
from core.strategy import StrategyProposal
from core.strategy_activation import StrategySnapshotClient
from core.vault import Vault


class BackupConfig:
    def __init__(self, application_revision=None, *, max_artifact_bytes=256 * 1024 * 1024,
                 max_total_bytes=512 * 1024 * 1024, max_refs=10000, timeout=60):
        if application_revision is not None and (not isinstance(application_revision, str) or not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", application_revision)):
            raise ValueError("The host application revision is required")
        for value in (max_artifact_bytes, max_total_bytes, max_refs, timeout):
            if type(value) is not int or value <= 0:
                raise ValueError("Backup budgets must be positive integers")
        self.application_revision = application_revision
        self.max_artifact_bytes, self.max_total_bytes = max_artifact_bytes, max_total_bytes
        self.max_refs, self.timeout = max_refs, timeout


class ArtifactRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    size: int = Field(gt=0)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class RepositoryRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    original: str
    artifact: str = Field(pattern=r"^repository-[0-9]+\.bundle$")
    head_sha: str = Field(pattern=r"^[0-9a-f]{40}$")
    head_ref: str | None
    refs: dict[str, str]
    required_commits: list[str]

    @model_validator(mode="after")
    def valid_repository(self):
        if not Path(self.original).is_absolute() or "\0" in self.original:
            raise ValueError("Repository identity must be absolute")
        if self.head_ref is not None and (not self.head_ref.startswith("refs/heads/") or self.refs.get(self.head_ref) != self.head_sha):
            raise ValueError("Recorded HEAD and branch disagree")
        if (not self.required_commits or len(set(self.required_commits)) != len(self.required_commits)
                or any(not re.fullmatch(r"[0-9a-f]{40}", value) for value in self.required_commits)
                or self.head_sha not in self.required_commits):
            raise ValueError("Required commit inventory is malformed")
        for name, value in self.refs.items():
            if (not name.startswith("refs/") or ".." in PurePosixPath(name).parts
                    or PurePosixPath(name).as_posix() != name or any(ord(char) < 32 for char in name)
                    or any(char in name for char in "~^:?*[\\") or not re.fullmatch(r"[0-9a-f]{40}", value)):
                raise ValueError("Reference inventory is malformed")
        return self


class BackupManifest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    format: Literal["sifh-backup-v1"]
    backup_id: str
    captured_at_utc: str
    actor: str = Field(min_length=1)
    reason: str = Field(min_length=1)
    application_revision: str = Field(pattern=r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")
    schema_version: int = Field(ge=0)
    database: Literal["vault.db"]
    artifacts: dict[str, ArtifactRecord]
    repositories: list[RepositoryRecord]
    counts: dict[str, int]
    unresolved_sessions: list[str]
    unresolved_proposals: list[str]
    strategy_versions: list[int]
    knowledge_versions: list[int]
    stop_evidence: list[dict[str, Any]]

    @model_validator(mode="after")
    def valid_inventory(self):
        if str(UUID(self.backup_id)) != self.backup_id:
            raise ValueError("Canonical backup identity required")
        captured = datetime.fromisoformat(self.captured_at_utc)
        if captured.utcoffset() != timezone.utc.utcoffset(captured):
            raise ValueError("Capture timestamp must be UTC")
        expected = [self.database, *(repository.artifact for repository in self.repositories)]
        if (len(set(expected)) != len(expected) or set(expected) != set(self.artifacts)
                or len({item.original for item in self.repositories}) != len(self.repositories)
                or any(type(value) is not int or value < 0 for value in self.counts.values())):
            raise ValueError("Backup inventory is inconsistent")
        return self


class BackupFilesystemClient:
    def __init__(self, config):
        self.config = config

    @staticmethod
    def relative(value):
        if (not isinstance(value, str) or not value or "\\" in value or "\0" in value
                or PurePosixPath(value).is_absolute() or ".." in PurePosixPath(value).parts
                or PurePosixPath(value).as_posix() != value or value == "."):
            raise ValueError("Unsafe backup artifact path")
        return PurePosixPath(value)

    def read(self, root, name, *, limit=None):
        relative = self.relative(name)
        path = Path(root)
        for part in relative.parts:
            path = path / part
            if path.is_symlink():
                raise ValueError("Backup artifacts cannot traverse symlinks")
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError("Backup artifacts must be regular files")
            data = stream.read((limit or self.config.max_artifact_bytes) + 1)
        if len(data) > (limit or self.config.max_artifact_bytes):
            raise ValueError("Backup artifact exceeds the configured budget")
        return data

    @staticmethod
    def write_json(path, value):
        Path(path).write_text(json.dumps(value, sort_keys=True, indent=2, allow_nan=False), encoding="utf-8")
        Path(path).chmod(0o600)

    @contextmanager
    def staging(self, destination):
        destination = Path(destination).parent.resolve() / Path(destination).name
        destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if destination.name.startswith(".sifh-incomplete-"):
            raise ValueError("Reserved staging destination name")
        with DatabaseFenceClient(destination.parent / ("." + destination.name + ".publish")).exclusive():
            if destination.exists() or destination.is_symlink():
                raise FileExistsError("Backup/restore destination already exists")
            staging = Path(tempfile.mkdtemp(prefix=".sifh-incomplete-", dir=destination.parent))
            try:
                yield staging
                if destination.exists() or destination.is_symlink():
                    raise FileExistsError("Destination became occupied before publication")
                os.rename(staging, destination)
            except BaseException as error:
                self.write_json(staging / "FAILURE.json", {"status": "INCOMPLETE", "error_type": type(error).__name__})
                raise


class BackupEvidenceClient:
    def __init__(self, config):
        self.config = config
        self.files = BackupFilesystemClient(config)

    @staticmethod
    def _operator(actor, reason):
        if not isinstance(actor, str) or not actor.strip() or not isinstance(reason, str) or not reason.strip():
            raise ValueError("Backup/restore requires a host operator and reason")

    @staticmethod
    def _json(data):
        def invalid(value):
            raise ValueError("Nonfinite backup metadata")
        return json.loads(data, object_pairs_hook=StrategyProposal.unique_object, parse_constant=invalid)

    @contextmanager
    def _readonly(self, path):
        connection = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)
        connection.row_factory = sqlite3.Row
        try:
            yield connection
        finally:
            connection.close()

    @staticmethod
    def _state(connection):
        if connection.execute("PRAGMA user_version").fetchone()[0] != 2:
            raise ValueError("Unsupported vault schema version")
        if connection.execute("PRAGMA integrity_check").fetchall()[0][0] != "ok" or connection.execute("PRAGMA foreign_key_check").fetchone():
            raise ValueError("Captured database failed integrity or foreign-key checks")
        tables = [row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        counts = {name: connection.execute('SELECT COUNT(*) FROM "' + name.replace('"', '""') + '"').fetchone()[0]
                  for name in tables}
        if connection.execute("SELECT 1 FROM commit_proposals p LEFT JOIN agent_sessions s USING(session_id) WHERE s.session_id IS NULL").fetchone():
            raise ValueError("Proposal session linkage is missing")
        for row in connection.execute("SELECT policy, policy_hash FROM goal_acceptance"):
            if ProposalCheckoutClient.digest(BackupEvidenceClient._json(row[0])) != row[1]:
                raise ValueError("Goal policy evidence is corrupt")
        for row in connection.execute("SELECT * FROM proposal_verifications"):
            record = BackupEvidenceClient._json(row["evidence"])
            if (ProposalCheckoutClient.digest(record) != row["evidence_hash"]
                    or ProposalCheckoutClient.digest(record["snapshot"]) != row["manifest_hash"]
                    or record["session_id"] != row["session_id"] or record["verification_id"] != row["verification_id"]):
                raise ValueError("Proposal verification evidence is corrupt")
        for row in connection.execute("SELECT snapshot, snapshot_hash FROM strategy_snapshots"):
            if StrategySnapshotClient.digest(StrategySnapshotClient.encoded(BackupEvidenceClient._json(row[0]))) != row[1]:
                raise ValueError("Strategy snapshot is corrupt")
        active = StrategySnapshotClient._active(connection)
        return {"schema_version": connection.execute("PRAGMA user_version").fetchone()[0], "counts": counts,
                "unresolved_sessions": [row[0] for row in connection.execute("SELECT session_id FROM agent_sessions WHERE status = 'RUNNING' ORDER BY session_id")],
                "unresolved_proposals": [row[0] for row in connection.execute("SELECT proposal_id FROM commit_proposals WHERE status = 'PREPARED' ORDER BY proposal_id")],
                "strategy_versions": [row[0] for row in connection.execute("SELECT version FROM strategy_snapshots ORDER BY version")],
                "knowledge_versions": [row[0] for row in connection.execute("SELECT version_number FROM knowledge_updates ORDER BY update_id")],
                "accepted_strategy": active}

    @classmethod
    def _proposals(cls, connection):
        groups = {}
        for row in connection.execute("SELECT p.*, e.snapshot FROM commit_proposals p LEFT JOIN proposal_evidence e USING(proposal_id)"):
            if row["snapshot"] is None:
                if row["status"] in ("APPLIED", "PREPARED"):
                    raise ValueError("Applied or unresolved proposal lacks repository evidence")
                continue
            snapshot = cls._json(row["snapshot"])
            repository = snapshot["repository"]
            groups.setdefault(repository, []).append((dict(row), snapshot))
            identifier = snapshot.get("verification_id")
            if identifier is not None:
                linked = connection.execute("SELECT v.* FROM proposal_verification_links l JOIN proposal_verifications v USING(verification_id) WHERE l.proposal_id = ?", (row["proposal_id"],)).fetchone()
                expected = {key: value for key, value in snapshot.items() if key != "verification_id"}
                if (linked is None or linked["verification_id"] != identifier or linked["session_id"] != row["session_id"]
                        or linked["manifest_hash"] != ProposalCheckoutClient.digest(expected)
                        or cls._json(linked["evidence"])["decision"] != "ACCEPTED"):
                    raise ValueError("Verified proposal linkage is corrupt")
        return groups

    def _refs(self, repository):
        lines = repository.repo.git.for_each_ref("--format=%(refname) %(objectname)", count=self.config.max_refs + 1,
                                                  kill_after_timeout=self.config.timeout).splitlines()
        if len(lines) > self.config.max_refs:
            raise ValueError("Repository reference budget exceeded")
        return dict(line.split(" ", 1) for line in lines)

    @staticmethod
    def _git_environment(template):
        return {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_ATTR_NOSYSTEM": "1",
                "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "core.hooksPath", "GIT_CONFIG_VALUE_0": os.devnull,
                "GIT_TEMPLATE_DIR": str(template)}

    def _bundle(self, repository, proposals, staging, index, backup_id, original):
        if repository.is_dirty() or repository.get_last_commit() is None:
            raise ValueError("Backup requires a clean committed repository")
        refs, head = self._refs(repository), repository.get_last_commit()
        head_ref = None if repository.repo.head.is_detached else repository.repo.head.reference.path
        required = {head}
        for row, snapshot in proposals:
            if snapshot["before_sha"]:
                required.add(snapshot["before_sha"])
            if row["status"] == "APPLIED":
                if not row["commit_sha"]:
                    raise ValueError("Applied proposal has no commit identity")
                required.add(row["commit_sha"])
                mapped = deepcopy(snapshot)
                mapped["repository"] = str(repository.root)
                repository.verify_commit_snapshot(mapped, row["commit_sha"])
        for value in required:
            repository.require_commit(value)
        artifact = f"repository-{index}.bundle"
        with tempfile.TemporaryDirectory(prefix="sifh-bundle-") as temporary:
            template = Path(temporary) / "empty-template"
            template.mkdir()
            environment = self._git_environment(template)
            isolated = git.Repo.init(Path(temporary) / "repository", bare=True, object_format="sha1", env=environment)
            try:
                isolated.git.update_environment(**environment)
                if refs:
                    isolated.git.fetch("--no-write-fetch-head", str(repository.root), "+refs/*:refs/*", kill_after_timeout=self.config.timeout)
                for number, sha in enumerate(sorted(required)):
                    isolated.git.fetch("--no-write-fetch-head", str(repository.root),
                        f"{sha}:refs/sifh-backup/{backup_id}/required-{number}", kill_after_timeout=self.config.timeout)
                isolated.git.bundle("create", str(staging / artifact), "--all", kill_after_timeout=self.config.timeout)
                isolated.git.bundle("verify", str(staging / artifact), kill_after_timeout=self.config.timeout)
            finally:
                isolated.close()
        (staging / artifact).chmod(0o600)
        return RepositoryRecord(original=original, artifact=artifact, head_sha=head, head_ref=head_ref,
                                refs=refs, required_commits=sorted(required))

    def read_manifest(self, directory):
        root = Path(directory)
        if root.is_symlink() or root.name.startswith(".sifh-incomplete-") or (root / "FAILURE.json").exists():
            raise ValueError("Incomplete or linked backup cannot be restored")
        root = root.resolve(strict=True)
        raw = self.files.read(root, "manifest.json", limit=4 * 1024 * 1024)
        manifest = BackupManifest.model_validate(self._json(raw))
        total = 0
        for name, expected in manifest.artifacts.items():
            data = self.files.read(root, name)
            total += len(data)
            if total > self.config.max_total_bytes or len(data) != expected.size or hashlib.sha256(data).hexdigest() != expected.sha256:
                raise ValueError("Backup artifact digest or size mismatch")
        return root, manifest, hashlib.sha256(raw).hexdigest()


class BackupClient(BackupEvidenceClient):
    def __init__(self, database_path, stop_client, config):
        super().__init__(config)
        self.database = DatabaseClient(database_path)
        self.stop = stop_client
        if Path(stop_client.database.config.database_path).resolve() != self.database.config.database_path.resolve():
            raise ValueError("Stop verification and backup must use the same vault")

    def _locations(self, connection, originals):
        result = {}
        for original in originals:
            rows = connection.execute("SELECT restored_repository FROM restore_mappings WHERE original_repository = ?",
                                      (original,)).fetchall()
            if not rows:
                result[original] = original
                continue
            targets = {str(Path(row[0]).resolve()) for row in rows
                       if Path(row[0]).resolve().is_relative_to(self.database.config.database_path.parent.resolve())}
            if len(targets) != 1:
                raise ValueError("An unambiguous audited repository mapping for this vault is required")
            result[original] = targets.pop()
        return result

    def capture(self, destination, *, actor, reason):
        self._operator(actor, reason)
        if self.config.application_revision is None:
            raise ValueError("Capture requires the host application revision")
        with self.database.connect() as connection:
            if connection.execute("PRAGMA page_count").fetchone()[0] * connection.execute("PRAGMA page_size").fetchone()[0] > self.config.max_artifact_bytes:
                raise ValueError("Source database exceeds the capture budget")
            initial = self._proposals(connection)
            locations = self._locations(connection, initial)
        repositories = {}
        try:
            for name in sorted(initial):
                repositories[name] = GitClient(locations[name])
            with ExitStack() as locks:
                for repository in repositories.values():
                    locks.enter_context(repository.exclusive())
                locks.enter_context(self.database.frozen())
                with self.database.connect() as connection:
                    proposals = self._proposals(connection)
                    if set(proposals) != set(repositories) or self._locations(connection, proposals) != locations:
                        raise RuntimeError("Repository inventory changed before capture exclusion")
                    sessions = [row[0] for row in connection.execute("SELECT session_id FROM agent_sessions ORDER BY session_id")]
                stop_evidence = [deepcopy(locks.enter_context(self.stop.inspection_guard(session))) for session in sessions]
                backup_id = str(uuid4())
                with self.files.staging(destination) as staging:
                    target = sqlite3.connect(staging / "vault.db")
                    deadline = time.monotonic() + self.config.timeout
                    def progress(status, remaining, total):
                        if time.monotonic() >= deadline:
                            raise TimeoutError("Database backup deadline exceeded")
                    try:
                        with self.database.connect() as source:
                            source.backup(target, pages=256, progress=progress, sleep=0.01)
                    finally:
                        target.close()
                    (staging / "vault.db").chmod(0o600)
                    records = [self._bundle(repository, proposals[name], staging, index, backup_id, name)
                               for index, (name, repository) in enumerate(repositories.items())]
                    with self._readonly(staging / "vault.db") as captured:
                        state = self._state(captured)
                    artifacts, total = {}, 0
                    for name in ("vault.db", *(record.artifact for record in records)):
                        data = self.files.read(staging, name)
                        total += len(data)
                        if total > self.config.max_total_bytes:
                            raise ValueError("Backup total budget exceeded")
                        artifacts[name] = ArtifactRecord(size=len(data), sha256=hashlib.sha256(data).hexdigest())
                    manifest = BackupManifest(format="sifh-backup-v1", backup_id=backup_id,
                        captured_at_utc=datetime.now(timezone.utc).isoformat(), actor=actor, reason=reason,
                        application_revision=self.config.application_revision, database="vault.db", artifacts=artifacts,
                        repositories=records, stop_evidence=stop_evidence,
                        **{key: value for key, value in state.items() if key != "accepted_strategy"})
                    self.files.write_json(staging / "manifest.json", manifest.model_dump())
                return manifest.model_dump()
        finally:
            for repository in repositories.values():
                repository.repo.close()


class BackupRestoreClient(BackupEvidenceClient):
    def _restore_repository(self, backup_root, record, destination, backup_id):
        template = destination.parent / "empty-template"
        template.mkdir(exist_ok=True)
        environment = self._git_environment(template)
        repository = git.Repo.init(destination, object_format="sha1", env=environment)
        try:
            repository.git.update_environment(**environment)
            repository.git.fetch("--no-write-fetch-head", str(backup_root / record.artifact), "+refs/*:refs/*",
                                 kill_after_timeout=self.config.timeout)
            if record.head_ref is None:
                repository.head.reference = repository.commit(record.head_sha)
            else:
                repository.head.reference = git.Head(repository, record.head_ref)
            repository.head.reset(record.head_sha, index=True, working_tree=True)
        finally:
            repository.close()
        result = GitClient(destination)
        try:
            return self._verify_restored_repository(result, record, backup_id)
        except BaseException:
            result.repo.close()
            raise

    def _verify_restored_repository(self, result, record, backup_id):
        actual = self._refs(result)
        if any(actual.get(name) != value for name, value in record.refs.items()):
            raise ValueError("Restored original references do not match")
        for name in actual.keys() - record.refs.keys():
            if not name.startswith(f"refs/sifh-backup/{backup_id}/") or actual[name] not in record.required_commits:
                raise ValueError("Unexpected restored reference")
        for sha in record.required_commits:
            result.require_commit(sha)
        if result.get_last_commit() != record.head_sha or result.is_dirty():
            raise ValueError("Restored Git objects or checkout differ from the manifest")
        return result

    def restore(self, directory, destination, *, actor, reason):
        self._operator(actor, reason)
        root, manifest, manifest_digest = self.read_manifest(directory)
        destination = Path(destination).parent.resolve() / Path(destination).name
        with self.files.staging(destination) as staging:
            data = self.files.read(root, manifest.database)
            expected_database = manifest.artifacts[manifest.database]
            if len(data) != expected_database.size or hashlib.sha256(data).hexdigest() != expected_database.sha256:
                raise ValueError("Backup database changed during restore")
            (staging / "vault.db").write_bytes(data)
            (staging / "vault.db").chmod(0o600)
            repository_directory = staging / "repositories"
            repository_directory.mkdir(mode=0o700)
            restored = {}
            try:
                for number, record in enumerate(manifest.repositories):
                    # Copy and recheck the exact bundle bytes before Git consumes
                    # them; source backup mutation cannot change the imported data.
                    bundle = self.files.read(root, record.artifact)
                    expected = manifest.artifacts[record.artifact]
                    if len(bundle) != expected.size or hashlib.sha256(bundle).hexdigest() != expected.sha256:
                        raise ValueError("Backup bundle changed during restore")
                    (staging / record.artifact).write_bytes(bundle)
                    (staging / record.artifact).chmod(0o600)
                    restored[record.original] = self._restore_repository(staging, record,
                        repository_directory / f"repository-{number}", manifest.backup_id)
                with self._readonly(staging / "vault.db") as connection:
                    state = self._state(connection)
                    proposals = self._proposals(connection)
                    if set(proposals) != set(restored):
                        raise ValueError("Restored repository linkage differs")
                    for key in ("schema_version", "counts", "unresolved_sessions", "unresolved_proposals", "strategy_versions", "knowledge_versions"):
                        if state[key] != getattr(manifest, key):
                            raise ValueError("Restored database inventory differs from the manifest")
                    for original, items in proposals.items():
                        record = next(record for record in manifest.repositories if record.original == original)
                        required = {record.head_sha}
                        for proposal, snapshot in items:
                            if snapshot["before_sha"]:
                                required.add(snapshot["before_sha"])
                            if proposal["status"] == "APPLIED":
                                required.add(proposal["commit_sha"])
                        if required != set(record.required_commits):
                            raise ValueError("Required revision inventory differs from database evidence")
                        for proposal, snapshot in items:
                            if proposal["status"] == "APPLIED":
                                mapped = deepcopy(snapshot)
                                mapped["repository"] = str(restored[original].root)
                                restored[original].verify_commit_snapshot(mapped, proposal["commit_sha"])
                mapping = {record.original: str(destination / "repositories" / f"repository-{number}")
                           for number, record in enumerate(manifest.repositories)}
                # Validation above is read-only. This explicit host mapping is
                # an additional audit operation, not a rewrite of old evidence.
                database = DatabaseClient(staging / "vault.db")
                with database.connect() as connection:
                    connection.execute("BEGIN IMMEDIATE")
                    for original, target in mapping.items():
                        mapping_id = str(uuid4())
                        connection.execute("INSERT INTO restore_mappings VALUES (?, ?, ?, ?, ?, ?, ?)",
                            (mapping_id, manifest.backup_id, manifest_digest, original, target, actor, reason))
                        Vault._record(connection, SignalPulse(source_agent="backup-restore", action_type="OBSERVATION",
                            payload={"operation": "map_repository", "mapping_id": mapping_id, "backup_id": manifest.backup_id,
                                     "manifest_sha256": manifest_digest, "original_repository": original,
                                     "restored_repository": target, "actor": actor, "reason": reason}))
                with self._readonly(staging / "vault.db") as connection:
                    after_mapping = self._state(connection)
                expected_counts = dict(state["counts"])
                expected_counts["restore_mappings"] += len(mapping)
                expected_counts["trace_signals"] += len(mapping)
                if after_mapping["counts"] != expected_counts or any(after_mapping[key] != state[key] for key in
                        ("unresolved_sessions", "unresolved_proposals", "strategy_versions", "knowledge_versions", "accepted_strategy")):
                    raise ValueError("Restore mapping changed captured execution or configuration state")
                report = {"status": "VERIFIED", "backup_id": manifest.backup_id, "manifest_sha256": manifest_digest,
                          "validated_state_before_mapping": state, "repository_mapping": mapping,
                          "validated_state_after_mapping": after_mapping,
                          "required_commits": {record.original: record.required_commits for record in manifest.repositories},
                          "additional_mapping_audit_records": len(mapping), "execution_started": False}
                self.files.write_json(staging / "restore-report.json", report)
                self.files.write_json(staging / "backup-manifest.json", manifest.model_dump())
            finally:
                for repository in restored.values():
                    repository.repo.close()
        return report
