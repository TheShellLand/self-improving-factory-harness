"""Trace live analysis of a retained failure into the fixed sixty-attempt suite."""
import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile

from core.config import PiAgentConfig
from core.database import DatabaseClient
from core.docker_provider import DockerProviderConfig
from core.evaluation_evidence import EvaluationEvidenceClient
from core.evaluation_runner import EvaluationRunner
from core.evolution import EvolutionEngine
from core.gatekeeper import GitClient
from core.pi_client import PiClient
from core.reflection_client import PiReflectionClient
from core.strategy_activation import StrategySnapshotClient
from core.vault import Vault
from scripts.check_strategy_refusal import StrategyRefusalCheck


class PrivatePiConfig(PiAgentConfig):
    def __init__(self, provider_config, operation_directory, *, timeout=180):
        super().__init__(provider=provider_config.provider, model=provider_config.model, timeout=timeout)
        self.provider_config = provider_config
        self.operation_directory = Path(operation_directory)
        self.definition = provider_config.encoded()
        self.agent_directory = None
        self.source_hashes = {name: hashlib.sha256(Path(name).read_bytes()).hexdigest() for name in
                              ("core/pi_client.py", "core/pi_runner.py", "core/pi_result.py", "core/config.py")}

    def verify(self):
        if self.provider_config.encoded() != self.definition:
            raise ValueError("Model definition drifted during comparison")
        for name, digest in self.source_hashes.items():
            if hashlib.sha256(Path(name).read_bytes()).hexdigest() != digest:
                raise ValueError("Client implementation drifted during comparison")
        if self.agent_directory is not None and (self.agent_directory / "models.json").read_bytes() != self.definition:
            raise ValueError("Runtime model definition drifted")

    def environment(self):
        self.verify()
        self.provider_config.credential()
        if self.agent_directory is None:
            raise ValueError("A private per-operation pi directory is required")
        values = super().environment()
        values.update(PI_CODING_AGENT_DIR=str(self.agent_directory), PI_OFFLINE="1", PI_SKIP_VERSION_CHECK="1")
        return values


class PrivatePiClient(PiClient):
    def __init__(self, config):
        super().__init__(config)
        self._operation_lock = asyncio.Lock()

    async def perform_action(self, action, params=None, *, on_event=None):
        async with self._operation_lock:
            self.config.verify()
            with tempfile.TemporaryDirectory(prefix="pi-", dir=self.config.operation_directory) as directory:
                self.config.agent_directory = Path(directory)
                model_path = self.config.agent_directory / "models.json"
                model_path.write_bytes(self.config.definition)
                model_path.chmod(0o600)
                try:
                    return await super().perform_action(action, params, on_event=on_event)
                finally:
                    try:
                        self.config.verify()
                    finally:
                        self.config.agent_directory = None


