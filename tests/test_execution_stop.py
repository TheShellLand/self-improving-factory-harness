import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

from core.database import DatabaseClient
from core.execution_ownership import ExecutionConfig, ExecutionSupervisor, require_execution_scope
from core.execution_stop import DockerStopClient, ExecutionStopClient
from core.recovery import RecoveryService
from core.vault import Vault


class TestExecutionStop(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "vault.db"
        self.database = DatabaseClient(self.path)
        self.database.initialize()
        self.vault = Vault(self.path)
        self.issue = self.vault.create_issue({"title": "test", "description": "test"})
        _, self.session = self.vault.claim_next()
        self.processes = Mock()
        self.processes.identity.return_value = {"boot": 123, "pid": 456, "birth": 789}
        self.processes.valid.return_value = True
        self.processes.stopped.return_value = False
        self.supervisor = ExecutionSupervisor(self.path, config=ExecutionConfig(self.path, host_id="test-host"),
                                              processes=self.processes)
        self.docker = Mock()
        self.docker.absent.return_value = True
        self.stop = ExecutionStopClient(self.supervisor, docker=self.docker)
        self.recovery = RecoveryService(self.path, execution_stopped=self.stop)

    def test_active_fence_blocks_recovery_and_second_worker(self):
        with self.supervisor.execution(self.session):
            with self.assertRaisesRegex(RuntimeError, "owned"):
                self.recovery.fail_session(self.session, actor="operator", reason="interrupted")
            with self.assertRaisesRegex(RuntimeError, "owned"):
                with self.supervisor.execution(self.session):
                    pass
        self.assertFalse(self.stop(self.session))
        self.recovery.fail_session(self.session, actor="operator", reason="interrupted")
        self.recovery.retry_issue(self.issue, actor="operator", reason="retry safely")
        self.assertIsNotNone(self.vault.claim_next())

    def test_unknown_launch_preserves_claim_until_known_child_absence(self):
        with self.supervisor.execution(self.session) as handle:
            child = handle.prepare("docker", {"name": "unknown", "daemon": "engine"})
        self.docker.absent.return_value = False
        with self.assertRaises(RuntimeError):
            self.recovery.fail_session(self.session, actor="operator", reason="inspect")
        self.assertIsNone(self.vault.claim_next())
        # A known durable ID and successful daemon inspection can settle a child.
        with self.database.connect() as connection:
            connection.execute("UPDATE execution_children SET identity = ? WHERE child_id = ?",
                               (json.dumps({"name": "unknown", "daemon": "engine", "container_id": "a" * 64}), child))
        self.docker.absent.return_value = True
        self.recovery.fail_session(self.session, actor="operator", reason="confirmed removed")
        with self.database.connect() as connection:
            self.assertEqual(connection.execute("SELECT state FROM execution_owners").fetchone()[0], "STOPPED")
            signals = [json.loads(row[0]) for row in connection.execute(
                "SELECT payload FROM trace_signals WHERE source_agent = 'execution-stop' AND action_type = 'OBSERVATION'")]
        self.assertEqual([value["decision"] for value in signals], [False, True])

    def test_host_boot_pid_and_permission_uncertainty_refuse(self):
        with self.supervisor.execution(self.session):
            pass
        for change in ("host", "boot", "pid", "permission"):
            with self.subTest(change=change):
                if change == "host":
                    self.supervisor.config.host_id = "other"
                elif change == "boot":
                    self.processes.identity.return_value = {"boot": 124, "pid": 456, "birth": 789}
                elif change == "pid":
                    self.processes.valid.return_value = False
                else:
                    self.processes.valid.side_effect = PermissionError()
                with self.assertRaises(RuntimeError):
                    self.recovery.fail_session(self.session, actor="operator", reason="inspect")
                self.supervisor.config.host_id = "test-host"
                self.processes.identity.return_value = {"boot": 123, "pid": 456, "birth": 789}
                self.processes.valid.return_value = True
                self.processes.valid.side_effect = None

    def test_managed_scope_and_inventory_cannot_be_bypassed(self):
        with self.supervisor.execution(self.session) as handle:
            require_execution_scope(self.vault, self.session)
            child = handle.prepare("docker", {"name": "one"})
            with self.assertRaises(RuntimeError):
                handle.prepare("docker", {"name": "two"})
            handle.update(child, {"no_launch": True}, stopped=True)
        with self.assertRaises(RuntimeError):
            require_execution_scope(self.vault, self.session)
        with self.assertRaises(RuntimeError):
            handle.prepare("docker")
        with self.database.connect() as connection:
            connection.execute("INSERT INTO check_runs VALUES ('missing', ?, 'missing-name', 'UNCERTAIN')", (self.session,))
        with self.assertRaises(RuntimeError):
            self.recovery.fail_session(self.session, actor="operator", reason="incomplete inventory")

    def test_crashed_parent_requires_positive_process_proof(self):
        with self.supervisor.execution(self.session):
            pass
        with self.database.connect() as connection:
            connection.execute("UPDATE execution_owners SET state = 'ACTIVE'")
        with self.assertRaises(RuntimeError):
            self.recovery.fail_session(self.session, actor="operator", reason="parent might run")
        self.processes.stopped.return_value = True
        self.recovery.fail_session(self.session, actor="operator", reason="parent gone")

    def test_docker_absence_requires_same_daemon_full_id_and_no_name_or_label_reuse(self):
        client = DockerStopClient()
        identity = {"daemon": "engine", "container_id": "a" * 64, "name": "child"}
        for replies, expected in ((["other"], False), (["engine", "exists"], False),
                                  (["engine", "", "reused-name"], False),
                                  (["engine", "", "", "unlisted-child"], False),
                                  (["engine", "", "", ""], True)):
            client._read = Mock(side_effect=replies)
            self.assertIs(client.absent(identity, "owner"), expected)
        client._read = Mock(return_value="engine")
        self.assertFalse(client.absent({**identity, "container_id": ""}, "owner"))

    def test_legacy_session_and_unsafe_fence_are_refused(self):
        with self.assertRaises(RuntimeError):
            self.recovery.fail_session(self.session, actor="operator", reason="no identities")
        directory = self.supervisor.config.fence_directory
        (directory / (self.session + ".lock")).unlink()
        (directory / (self.session + ".lock")).symlink_to(self.path)
        with self.assertRaises(OSError):
            with self.supervisor.execution(self.session):
                pass
