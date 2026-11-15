from concurrent.futures import ThreadPoolExecutor
import json
import sqlite3
from pathlib import Path
import unittest
from unittest.mock import patch

from core.commit_service import CommitService
from core.coordinator import Coordinator, ExecutionOutcome, FileChange
from core.evolution import EvolutionEngine
from core.hotloader import HotLoaderModule
from core.operator_views import OperatorViewClient
from core.recovery import RecoveryService
from test_verification_evidence import VerificationFixture


class InterruptedPromotion(BaseException):
    pass


class VerifiedPromotionTests(VerificationFixture, unittest.IsolatedAsyncioTestCase):
    def service(self):
        return CommitService(self.db, self.git, verification=self.client)

    async def test_console_binds_immutable_diff_checks_and_resulting_commit(self):
        service = self.service()
        identifier = await service.verify(self.session, "Proposed", self.changes)
        sha = service.apply(self.session, "Proposed", self.changes, verification_id=identifier)
        detail = OperatorViewClient(self.db, gatekeeper=self.git).verification(identifier)
        self.assertEqual(detail["commit_sha"], sha)
        self.assertEqual(detail["proposal_status"], "APPLIED")
        self.assertEqual(detail["decision"], "ACCEPTED")
        self.assertIn("-before", detail["diffs"][0]["diff"])
        self.assertIn("+after", detail["diffs"][0]["diff"])
        with self.vault.database.connect() as connection:
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute("UPDATE proposal_sources SET changes = '[]'")

    async def test_default_service_refuses_unverified_source_changes(self):
        service = CommitService(self.db, self.git)
        with self.assertRaisesRegex(RuntimeError, "isolated verification"):
            service.apply(self.session, "Proposed", self.changes)
        with self.assertRaisesRegex(RuntimeError, "isolated verification"):
            await service.verify(self.session, "Proposed", self.changes)
        self.assertEqual((self.git.root / "value.txt").read_text(), "before")
        with self.vault.database.connect() as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM commit_proposals").fetchone()[0], 0)

    async def test_verified_commit_has_exact_source_and_durable_linkage(self):
        service = self.service()
        identifier = await service.verify(self.session, "Proposed", self.changes)
        hook = Path(self.git.repo.git_dir) / "hooks/pre-commit"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text("#!/bin/sh\nprintf unverified > hook-ran\ngit add hook-ran\n")
        hook.chmod(0o755)
        sha = service.apply(self.session, "Proposed", self.changes, verification_id=identifier)
        self.assertFalse((self.git.root / "hook-ran").exists())
        self.assertEqual((self.git.root / "value.txt").read_text(), "after")
        self.assertEqual(self.git.get_last_commit(), sha)
        with self.vault.database.connect() as connection:
            row = connection.execute("SELECT p.status, p.commit_sha, p.session_id, l.verification_id "
                "FROM commit_proposals p JOIN proposal_verification_links l USING(proposal_id)").fetchone()
        self.assertEqual(tuple(row), ("APPLIED", sha, self.session, identifier))

    async def test_altered_missing_and_changed_policy_evidence_cannot_write(self):
        service = self.service()
        identifier = await service.verify(self.session, "Proposed", self.changes)
        head = self.git.get_last_commit()
        index = Path(self.git.repo.index.path).read_bytes()
        for evidence, message, changes in ((None, "Proposed", self.changes),
                ("missing", "Proposed", self.changes), (identifier, "Altered", self.changes),
                (identifier, "Proposed", [{"filename": "value.txt", "content": "changed"}])):
            with self.assertRaises(ValueError):
                service.apply(self.session, message, changes, verification_id=evidence)
        self.config.policy_version = "changed"
        with self.assertRaises(ValueError):
            service.apply(self.session, "Proposed", self.changes, verification_id=identifier)
        self.config.policy_version = "checks-v1"
        self.sandbox.image_identity.return_value = "sha256:" + "b" * 64
        with self.assertRaises(ValueError):
            service.apply(self.session, "Proposed", self.changes, verification_id=identifier)
        self.assertEqual(self.git.get_last_commit(), head)
        self.assertEqual(Path(self.git.repo.index.path).read_bytes(), index)
        self.assertEqual((self.git.root / "value.txt").read_text(), "before")
        with self.vault.database.connect() as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM commit_proposals").fetchone()[0], 0)

    async def test_competing_promotions_accept_only_one_verified_base(self):
        service = self.service()
        identifiers = [await service.verify(self.session, "Proposed", self.changes) for _ in range(2)]
        def promote(identifier):
            try:
                return service.apply(self.session, "Proposed", self.changes, verification_id=identifier)
            except ValueError:
                return "rejected"
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(promote, identifiers))
        self.assertEqual(outcomes.count("rejected"), 1)
        self.assertEqual(len(list(self.git.repo.iter_commits())), 2)

    async def test_crash_after_verified_commit_is_reconciled_without_reapplication(self):
        service = self.service()
        identifier = await service.verify(self.session, "Proposed", self.changes)
        execute = self.git.execute_proposed_commit
        def crash(*args):
            self.assertTrue(execute(*args))
            raise InterruptedPromotion()
        with patch.object(self.git, "execute_proposed_commit", side_effect=crash):
            with self.assertRaises(InterruptedPromotion):
                service.apply(self.session, "Proposed", self.changes, verification_id=identifier)
        recovery = RecoveryService(self.db, gatekeeper=self.git, execution_stopped=lambda _: True)
        proposal = recovery.pending()["proposals"][0]["proposal_id"]
        sha = self.git.get_last_commit()
        recovery.resolve_proposal(proposal, actor="fixture", reason="Stopped fixture", commit_sha=sha)
        self.assertEqual(self.git.get_last_commit(), sha)
        self.assertEqual(len(list(self.git.repo.iter_commits())), 2)
        self.assertEqual(recovery.pending()["proposals"], [])

    async def test_forged_recovery_link_preserves_pending_state(self):
        service = self.service()
        identifier = await service.verify(self.session, "Proposed", self.changes)
        with patch.object(self.git, "execute_proposed_commit", side_effect=InterruptedPromotion):
            with self.assertRaises(InterruptedPromotion):
                service.apply(self.session, "Proposed", self.changes, verification_id=identifier)
        recovery = RecoveryService(self.db, gatekeeper=self.git, execution_stopped=lambda _: True)
        proposal = recovery.pending()["proposals"][0]["proposal_id"]
        with self.vault.database.connect() as connection:
            snapshot = json.loads(connection.execute("SELECT snapshot FROM proposal_evidence").fetchone()[0])
            snapshot["verification_id"] = "forged"
            connection.execute("UPDATE proposal_evidence SET snapshot = ?", (json.dumps(snapshot),))
        with self.assertRaisesRegex(ValueError, "linkage"):
            recovery.resolve_proposal(proposal, actor="fixture", reason="Stopped fixture")
        self.assertEqual(len(recovery.pending()["proposals"]), 1)
        self.assertEqual((self.git.root / "value.txt").read_text(), "before")

    async def test_coordinator_uses_checks_before_applying_successful_model_proposals(self):
        self.vault.finish(self.session, False, "setup fixture")
        self.vault.create_issue({"title": "verified task"})
        async def runner(*_):
            return ExecutionOutcome(success=True, summary="proposed", commit_message="Proposed",
                file_changes=[FileChange(**self.changes[0])])
        coordinator = Coordinator(self.vault, runner, EvolutionEngine(self.db, lambda *_: None),
                                  HotLoaderModule(self.db), self.service())
        session = await coordinator.run_once()
        self.assertEqual((self.git.root / "value.txt").read_text(), "after")
        with self.vault.database.connect() as connection:
            self.assertEqual(connection.execute("SELECT session_id FROM proposal_verifications").fetchone()[0], session)
