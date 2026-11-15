from copy import deepcopy
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
import threading
from unittest.mock import Mock, patch

from core.backup import BackupClient, BackupConfig, BackupRestoreClient
from core.commit_service import CommitService
from core.database import DatabaseClient
from core.database_fence import DatabaseFenceConfig
from core.evolution import EvolutionEngine
from core.execution_ownership import ExecutionConfig, ExecutionSupervisor
from core.execution_stop import ExecutionStopClient
from core.gatekeeper import GitClient
from core.recovery import RecoveryService
from core.strategy_activation import StrategySnapshotClient
from core.vault import Vault


class BackupFixture:
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.path = self.root / "source.db"
        DatabaseClient(self.path).initialize()
        self.vault = Vault(self.path)
        StrategySnapshotClient(self.path).initialize({"nested": {"keep": None}, "enabled": True})
        self.processes = Mock()
        self.processes.identity.return_value = {"boot": 1, "pid": 2, "birth": 3}
        self.processes.valid.return_value = True
        self.supervisor = ExecutionSupervisor(self.path, config=ExecutionConfig(self.path, host_id="backup-host"), processes=self.processes)
        self.stop = ExecutionStopClient(self.supervisor, docker=Mock())
        self.git = GitClient(self.root / "source-repo", create=True)
        self.addCleanup(self.git.repo.close)
        with self.git.repo.config_writer() as writer:
            writer.set_value("user", "name", "Fixture")
            writer.set_value("user", "email", "fixture@example.invalid")
        (self.git.root / "value.txt").write_text("baseline")
        self.git.repo.index.add(["value.txt"])
        self.git.repo.index.commit("Baseline")
        self.baseline = self.git.get_last_commit()
        self.service = CommitService(self.path, self.git, allow_unverified=True)
        self.vault.create_issue({"title": "applied", "description": "fixture"})
        _, session = self.vault.claim_next()
        with self.supervisor.execution(session):
            self.applied = self.service.apply(session, "Applied fixture", [{"filename": "value.txt", "content": "applied"}])
            self.vault.finish(session, True, "Applied fixture")
        # This disposable fixture intentionally retains an audit-referenced
        # commit that no ordinary branch can reach.
        self.git.repo.head.reset(self.baseline, index=True, working_tree=True)
        self.vault.create_issue({"title": "failed", "description": "fixture"})
        _, session = self.vault.claim_next()
        with self.supervisor.execution(session):
            self.vault.finish(session, False, "Fixture failure")
        evolution = EvolutionEngine(self.path)
        evolution._commit_knowledge_update("First fixture proposal", {"nested": {"keep": None}})
        evolution._commit_knowledge_update("Second fixture proposal", {"enabled": False})
        self.vault.create_issue({"title": "interrupted", "description": "fixture"})
        _, self.interrupted = self.vault.claim_next()
        class Crash(BaseException):
            pass
        with self.supervisor.execution(self.interrupted):
            with patch.object(self.git, "execute_proposed_commit", side_effect=Crash()):
                with self.assertRaises(Crash):
                    self.service.apply(self.interrupted, "Pending fixture", [{"filename": "value.txt", "content": "pending"}])
        with self.vault.database.connect() as connection:
            self.prepared = connection.execute("SELECT proposal_id FROM commit_proposals WHERE status = 'PREPARED'").fetchone()[0]
        self.config = BackupConfig("a" * 40, timeout=10)
        self.client = BackupClient(self.path, self.stop, self.config)
        self.restore = BackupRestoreClient(self.config)

    def fingerprint(self):
        return {"database": hashlib.sha256(self.path.read_bytes()).hexdigest(), "head": self.git.get_last_commit(),
                "index": hashlib.sha256(Path(self.git.repo.index.path).read_bytes()).hexdigest(),
                "files": {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in self.git.root.iterdir() if path.is_file()}}


