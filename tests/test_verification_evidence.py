import asyncio
from pathlib import Path
import sqlite3
import time
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

from core.database import DatabaseClient
from core.gatekeeper import GitClient
from core.proposal_verification import ProposalVerificationClient, ProposalVerificationConfig
from core.vault import Vault


class VerificationFixture:
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db = self.root / "vault.db"
        DatabaseClient(self.db).initialize()
        self.vault = Vault(self.db)
        self.vault.create_issue({"title": "proposal"})
        self.issue, self.session = self.vault.claim_next()
        self.git = GitClient(self.root / "repo", create=True)
        self.addCleanup(self.git.repo.close)
        with self.git.repo.config_writer() as writer:
            writer.set_value("user", "name", "Test")
            writer.set_value("user", "email", "test@example.invalid")
        (self.git.root / "value.txt").write_text("before")
        self.git.repo.index.add(["value.txt"])
        self.git.repo.index.commit("Baseline")
        self.changes = [{"filename": "value.txt", "content": "after"}]
        self.config = ProposalVerificationConfig(checks=[["python", "-V"]])
        self.sandbox = AsyncMock()
        self.sandbox.image_identity = Mock(return_value="sha256:" + "a" * 64)
        self.sandbox.run.side_effect = self.passed
        self.client = ProposalVerificationClient(self.vault, self.git, self.config, sandbox=self.sandbox)

    async def passed(self, session, root, command):
        self.assertEqual((root / "value.txt").read_text(), "after")
        run_id = str(uuid4())
        with self.vault.database.connect() as connection:
            connection.execute("INSERT INTO check_runs VALUES (?, ?, ?, 'STOPPED')",
                               (run_id, session, "test-" + run_id))
        return {"run_id": run_id, "argv": list(command), "decision": "ACCEPTED", "exit_code": 0,
                "cleanup": True, "image_id": "sha256:" + "a" * 64, "output": "checked",
                "container_id": "id-" + run_id, "container_name": "test-" + run_id,
                "started_at": time.time(), "ended_at": time.time(), "isolation": {
                    "mounts": [], "user": "65534:65534", "network": "none", "privileged": False,
                    "cap_drop": ["ALL"], "security_opt": ["no-new-privileges"]}}

class VerificationEvidenceTests(VerificationFixture, unittest.IsolatedAsyncioTestCase):
    async def test_evidence_is_complete_immutable_and_bound_to_exact_request(self):
        index = Path(self.git.repo.index.path).read_bytes()
        identifier = await self.client.verify(self.session, "Proposed", self.changes)
        record = self.client.require_accepted(identifier, self.session, "Proposed", self.changes)
        self.assertEqual(record["issue_id"], self.issue["issue_id"])
        self.assertEqual(record["snapshot"]["before_sha"], self.git.get_last_commit())
        self.assertEqual(record["decision"], "ACCEPTED")
        self.assertEqual(len(record["checks"]), 1)
        self.assertEqual((self.git.root / "value.txt").read_text(), "before")
        self.assertEqual(Path(self.git.repo.index.path).read_bytes(), index)
        for message, changes, session in (("Altered", self.changes, self.session),
                ("Proposed", [{"filename": "value.txt", "content": "different"}], self.session),
                ("Proposed", self.changes, str(uuid4()))):
            with self.assertRaises(ValueError):
                self.client.require_accepted(identifier, session, message, changes)
        with self.vault.database.connect() as connection:
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute("UPDATE proposal_verifications SET evidence = '{}' WHERE verification_id = ?",
                                   (identifier,))
        self.config.policy_version = "changed-policy"
        with self.assertRaises(ValueError):
            self.client.require_accepted(identifier, self.session, "Proposed", self.changes)

    async def test_nonzero_or_unproven_check_never_accepts(self):
        for change in ({"exit_code": 1}, {"exit_code": False}, {"cleanup": False},
                       {"output_truncated": True}, {"decision": "REJECTED"},
                       {"started_at": None}, {"image_id": "sha256:invalid"}, {"isolation": {}}):
            async def altered(*args):
                return {**await self.passed(*args), **change}
            self.sandbox.run.side_effect = altered
            identifier = await self.client.verify(self.session, "Proposed", self.changes)
            self.assertEqual(self.client.inspect(identifier)["decision"], "REJECTED")
            with self.assertRaises(ValueError):
                self.client.require_accepted(identifier, self.session, "Proposed", self.changes)

    async def test_cancellation_retains_incomplete_evidence_and_claim(self):
        self.sandbox.run.side_effect = asyncio.CancelledError()
        with self.assertRaises(asyncio.CancelledError):
            await self.client.verify(self.session, "Proposed", self.changes)
        with self.vault.database.connect() as connection:
            identifier = connection.execute("SELECT verification_id FROM proposal_verifications").fetchone()[0]
        record = self.client.inspect(identifier)
        self.assertEqual(record["decision"], "REJECTED")
        self.assertEqual(record["failure"], "CancelledError")
        self.assertEqual(record["checks"], [])
        self.assertIsNone(self.vault.claim_next())

    async def test_missing_run_and_changed_base_require_reverification(self):
        identifier = await self.client.verify(self.session, "Proposed", self.changes)
        with self.vault.database.connect() as connection:
            connection.execute("DELETE FROM check_runs")
        with self.assertRaises(ValueError):
            self.client.require_accepted(identifier, self.session, "Proposed", self.changes)
        identifier = await self.client.verify(self.session, "Proposed", self.changes)
        self.git.repo.index.commit("Intervening change")
        with self.assertRaises(ValueError):
            self.client.require_accepted(identifier, self.session, "Proposed", self.changes)
        with self.assertRaises(ValueError):
            self.client.inspect("missing")

    async def test_audit_failure_rolls_back_evidence_insert(self):
        with self.vault.database.connect() as connection:
            connection.execute("CREATE TRIGGER fail_verification_audit BEFORE INSERT ON trace_signals "
                "WHEN NEW.source_agent = 'proposal-verification' BEGIN SELECT RAISE(ABORT, 'injected'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            await self.client.verify(self.session, "Proposed", self.changes)
        with self.vault.database.connect() as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM proposal_verifications").fetchone()[0], 0)
