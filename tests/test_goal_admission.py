from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock, patch

from core.coordinator import ExecutionOutcome
from core.database import DatabaseClient
from core.goal_admission import GoalAdmissionClient, GoalDispatchRunner, GoalPolicyConfig
from core.goal_store import GoalStore
from core.vault import Vault


class TestGoalAdmission(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "vault.db"
        DatabaseClient(self.path).initialize()
        self.vault = Vault(self.path)
        self.config = GoalPolicyConfig({"answer": {"kind": "text", "expected": "42", "max_iterations": 3}})
        self.admission = GoalAdmissionClient(self.vault, self.config)

    def submit(self):
        return self.admission.submit({"title": "Goal", "description": "Compute the answer"}, "answer", actor="operator")

    async def test_admitted_policy_is_immutable_and_drives_host_verified_iterations(self):
        issue_id = self.submit()
        issue, session = self.vault.claim_next()
        runner = AsyncMock(side_effect=[ExecutionOutcome(success=True, summary="41"), ExecutionOutcome(success=True, summary="42")])
        result = await GoalDispatchRunner(runner, self.admission)(issue, session, {})
        self.assertTrue(result.success)
        self.assertEqual(runner.await_count, 2)
        self.assertEqual(GoalStore(self.vault).inspect(session)["status"], "VERIFIED")
        with self.vault.database.connect() as connection:
            self.assertEqual(connection.execute("SELECT issue_id FROM issue_goal_policies").fetchone()[0], issue_id)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM goal_acceptance").fetchone()[0], 1)
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute("UPDATE issue_goal_policies SET policy = '{}'")

    async def test_user_context_cannot_forge_goal_admission(self):
        self.vault.create_issue({"title": "ordinary", "context_blob": {"goal_request": {"policy_id": "answer"}}})
        issue, session = self.vault.claim_next()
        runner = AsyncMock(return_value=ExecutionOutcome(success=True, summary="41"))
        self.assertTrue((await GoalDispatchRunner(runner, self.admission)(issue, session, {})).success)
        self.assertIsNone(GoalStore(self.vault).inspect(session))
        runner.assert_awaited_once()

    async def test_policy_drift_refuses_before_invoking_model(self):
        self.submit()
        issue, session = self.vault.claim_next()
        self.config.policies["answer"]["expected"] = "different"
        runner = AsyncMock()
        with self.assertRaisesRegex(ValueError, "changed after admission"):
            await GoalDispatchRunner(runner, self.admission)(issue, session, {})
        runner.assert_not_awaited()

    def test_unknown_policy_and_failed_audit_leave_no_partial_issue(self):
        with self.assertRaises(ValueError):
            self.admission.submit({"title": "unknown"}, "unregistered", actor="operator")
        with patch.object(Vault, "_record", side_effect=RuntimeError("audit failed")):
            with self.assertRaises(RuntimeError):
                self.submit()
        with self.vault.database.connect() as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM issues").fetchone()[0], 0)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM issue_goal_policies").fetchone()[0], 0)

    def test_source_policy_requires_real_verification_and_rejects_unknown_fields(self):
        with self.assertRaises(ValueError):
            GoalAdmissionClient(self.vault, GoalPolicyConfig({"source": {"kind": "source", "source_files": ["value.txt"]}}))
        with self.assertRaises(ValueError):
            GoalPolicyConfig({"bad": {"kind": "text", "expected": "42", "command": "model-selected shell"}})

    def test_queued_messages_are_atomic_bounded_and_frozen_at_claim(self):
        issue_id = self.vault.create_issue({"title": "conversation"})
        message_id = self.vault.append_message(issue_id, "Additional context", actor="operator")
        issue, session = self.vault.claim_next()
        self.assertEqual(issue["operator_messages"][0]["body"], "Additional context")
        self.assertEqual(issue["operator_messages"][0]["actor"], "operator")
        with self.assertRaises(ValueError):
            self.vault.append_message(issue_id, "Late instruction", actor="operator")
        with self.vault.database.connect() as connection:
            self.assertEqual(connection.execute("SELECT message_id FROM issue_messages").fetchone()[0], message_id)