class TestBackup(BackupFixture, unittest.TestCase):
    def test_capture_restore_preserves_ids_links_unresolved_state_and_unreachable_commit(self):
        before = self.fingerprint()
        manifest = self.client.capture(self.root / "backup", actor="operator", reason="capture fixture")
        self.assertEqual(self.fingerprint(), before)
        self.assertIn(self.applied, manifest["repositories"][0]["required_commits"])
        self.assertEqual(manifest["unresolved_sessions"], [self.interrupted])
        self.assertEqual(manifest["knowledge_versions"], [1, 2])
        report = self.restore.restore(self.root / "backup", self.root / "restored", actor="operator", reason="isolated restore")
        self.assertEqual(report["validated_state_before_mapping"]["counts"], manifest["counts"])
        self.assertEqual(report["validated_state_before_mapping"]["unresolved_proposals"], [self.prepared])
        target = GitClient(report["repository_mapping"][str(self.git.root)])
        self.addCleanup(target.repo.close)
        self.assertEqual(target.get_last_commit(), self.baseline)
        self.assertEqual(target.repo.commit(self.applied).hexsha, self.applied)
        self.assertTrue(any(ref.path.startswith("refs/sifh-backup/") and ref.commit.hexsha == self.applied for ref in target.repo.references))
        restored = DatabaseClient(self.root / "restored/vault.db")
        with restored.connect() as connection:
            self.assertEqual(connection.execute("SELECT status FROM agent_sessions WHERE session_id = ?", (self.interrupted,)).fetchone()[0], "RUNNING")
            snapshot = json.loads(connection.execute("SELECT snapshot FROM proposal_evidence WHERE proposal_id = ?", (self.prepared,)).fetchone()[0])
            self.assertEqual(snapshot["repository"], str(self.git.root))
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM restore_mappings").fetchone()[0], 1)
        self.assertIsNone(Vault(self.root / "restored/vault.db").claim_next())
        self.assertEqual(self.fingerprint(), before)

    def test_tampered_missing_invalid_and_unsafe_artifacts_refuse_without_destination(self):
        backup = self.root / "backup"
        self.client.capture(backup, actor="operator", reason="fixture")
        original = (backup / "manifest.json").read_bytes()
        before = self.fingerprint()
        cases = [lambda value: value.update(format="unknown"),
                 lambda value: value.update(unexpected=True),
                 lambda value: value["artifacts"].update({"../escape": value["artifacts"].pop("vault.db")}),
                 lambda value: value["artifacts"]["vault.db"].update(sha256="0" * 64)]
        for change in cases:
            value = json.loads(original)
            change(value)
            (backup / "manifest.json").write_text(json.dumps(value))
            with self.assertRaises((ValueError, OSError)):
                self.restore.restore(backup, self.root / "refused", actor="operator", reason="negative")
            self.assertFalse((self.root / "refused").exists())
            self.assertEqual(self.fingerprint(), before)
        (backup / "manifest.json").write_bytes(original)
        artifact = backup / "vault.db"
        saved = artifact.read_bytes()
        artifact.unlink()
        with self.assertRaises(OSError):
            self.restore.restore(backup, self.root / "refused", actor="operator", reason="missing")
        artifact.symlink_to(self.path)
        with self.assertRaises(ValueError):
            self.restore.restore(backup, self.root / "refused", actor="operator", reason="linked")
        artifact.unlink()
        artifact.write_bytes(saved)

    def test_occupied_destinations_and_failed_capture_preserve_existing_data(self):
        occupied = self.root / "occupied"
        occupied.mkdir()
        (occupied / "sentinel").write_text("preserve")
        before = self.fingerprint()
        with self.assertRaises(FileExistsError):
            self.client.capture(occupied, actor="operator", reason="occupied")
        backup = self.root / "backup"
        self.client.capture(backup, actor="operator", reason="valid")
        with self.assertRaises(FileExistsError):
            self.restore.restore(backup, occupied, actor="operator", reason="occupied")
        with patch.object(self.client, "_bundle", side_effect=RuntimeError("capture failed")):
            with self.assertRaises(RuntimeError):
                self.client.capture(self.root / "failed", actor="operator", reason="failure")
        self.assertFalse((self.root / "failed").exists())
        self.assertTrue(any((path / "FAILURE.json").exists() for path in self.root.glob(".sifh-incomplete-*")))
        self.assertEqual((occupied / "sentinel").read_text(), "preserve")
        self.assertEqual(self.fingerprint(), before)

    def test_uncertain_or_live_execution_cannot_publish_capture(self):
        with self.vault.database.connect() as connection:
            connection.execute("UPDATE execution_owners SET state = 'ACTIVE' WHERE session_id = ?", (self.interrupted,))
        self.processes.stopped.return_value = False
        before = self.fingerprint()
        with self.assertRaisesRegex(RuntimeError, "uncertain"):
            self.client.capture(self.root / "refused", actor="operator", reason="uncertain")
        self.assertFalse((self.root / "refused").exists())
        self.assertEqual(self.fingerprint(), before)
        with self.assertRaisesRegex(RuntimeError, "capture exclusion"):
            with self.stop.inspection_guard(self.interrupted):
                pass

    def test_restore_mapping_is_explicit_and_recovery_never_rewrites_evidence(self):
        self.client.capture(self.root / "backup", actor="operator", reason="capture")
        report = self.restore.restore(self.root / "backup", self.root / "restored", actor="operator", reason="restore")
        target = GitClient(report["repository_mapping"][str(self.git.root)])
        self.addCleanup(target.repo.close)
        database = self.root / "restored/vault.db"
        # This fixture isolates the mapping boundary from the separately tested
        # production execution-stop adapter, which is never granted by restore.
        recovery = RecoveryService(database, execution_stopped=lambda _: True, gatekeeper=target)
        recovery.resolve_proposal(self.prepared, actor="operator", reason="mapped unchanged checkout")
        with DatabaseClient(database).connect() as connection:
            row = connection.execute("SELECT snapshot FROM proposal_evidence WHERE proposal_id = ?", (self.prepared,)).fetchone()
            self.assertEqual(json.loads(row[0])["repository"], str(self.git.root))
            audit = [json.loads(row[0]) for row in connection.execute("SELECT payload FROM trace_signals WHERE source_agent = 'recovery'")]
            self.assertIsNotNone(audit[-1]["restore_mapping_id"])

    def test_concurrent_database_writer_prevents_capture_publication(self):
        self.client.database.fence.config = DatabaseFenceConfig(0.03)
        outcome = []
        def capture():
            try:
                self.client.capture(self.root / "refused", actor="operator", reason="writer race")
            except TimeoutError:
                outcome.append("refused")
        before = self.fingerprint()
        with self.vault.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            thread = threading.Thread(target=capture)
            thread.start()
            thread.join(2)
            self.assertFalse(thread.is_alive())
        self.assertEqual(outcome, ["refused"])
        self.assertFalse((self.root / "refused").exists())
        self.assertEqual(self.fingerprint(), before)

    def test_dirty_source_and_unavailable_revision_fail_without_changing_source(self):
        (self.git.root / "value.txt").write_text("dirty")
        before = self.fingerprint()
        with self.assertRaisesRegex(ValueError, "clean committed"):
            self.client.capture(self.root / "refused", actor="operator", reason="dirty")
        self.assertEqual(self.fingerprint(), before)
        (self.git.root / "value.txt").write_text("baseline")
        with self.vault.database.connect() as connection:
            row = connection.execute("SELECT proposal_id, snapshot FROM proposal_evidence WHERE proposal_id != ?", (self.prepared,)).fetchone()
            snapshot = json.loads(row["snapshot"])
            snapshot["before_sha"] = "0" * 40
            connection.execute("UPDATE proposal_evidence SET snapshot = ? WHERE proposal_id = ?",
                               (json.dumps(snapshot), row["proposal_id"]))
        before = self.fingerprint()
        with self.assertRaises(Exception):
            self.client.capture(self.root / "missing-revision", actor="operator", reason="missing revision")
        self.assertFalse((self.root / "missing-revision").exists())
        self.assertEqual(self.fingerprint(), before)

    def test_required_unavailable_restore_commit_and_tampered_database_are_rejected(self):
        backup = self.root / "backup"
        self.client.capture(backup, actor="operator", reason="capture")
        original = (backup / "manifest.json").read_bytes()
        manifest = json.loads(original)
        manifest["repositories"][0]["required_commits"].append("0" * 40)
        (backup / "manifest.json").write_text(json.dumps(manifest))
        with self.assertRaises(Exception):
            self.restore.restore(backup, self.root / "refused", actor="operator", reason="unavailable")
        self.assertFalse((self.root / "refused").exists())
        (backup / "manifest.json").write_bytes(original)
        with (backup / "vault.db").open("ab") as stream:
            stream.write(b"tampered")
        with self.assertRaisesRegex(ValueError, "digest or size"):
            self.restore.restore(backup, self.root / "refused", actor="operator", reason="tampered")
