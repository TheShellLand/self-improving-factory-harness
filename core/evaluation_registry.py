"""Retain verified diagnostic scores without granting strategy activation."""
import hashlib
import json
from pathlib import Path

from core.evaluation_evidence import EvaluationEvidenceClient
from core.signals import SignalPulse
from core.strategy_activation import StrategySnapshotClient


class EvaluationRegistryClient:
    def __init__(self, vault):
        self.vault = vault

    def register(self, directory, *, actor, reason):
        if not actor or not reason:
            raise ValueError("Evaluation registration requires a host actor and reason")
        path = Path(directory) / "manifest.json"
        raw = path.read_bytes()
        report = EvaluationEvidenceClient().verify(directory)
        if report["decision"] == "INCONCLUSIVE" or path.read_bytes() != raw:
            raise ValueError("Only consistent complete comparison evidence can be registered")
        manifest = json.loads(raw)
        identifier = hashlib.sha256(raw).hexdigest()
        candidate = StrategySnapshotClient.encoded(manifest["strategies"]["candidate"])
        with self.vault.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if StrategySnapshotClient._active(connection) is None:
                raise ValueError("Initialize accepted snapshot mode before registering diagnostic candidates")
            if connection.execute("SELECT 1 FROM strategy_evaluations WHERE evaluation_id = ?", (identifier,)).fetchone():
                return identifier
            version = None
            for row in connection.execute("SELECT version_number, prompt_weights FROM knowledge_updates ORDER BY update_id DESC"):
                try:
                    if StrategySnapshotClient.encoded(json.loads(row["prompt_weights"])) == candidate:
                        version = row["version_number"]
                        break
                except (TypeError, ValueError):
                    continue
            if version is None:
                version = connection.execute("SELECT COALESCE(MAX(version_number), 0) + 1 FROM knowledge_updates").fetchone()[0]
                import time
                connection.execute("INSERT INTO knowledge_updates (applied_at, version_number, logic_description, prompt_weights) VALUES (?, ?, ?, ?)",
                    (time.time(), version, "Imported candidate from verified diagnostic comparison " + identifier, candidate))
            connection.execute("INSERT INTO strategy_evaluations VALUES (?, ?, ?, ?, ?)",
                               (identifier, version, json.dumps(report), raw.decode(), identifier))
            self.vault._record(connection, SignalPulse(source_agent="evaluation-registry", action_type="OBSERVATION",
                payload={"evaluation_id": identifier, "proposal_version": version, "decision": report["decision"],
                         "actor": actor, "reason": reason, "operation": "register_diagnostic_evaluation"}))
        return identifier
