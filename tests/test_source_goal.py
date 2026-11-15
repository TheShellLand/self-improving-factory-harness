import asyncio
from pathlib import Path
import sqlite3
import unittest
from unittest.mock import AsyncMock, Mock

from core.commit_service import CommitService
from core.coordinator import Coordinator, ExecutionOutcome
from core.goal_store import GoalStore
from core.source_goal import SourceGoalConfig, SourceGoalRunner
from test_verification_evidence import VerificationFixture


class TestSourceGoal(VerificationFixture, unittest.IsolatedAsyncioTestCase):
    def outcome(self, *, filename="value.txt"):
        return ExecutionOutcome(success=True, summary="candidate", commit_message="Goal source",
                                file_changes=[{"filename": filename, "content": "after"}])

    def runner(self, transport, **limits):
        return SourceGoalRunner(transport, self.vault, self.client,
            SourceGoalConfig(source_files=("value.txt",), **limits))

    async def test_success_flag_does_not_complete_until_checks_and_exact_promotion(self):
        calls = 0
        async def checks(*args):
            nonlocal calls
            result = await self.passed(*args)
            calls += 1
            if calls == 1:
                result.update(exit_code=1, decision="REJECTED", output="requirement still unmet")
            return result
        self.sandbox.run.side_effect = checks
        transport = AsyncMock(return_value=self.outcome())
        result = await self.runner(transport)(self.issue, self.session, {})
        self.assertTrue(result.success)
        self.assertEqual(transport.await_count, 2)
        context = transport.await_args_list[1].args[2]["host_goal"]
        self.assertEqual(context["previous"]["verification"], {"source_checks": False})
        self.assertEqual(context["source_files"]["value.txt"]["content"], "before")
        store = GoalStore(self.vault)
        self.assertEqual(store.inspect(self.session)["status"], "RUNNING")
        self.assertEqual((self.git.root / "value.txt").read_text(), "before")
        service = CommitService(self.db, self.git, verification=self.client)
        identifier = await service.verify(self.session, result.commit_message, self.changes)
        sha = service.apply(self.session, result.commit_message, self.changes, verification_id=identifier)
        store.complete_source(self.session, identifier, sha)
        state = store.inspect(self.session)
        self.assertEqual(state["status"], "VERIFIED")
        self.assertEqual(state["progress"]["commit_sha"], sha)
        with self.vault.database.connect() as connection:
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute("UPDATE goal_acceptance SET policy = '{}'")

    async def test_disallowed_proposal_and_iteration_limit_remain_incomplete(self):
        transport = AsyncMock(return_value=self.outcome(filename="other.txt"))
        result = await self.runner(transport, max_iterations=1)(self.issue, self.session, {})
        self.assertFalse(result.success)
        self.sandbox.run.assert_not_awaited()
        self.assertEqual(GoalStore(self.vault).inspect(self.session)["status"], "INCOMPLETE")
        self.assertFalse((self.git.root / "other.txt").exists())

    async def test_policy_drift_is_rejected_before_checks(self):
        async def changed(*args):
            self.config.policy_version = "changed"
            return self.outcome()
        with self.assertRaisesRegex(ValueError, "policy changed"):
            await self.runner(changed)(self.issue, self.session, {})
        self.sandbox.run.assert_not_awaited()
        self.assertNotEqual(GoalStore(self.vault).inspect(self.session)["status"], "VERIFIED")

    async def test_context_bounds_and_unsafe_paths_fail_without_invoking_model(self):
        for name in ("../secret", ".git/config", ".", "/absolute"):
            with self.assertRaises(ValueError):
                SourceGoalConfig(source_files=(name,))
        transport = AsyncMock()
        with self.assertRaisesRegex(ValueError, "context byte budget"):
            await self.runner(transport, max_context_bytes=1)(self.issue, self.session, {})
        transport.assert_not_awaited()

    async def test_cancellation_preserves_durable_attempt_and_rejects_restart(self):
        runner = self.runner(AsyncMock(side_effect=asyncio.CancelledError()))
        with self.assertRaises(asyncio.CancelledError):
            await runner(self.issue, self.session, {})
        self.assertEqual(GoalStore(self.vault).inspect(self.session)["status"], "RUNNING")
        self.assertIsNone(self.vault.claim_next())
        with self.assertRaisesRegex(ValueError, "already started"):
            await runner(self.issue, self.session, {})

    async def test_changed_final_proposal_cannot_complete_prior_candidate(self):
        await self.runner(AsyncMock(return_value=self.outcome()))(self.issue, self.session, {})
        service = CommitService(self.db, self.git, verification=self.client)
        identifier = await service.verify(self.session, "Altered final message", self.changes)
        sha = service.apply(self.session, "Altered final message", self.changes, verification_id=identifier)
        with self.assertRaisesRegex(ValueError, "differ"):
            GoalStore(self.vault).complete_source(self.session, identifier, sha)
        self.assertEqual(GoalStore(self.vault).inspect(self.session)["status"], "RUNNING")

    async def test_coordinator_finalizes_only_after_verified_commit(self):
        loader, evolution = Mock(), Mock()
        loader.get_active_config.return_value = {}
        evolution.reflect_session.return_value = None
        service = CommitService(self.db, self.git, verification=self.client)
        coordinator = Coordinator(self.vault, self.runner(AsyncMock(return_value=self.outcome())), evolution, loader, service)
        await coordinator._execute(self.issue, self.session)
        self.assertEqual(GoalStore(self.vault).inspect(self.session)["status"], "VERIFIED")
        self.assertEqual(self.vault.list_issues()[0]["status"], "CLOSED")
        self.assertEqual((self.git.root / "value.txt").read_text(), "after")
