import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from core.coordinator import Coordinator
from core.commit_service import CommitService
from core.gatekeeper import GatekeeperVault
from core.database import DatabaseClient
from core.execution_ownership import ExecutionConfig, ExecutionSupervisor
from core.execution_stop import ExecutionStopClient
from core.recovery import RecoveryService
from core.scheduler import Scheduler, SchedulerClient, SchedulerConfig
from core.vault import Vault


class TestScheduler(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "vault.db"
        DatabaseClient(self.path).initialize()
        self.vault = Vault(self.path)
        self.calls = []
        async def runner(issue, session, config):
            self.calls.append((issue["issue_id"], session))
            return {"success": True, "summary": "done"}
        self.runner = runner
        processes = Mock()
        processes.identity.return_value = {"boot": 1, "pid": 2, "birth": 3}
        processes.valid.return_value = True
        self.supervisor = ExecutionSupervisor(self.path, config=ExecutionConfig(self.path, host_id="test"),
                                              processes=processes)
        self.evolution = Mock()
        self.evolution.reflect_session.return_value = None
        self.loader = Mock()
        self.loader.get_active_config.return_value = {}

    def scheduler(self, runner=None, **settings):
        return Scheduler(Coordinator(self.vault, runner or self.runner, self.evolution,
                                     self.loader, supervisor=self.supervisor),
                         config=SchedulerConfig(poll_interval=0.01, shutdown_grace=0.03,
                                                cleanup_wait=0.1, **settings))

    def issue(self, priority=10):
        return self.vault.create_issue({"title": "task", "description": "run", "priority": priority})

    def control(self, scheduler, operation, **extra):
        return scheduler.client.control(operation, actor="operator", reason="test control",
            ownership_version=scheduler.client.status()["ownership_version"], **extra)

    async def test_default_pause_selection_priority_and_exclusive_owner(self):
        low, high = self.issue(1), self.issue(20)
        first, second = self.scheduler(), self.scheduler()
        with first.ownership():
            self.assertIsNone(await first.run_once())
            self.assertIsNone(self.vault.claim_next())
            with self.assertRaisesRegex(RuntimeError, "owned"):
                with second.ownership():
                    pass
            self.control(first, "select", issue_id=low)
            self.control(first, "resume")
            self.assertIsNotNone(await first.run_once())
            self.assertIsNotNone(await first.run_once())
        self.assertEqual([call[0] for call in self.calls], [low, high])
        self.assertEqual(first.client.status()["mode"], "ENABLED")
        self.assertFalse(first.client.status()["owner_active"])

    async def test_concurrent_admission_only_invokes_one_model_and_pause_is_atomic(self):
        self.issue()
        self.issue()
        entered, release = asyncio.Event(), asyncio.Event()
        async def runner(*args):
            self.calls.append(args[1])
            entered.set()
            await release.wait()
            return {"success": True, "summary": "done"}
        scheduler = self.scheduler(runner)
        with scheduler.ownership():
            self.control(scheduler, "resume")
            first = asyncio.create_task(scheduler.run_once())
            await asyncio.wait_for(entered.wait(), 1)
            self.assertIsNone(await scheduler.run_once())
            self.control(scheduler, "pause")
            release.set()
            await first
            self.assertIsNone(await scheduler.run_once())
        self.assertEqual(len(self.calls), 1)

    async def test_stale_version_and_audit_failure_cannot_mutate_control(self):
        scheduler = self.scheduler()
        with scheduler.ownership():
            version = scheduler.version
        with scheduler.ownership():
            with self.assertRaises(RuntimeError):
                scheduler.client.control("resume", actor="operator", reason="stale", ownership_version=version)
            with patch.object(Vault, "_record", side_effect=RuntimeError("audit unavailable")):
                with self.assertRaises(RuntimeError):
                    self.control(scheduler, "resume")
            self.assertEqual(scheduler.client.status()["mode"], "PAUSED")
            self.assertIsNone(self.vault.claim_next(scheduler_owner=scheduler.owner_id,
                                                  ownership_version=version))

    async def test_interruption_restart_requires_recovery_and_explicit_retry(self):
        issue = self.issue()
        async def runner(*args):
            self.calls.append(args[1])
            raise asyncio.CancelledError()
        first = self.scheduler(runner)
        with first.ownership():
            self.control(first, "resume")
            with self.assertRaises(asyncio.CancelledError):
                await first.run_once()
        second = self.scheduler()
        with second.ownership():
            self.assertIsNone(await second.run_once())
            self.assertEqual(len(self.calls), 1)
            session = second.client.status()["active_sessions"][0]
            recovery = RecoveryService(self.path, execution_stopped=ExecutionStopClient(self.supervisor))
            recovery.fail_session(session, actor="operator", reason="verified stopped")
            self.assertIsNone(await second.run_once())
            recovery.retry_issue(issue, actor="operator", reason="explicit retry")
            self.assertIsNotNone(await second.run_once())
        self.assertEqual(len(self.calls), 2)

    async def test_prepared_commit_and_uncertain_child_block_enabled_restart(self):
        self.issue()
        scheduler = self.scheduler()
        with scheduler.ownership():
            self.control(scheduler, "resume")
            with self.vault.database.connect() as connection:
                connection.execute("INSERT INTO commit_proposals VALUES ('pending', 'old-session', 'PREPARED', NULL, NULL)")
            self.assertIsNone(await scheduler.run_once())
            self.assertIn("Unresolved Git proposal", scheduler.client.status()["blockers"])
            with self.vault.database.connect() as connection:
                connection.execute("DELETE FROM commit_proposals WHERE proposal_id = 'pending'")
                connection.execute("INSERT INTO agent_sessions (session_id, start_time, status) VALUES ('uncertain', 1, 'FAILED')")
                connection.execute("INSERT INTO docker_rpc_runs VALUES ('uncertain', 'unknown-child', 'UNCERTAIN')")
            self.assertIsNone(await scheduler.run_once())
            self.assertIn("Uncertain Docker RPC termination", scheduler.client.status()["blockers"])
        self.assertEqual(self.calls, [])

    async def _git_crash(self, after_commit):
        issue = self.issue()
        gatekeeper = GatekeeperVault(Path(self.temp.name) / "repo", create=True)
        with gatekeeper.repo.config_writer() as writer:
            writer.set_value("user", "name", "Fixture")
            writer.set_value("user", "email", "fixture@example.invalid")
        (gatekeeper.root / "value.txt").write_text("baseline")
        gatekeeper.repo.index.add(["value.txt"])
        gatekeeper.repo.index.commit("baseline")
        # Test the crash boundary independently of the separate verification
        # suite, using the service's explicit legacy-fixture mode.
        service = CommitService(self.path, gatekeeper, allow_unverified=True)
        class Crash(BaseException):
            pass
        async def runner(*args):
            return {"success": True, "summary": "proposal", "commit_message": "fixture change",
                    "file_changes": [{"filename": "value.txt", "content": "changed"}]}
        first = self.scheduler(runner)
        first.coordinator.commit_service = service
        original = gatekeeper.execute_proposed_commit
        def crash(*args):
            if after_commit:
                original(*args)
            raise Crash()
        with first.ownership():
            self.control(first, "resume")
            with patch.object(gatekeeper, "execute_proposed_commit", side_effect=crash):
                with self.assertRaises(Crash):
                    await first.run_once()
        with self.vault.database.connect() as connection:
            proposal = dict(connection.execute("SELECT * FROM commit_proposals").fetchone())
        second = self.scheduler()
        with second.ownership():
            self.assertIsNone(await second.run_once())
            recovery = RecoveryService(self.path, execution_stopped=ExecutionStopClient(self.supervisor), gatekeeper=gatekeeper)
            recovery.resolve_proposal(proposal["proposal_id"], actor="operator", reason="inspect exact Git",
                                      commit_sha=gatekeeper.get_last_commit() if after_commit else None)
            recovery.fail_session(proposal["session_id"], actor="operator", reason="protected execution ended")
            if after_commit:
                with self.assertRaisesRegex(ValueError, "applied"):
                    recovery.retry_issue(issue, actor="operator", reason="must not duplicate commit")
            else:
                recovery.retry_issue(issue, actor="operator", reason="unchanged parent verified")
                self.assertIsNotNone(await second.run_once())
        self.assertEqual((gatekeeper.root / "value.txt").read_text(), "changed" if after_commit else "baseline")

    async def test_restart_after_prepared_intent_requires_exact_reconciliation(self):
        await self._git_crash(False)

    async def test_restart_after_commit_preserves_commit_and_forbids_retry(self):
        await self._git_crash(True)

    async def test_shutdown_finishes_admitted_work_and_persists_pause(self):
        self.issue()
        entered = asyncio.Event()
        async def runner(*args):
            entered.set()
            await asyncio.sleep(0.02)
            return {"success": True, "summary": "finished"}
        scheduler = self.scheduler(runner)
        self.control(scheduler, "resume")
        task = asyncio.create_task(scheduler.run())
        await asyncio.wait_for(entered.wait(), 1)
        self.control(scheduler, "shutdown")
        await asyncio.wait_for(task, 1)
        self.assertEqual(self.vault.list_issues()[0]["status"], "CLOSED")
        self.assertEqual(SchedulerClient(self.path).status()["mode"], "PAUSED")
        self.control(scheduler, "pause")
        self.assertTrue(scheduler.client.status()["shutdown_requested"])

    async def test_shutdown_deadline_cancels_without_releasing_interrupted_claim(self):
        self.issue()
        entered, cleaned = asyncio.Event(), asyncio.Event()
        async def runner(*args):
            entered.set()
            try:
                await asyncio.Future()
            finally:
                cleaned.set()
        scheduler = self.scheduler(runner)
        self.control(scheduler, "resume")
        task = asyncio.create_task(scheduler.run())
        await asyncio.wait_for(entered.wait(), 1)
        self.control(scheduler, "shutdown")
        await asyncio.wait_for(task, 1)
        self.assertTrue(cleaned.is_set())
        self.assertEqual(len(scheduler.client.status()["active_sessions"]), 1)
        self.assertIsNone(self.vault.claim_next())
        with self.vault.database.connect() as connection:
            operations = [json.loads(row[0])["operation"] for row in connection.execute(
                "SELECT payload FROM trace_signals WHERE source_agent = 'scheduler'")]
        self.assertEqual(operations, ["resume", "acquire", "shutdown", "release"])