class LiveStrategyCheck:
    def __init__(self, args):
        self.args = args

    @staticmethod
    def selected_evidence(traces):
        selected = []
        for trace in traces:
            payload = json.loads(trace["payload"])
            event = payload.get("event", {})
            if (event.get("type") == "message_end" and event.get("message", {}).get("role") == "assistant"
                    or trace["action_type"] == "RESULT" and "success" in payload):
                selected.append(trace)
        if not selected:
            raise ValueError("No actual failure result or assistant response was retained")
        return selected

    async def run(self):
        root = Path(self.args.directory).resolve()
        root.mkdir(parents=True, exist_ok=False)
        operation_directory = root / "private-pi-operations"
        operation_directory.mkdir(mode=0o700)
        provider = DockerProviderConfig(self.args.provider, self.args.model, base_url=self.args.base_url,
                                        credential_name=self.args.credential_name, max_tokens=8192)
        config = PrivatePiConfig(provider, operation_directory)
        client = PrivatePiClient(config)
        with tempfile.TemporaryDirectory(dir=operation_directory) as directory:
            config.agent_directory = Path(directory)
            (config.agent_directory / "models.json").write_bytes(config.definition)
            version = subprocess.run([config.executable, "--version"], env=config.environment(),
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=10, check=True).stdout.decode().strip()
            config.agent_directory = None
        revision = GitClient(Path(__file__).resolve().parents[1]).get_last_commit()
        source = Path(self.args.source_vault).resolve(strict=True)
        source_hash = hashlib.sha256(source.read_bytes()).hexdigest()
        database = root / "analysis.db"
        original = sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)
        copied = sqlite3.connect(database)
        try:
            original.backup(copied)
        finally:
            copied.close()
            original.close()
        if hashlib.sha256(source.read_bytes()).hexdigest() != source_hash:
            raise ValueError("Source failure vault changed during read-only copy")
        DatabaseClient(database).initialize()
        vault = Vault(database)
        snapshots = StrategySnapshotClient(database)
        snapshots.initialize({})
        with vault.database.connect() as connection:
            sessions = connection.execute("SELECT session_id FROM agent_sessions WHERE status = 'FAILED'").fetchall()
            if len(sessions) != 1:
                raise ValueError("Select a source vault with one unambiguous failed attempt")
            session = sessions[0][0]
            issue = dict(connection.execute("SELECT i.* FROM issues i JOIN issue_runs r USING(issue_id) "
                                            "WHERE r.session_id = ?", (session,)).fetchone())
        reflection = PiReflectionClient(vault, client)
        selection = []
        def analyze(issue, traces):
            chosen = self.selected_evidence(traces)
            selection.extend(trace["signal_id"] for trace in chosen)
            return reflection(issue, chosen)
        version_number = None
        try:
            version_number = await EvolutionEngine(database, analyze).reflect_session_async(issue, session)
        finally:
            with vault.database.connect() as connection:
                analysis = {"source_vault_sha256": source_hash, "source_session_id": session,
                    "selected_signal_ids": selection, "proposal_version": version_number,
                    "pi_version": version, "source_revision": revision,
                    "provider_definition": provider.definition(), "client_source_hashes": config.source_hashes,
                    "private_agent_directory_per_operation": True,
                    "updates": [dict(row) for row in connection.execute("SELECT * FROM knowledge_updates")],
                    "signals": [dict(row) for row in connection.execute("SELECT * FROM trace_signals ORDER BY rowid")]}
            encoded = json.dumps(analysis, indent=2)
            if provider.credential() and provider.credential() in encoded:
                raise ValueError("Credential appeared in analysis evidence")
            (root / "analysis.json").write_text(encoded, encoding="utf-8")
        if version_number is None:
            raise ValueError("Analysis returned no proposal; retain this run and do not invent one")
        update = next(row for row in analysis["updates"] if row["version_number"] == version_number)
        candidate = json.loads(update["prompt_weights"])
        report = await EvaluationRunner(client, provenance={"source_revision": revision,
            "pi_version": version}).run(root / "comparison", {}, candidate)
        verified = EvaluationEvidenceClient().verify(root / "comparison")
        if verified != report or report["decision"] == "INCONCLUSIVE" or snapshots.active()["snapshot"] != {}:
            raise ValueError("Comparison evidence or baseline preservation failed")
        config.verify()
        if report["decision"] in ("REGRESSION", "NO_CHANGE"):
            StrategyRefusalCheck(root).run()
        result = {"source_session_id": session, "analysis_version": version_number, "report": report,
                  "accepted_strategy": snapshots.active(), "model_revision_limitation": "Provider model ID is not an immutable revision",
                  "comparison_manifest_sha256": hashlib.sha256((root / "comparison/manifest.json").read_bytes()).hexdigest()}
        (root / "result.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
        print(json.dumps(result))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory")
    parser.add_argument("--source-vault", required=True)
    parser.add_argument("--provider", required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--credential-name", required=True)
    asyncio.run(LiveStrategyCheck(parser.parse_args()).run())
