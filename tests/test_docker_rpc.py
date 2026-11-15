import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from core.database import DatabaseClient
from core.vault import Vault
from core.docker_rpc import DockerRpcClient, DockerRpcConfig, ExecutionUncertain
from core.pi_client import PiAgentError
from core.coordinator import Coordinator
from core.docker_rpc import DockerRpcRunner
from core.execution_ownership import ExecutionConfig, ExecutionSupervisor


class DockerProcess:
    def __init__(self, mode="success"):
        self.mode = mode
        self.stdout = asyncio.StreamReader()
        self.stderr = asyncio.StreamReader()
        self.stdin = self
        self.returncode = None

    def write(self, data):
        request = json.loads(data)
        if self.mode == "timeout":
            return
        if self.mode == "malformed":
            self.stdout.feed_data(b"invalid\n")
            return
        if self.mode == "disconnect":
            self.stdout.feed_eof()
            return
        response = {"type": "response", "id": request["id"], "command": request["type"],
                    "success": self.mode != "reject", "data": {"model": None}}
        if self.mode == "mismatch":
            response["id"] = "wrong"
        records = [response]
        if request["type"] == "prompt":
            response["data"] = {"disposition": "started"}
            records += [{"type": "message_end", "message": {"role": "assistant",
                "stopReason": "error" if self.mode == "provider_failure" else "stop",
                "content": [{"type": "text", "text": "42"}]}},
                {"type": "agent_settled", "aborted": False}]
        for record in records:
            wire = json.dumps(record).encode() + b"\n"
            # The reader must assemble fragments rather than assuming read boundaries.
            self.stdout.feed_data(wire[:5])
            self.stdout.feed_data(wire[5:])

    async def drain(self):
        pass

    def kill(self):
        self.returncode = -9
        self.stderr.feed_eof()

    async def wait(self):
        return self.returncode


class DockerRpcTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "vault.db"
        DatabaseClient(self.path).initialize()
        self.vault = Vault(self.path)
        self.vault.create_issue({"title": "test"})
        _, self.session = self.vault.claim_next()
        self.client = DockerRpcClient(self.vault, self.session)

    def phase(self):
        with self.vault.database.connect() as connection:
            return connection.execute("SELECT phase FROM docker_rpc_runs WHERE session_id = ?",
                                      (self.session,)).fetchone()[0]

    def transport(self, mode="success"):
        self.client._command = AsyncMock(side_effect=[(0, b"container-id"), (0, b"image-id")])
        self.client._cleanup = AsyncMock(return_value=True)
        process = DockerProcess(mode)
        return process, patch("core.docker_rpc.asyncio.create_subprocess_exec",
                              AsyncMock(return_value=process))

    async def test_success_persists_identity_and_proves_cleanup(self):
        process, transport = self.transport()
        with transport:
            self.assertEqual(await self.client.perform_action("get_state"), {"model": None})
        self.assertEqual(self.phase(), "STOPPED")
        self.assertEqual(process.returncode, -9)
        with self.vault.database.connect() as connection:
            signals = [json.loads(row[0]) for row in connection.execute(
                "SELECT payload FROM trace_signals WHERE source_agent = 'docker-rpc'")]
        self.assertEqual(signals[1]["container_id"], "container-id")
        self.assertEqual(signals[1]["image_id"], "image-id")

    async def test_protocol_and_provider_failures_still_clean_up(self):
        for mode in ("malformed", "disconnect", "mismatch", "reject", "provider_failure"):
            with self.subTest(mode=mode):
                # Each attempt must have its own session and registered child.
                if self.client._used:
                    self.vault.finish(self.session, False, "expected failure")
                    self.vault.create_issue({"title": mode})
                    _, self.session = self.vault.claim_next()
                    self.client = DockerRpcClient(self.vault, self.session)
                process, transport = self.transport(mode)
                with transport, self.assertRaises(PiAgentError):
                    await self.client.run_inference("hello")
                self.assertEqual(self.phase(), "STOPPED")
                self.assertEqual(process.returncode, -9)

    async def test_timeout_and_cancellation_reap_child(self):
        process, transport = self.transport("timeout")
        self.client.config.timeout = 0.02
        with transport, self.assertRaisesRegex(PiAgentError, "deadline"):
            await self.client.perform_action("get_state")
        self.assertEqual(self.phase(), "STOPPED")
        self.assertEqual(process.returncode, -9)

    async def test_cancellation_during_inference_waits_for_cleanup(self):
        process, transport = self.transport("timeout")
        with transport:
            task = asyncio.create_task(self.client.run_inference("hello"))
            await asyncio.sleep(0.01)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual(self.phase(), "STOPPED")
        self.assertEqual(process.returncode, -9)

    async def test_cancellation_during_startup_proves_stop(self):
        self.client._command = AsyncMock(side_effect=[(0, b"child-id"), (0, b"image-id")])
        self.client._cleanup = AsyncMock(return_value=True)
        with patch("core.docker_rpc.asyncio.create_subprocess_exec", AsyncMock(side_effect=asyncio.CancelledError)):
            with self.assertRaises(asyncio.CancelledError):
                await self.client.perform_action("get_state")
        self.assertEqual(self.phase(), "STOPPED")

    async def test_startup_failure_still_proves_stop(self):
        self.client._command = AsyncMock(side_effect=[(0, b"child-id"), (0, b"image-id")])
        self.client._cleanup = AsyncMock(return_value=True)
        with patch("core.docker_rpc.asyncio.create_subprocess_exec", AsyncMock(side_effect=OSError)):
            with self.assertRaisesRegex(PiAgentError, "communicate"):
                await self.client.perform_action("get_state")
        self.assertEqual(self.phase(), "STOPPED")

    async def test_unreachable_daemon_retains_uncertainty(self):
        self.client._command = AsyncMock(side_effect=OSError("daemon unavailable"))
        with self.assertRaises(ExecutionUncertain):
            await self.client.perform_action("get_state")
        self.assertEqual(self.phase(), "UNCERTAIN")
        self.assertIsNone(Vault(self.path).claim_next())

    async def test_event_overflow_aborts_before_excess_callback(self):
        process, transport = self.transport()
        self.client.config.max_events = 1
        events = []
        with transport, self.assertRaisesRegex(PiAgentError, "event limit"):
            await self.client.run_inference("hello", on_event=events.append)
        self.assertEqual(len(events), 1)
        self.assertEqual(self.phase(), "STOPPED")
        self.assertEqual(process.returncode, -9)

    async def test_fragmented_utf8_record_is_reassembled(self):
        process = DockerProcess()
        record = {"type": "message_update", "text": "café 東京"}
        wire = json.dumps(record, ensure_ascii=False).encode() + b"\n"
        boundary = wire.index("東".encode()) + 1
        process.stdout.feed_data(wire[:boundary])
        task = asyncio.create_task(self.client._read(process))
        await asyncio.sleep(0)
        self.assertFalse(task.done())
        process.stdout.feed_data(wire[boundary:])
        self.assertEqual(await task, record)

    async def test_oversized_record_aborts_with_cleanup(self):
        process, transport = self.transport()
        self.client.config.max_record_bytes = 8
        with transport, self.assertRaisesRegex(PiAgentError, "excessive"):
            await self.client.perform_action("get_state")
        self.assertEqual(self.phase(), "STOPPED")
        self.assertEqual(process.returncode, -9)

    async def test_cancellation_with_failed_cleanup_is_uncertain(self):
        process, transport = self.transport("timeout")
        self.client._cleanup = AsyncMock(return_value=False)
        with transport:
            task = asyncio.create_task(self.client.perform_action("get_state"))
            await asyncio.sleep(0.01)
            task.cancel()
            with self.assertRaises(ExecutionUncertain):
                await task
        self.assertEqual(self.phase(), "UNCERTAIN")
        self.assertEqual(process.returncode, -9)

    async def test_failed_cleanup_does_not_return_success(self):
        process, transport = self.transport()
        self.client._cleanup = AsyncMock(side_effect=TimeoutError)
        with transport, self.assertRaises(ExecutionUncertain):
            await self.client.perform_action("get_state")
        self.assertEqual(self.phase(), "UNCERTAIN")
        self.assertEqual(process.returncode, -9)

    async def test_repeated_cancellation_cannot_interrupt_cleanup(self):
        process, transport = self.transport("timeout")
        cleaning = asyncio.Event()
        release = asyncio.Event()
        async def cleanup(_):
            cleaning.set()
            await release.wait()
            return True
        self.client._cleanup = cleanup
        with transport:
            task = asyncio.create_task(self.client.run_inference("hello"))
            await asyncio.sleep(0.01)
            task.cancel()
            await cleaning.wait()
            task.cancel()
            await asyncio.sleep(0)
            self.assertFalse(task.done())
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual(self.phase(), "STOPPED")
        self.assertEqual(process.returncode, -9)

    async def test_coordinator_preserves_running_claim_on_uncertain_cleanup(self):
        self.vault.finish(self.session, False, "test setup")
        self.vault.create_issue({"title": "new claim"})
        with patch.object(DockerRpcClient, "_command", AsyncMock(return_value=(1, b""))), \
                patch.object(DockerRpcClient, "_cleanup", AsyncMock(return_value=False)):
            coordinator = Coordinator(self.vault, DockerRpcRunner(self.vault), Mock(), Mock())
            coordinator.hotloader.get_active_config.return_value = {}
            with self.assertRaises(ExecutionUncertain):
                await coordinator.run_once()
        with self.vault.database.connect() as connection:
            self.assertEqual(connection.execute(
                "SELECT COUNT(*) FROM agent_sessions WHERE status = 'RUNNING'").fetchone()[0], 1)
        self.assertIsNone(Vault(self.path).claim_next())

    async def test_cleanup_requires_successful_absence_inspection(self):
        self.client._command = AsyncMock(side_effect=[(1, b""), (0, b""), (1, b"")])
        self.assertFalse(await self.client._cleanup("child"))
        self.client._command = AsyncMock(side_effect=[(1, b""), (1, b""), (0, b"child-id")])
        self.assertFalse(await self.client._cleanup("child"))

    def test_invalid_configuration_fails_before_execution(self):
        for options in ({"max_output_bytes": True}, {"max_output_bytes": 0},
                        {"credential_names": "KEY"}, {"credential_names": ["BAD=NAME"]},
                        {"network": "\0"}, {"image": "-bad"}):
            with self.subTest(options=options), self.assertRaises(ValueError):
                DockerRpcConfig(**options)

    async def test_failed_event_storage_aborts_and_cleans_up(self):
        process, transport = self.transport()
        def reject(_):
            raise RuntimeError("storage failed")
        with transport, self.assertRaisesRegex(RuntimeError, "storage failed"):
            await self.client.run_inference("hello", on_event=reject)
        self.assertEqual(self.phase(), "STOPPED")
        self.assertEqual(process.returncode, -9)

    async def test_failed_create_remains_blocked_after_restart(self):
        self.client._command = AsyncMock(return_value=(1, b""))
        self.client._cleanup = AsyncMock(return_value=True)
        with self.assertRaises(ExecutionUncertain):
            await self.client.perform_action("get_state")
        # Even an incorrectly finalized session must not release the blocker.
        self.vault.finish(self.session, False, "failed")
        self.vault.create_issue({"title": "next"})
        self.assertIsNone(Vault(self.path).claim_next())

    async def test_duplicate_session_rejected_before_docker(self):
        self.client._command = AsyncMock(return_value=(1, b""))
        self.client._cleanup = AsyncMock(return_value=False)
        with self.assertRaises(ExecutionUncertain):
            await self.client.perform_action("get_state")
        other = DockerRpcClient(self.vault, self.session)
        other._command = AsyncMock()
        with self.assertRaisesRegex(ValueError, "already registered"):
            await other.perform_action("get_state")
        other._command.assert_not_awaited()

    async def test_sequential_operations_preserve_every_child_and_prior_uncertainty_blocks(self):
        for _ in range(2):
            self.client = DockerRpcClient(self.vault, self.session)
            process, context = self.transport()
            with context:
                await self.client.perform_action("get_state")
        with self.vault.database.connect() as connection:
            rows = connection.execute("SELECT * FROM docker_rpc_attempts ORDER BY rowid").fetchall()
            self.assertEqual(len(rows), 2)
            self.assertNotEqual(rows[0]["container_name"], rows[1]["container_name"])
            self.assertTrue(all(row["phase"] == "STOPPED" for row in rows))
            connection.execute("UPDATE docker_rpc_attempts SET phase = 'UNCERTAIN' WHERE operation_id = ?",
                               (rows[0]["operation_id"],))
        other = DockerRpcClient(self.vault, self.session)
        other._command = AsyncMock()
        with self.assertRaisesRegex(ValueError, "already registered"):
            await other.perform_action("get_state")
        other._command.assert_not_awaited()
        self.vault.finish(self.session, False, "interrupted prior child")
        self.vault.create_issue({"title": "next"})
        self.assertIsNone(self.vault.claim_next())

    async def test_managed_cleanup_on_changed_daemon_remains_uncertain(self):
        processes = Mock()
        processes.identity.return_value = {"boot": 1, "pid": 2, "birth": 3}
        supervisor = ExecutionSupervisor(self.path, config=ExecutionConfig(self.path, host_id="fixture"), processes=processes)
        process, context = self.transport()
        self.client._command.side_effect = [(0, b"original-daemon"), (0, b"a" * 64),
                                            (0, b"image-id"), (0, b"changed-daemon")]
        with supervisor.execution(self.session), context:
            with self.assertRaises(ExecutionUncertain):
                await self.client.perform_action("get_state")
        self.assertEqual(self.phase(), "UNCERTAIN")
        with self.vault.database.connect() as connection:
            self.assertEqual(connection.execute("SELECT state FROM execution_children").fetchone()[0], "BOUND")

    async def test_cancellation_during_create_preserves_uncertainty(self):
        self.client._command = AsyncMock(side_effect=asyncio.CancelledError)
        self.client._cleanup = AsyncMock(return_value=True)
        with self.assertRaises(ExecutionUncertain):
            await self.client.perform_action("get_state")
        self.assertIsNone(self.vault.claim_next())

    async def test_output_budget(self):
        class Process:
            stdout = AsyncMock()
        process = Process()
        process.stdout.readline.return_value = b'{"type":"event"}\n'
        self.client.config.max_output_bytes = 1
        with self.assertRaisesRegex(RuntimeError, "excessive"):
            await self.client._read(process)

    def test_credentials_exact_and_argv_contains_names_only(self):
        with patch.dict(os.environ, {"TEST_PROVIDER_KEY": "  'secret'  "}):
            config = DockerRpcConfig(credential_names=("TEST_PROVIDER_KEY",))
            self.assertEqual(config.credentials(), {"TEST_PROVIDER_KEY": "  'secret'  "})
            args = config.create_argv("child", "session")
            self.assertIn("TEST_PROVIDER_KEY", args)
            self.assertNotIn("  'secret'  ", args)
            self.assertNotIn("--volume", args)
            self.assertNotIn("--mount", args)
            self.assertIn("--no-tools", args)

    def test_missing_credentials_fail(self):
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(ValueError):
                DockerRpcConfig(credential_names=("MISSING_KEY",)).credentials()
