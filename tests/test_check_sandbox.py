import asyncio
import json
from pathlib import Path
import tarfile
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock, Mock

from core.check_sandbox import SandboxCheckClient, CheckOutputOverflow
from core.database import DatabaseClient
from core.docker_rpc import ExecutionUncertain
from core.proposal_verification import ProposalVerificationConfig
from core.vault import Vault
from core.execution_ownership import ExecutionConfig, ExecutionSupervisor


class CheckSandboxTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.source = self.root / "source"
        self.source.mkdir()
        (self.source / "file.txt").write_text("input")
        self.db = self.root / "vault.db"
        DatabaseClient(self.db).initialize()
        self.vault = Vault(self.db)
        self.vault.create_issue({"title": "check"})
        _, self.session = self.vault.claim_next()
        self.command = ("python", "-V")
        self.config = ProposalVerificationConfig(checks=[self.command])
        self.client = SandboxCheckClient(self.vault, self.config)

    def transport(self, *, exit_code=0, failure=None, isolation=None):
        async def invoke(*args, **kwargs):
            if args[:2] == ("image", "inspect"):
                return 0, b"sha256:image-id\n"
            if args[0] == "create":
                return 0, b"container-id\n"
            if args[0] == "start":
                if failure is not None:
                    raise failure
                return 0, b"checked\n"
            if args[0] == "inspect":
                if ".Mounts" in args[2]:
                    return 0, json.dumps(isolation if isolation is not None else {
                        "mounts": [], "user": "65534:65534", "network": "none", "privileged": False,
                        "cap_drop": ["ALL"], "security_opt": ["no-new-privileges"]}).encode()
                return 0, json.dumps({"Running": False, "Status": "exited", "ExitCode": exit_code}).encode()
            return 0, b""
        self.client._command = AsyncMock(side_effect=invoke)
        self.client._cleanup = AsyncMock(return_value=True)

    async def test_required_check_and_isolation_flags(self):
        self.transport()
        result = await self.client.run(self.session, self.source, self.command)
        self.assertEqual(result["decision"], "ACCEPTED")
        self.assertTrue(result["cleanup"])
        argv = next(call.args for call in self.client._command.await_args_list if call.args[0] == "create")
        self.assertNotIn("--mount", argv)
        self.assertNotIn("--volume", argv)
        self.assertIn("65534:65534", argv)
        self.assertEqual(argv[argv.index("--network") + 1], "none")
        self.assertIn("sha256:image-id", argv)
        with self.assertRaisesRegex(ValueError, "host-selected"):
            await self.client.run(self.session, self.source, ["unapproved"])

    async def test_nonzero_timeout_and_overflow_reject(self):
        self.transport(exit_code=1)
        result = await self.client.run(self.session, self.source, self.command)
        self.assertEqual(result["decision"], "REJECTED")
        for failure in (TimeoutError(), CheckOutputOverflow()):
            self.transport(failure=failure)
            result = await self.client.run(self.session, self.source, self.command)
            self.assertEqual(result["decision"], "REJECTED")
            self.assertTrue(result["cleanup"])
            self.assertEqual(result["failure"], type(failure).__name__)

    async def test_unexpected_isolation_is_rejected_before_starting_code(self):
        baseline = {"mounts": [], "user": "65534:65534", "network": "none", "privileged": False,
                    "cap_drop": ["ALL"], "security_opt": ["no-new-privileges"]}
        for altered in ({"mounts": [{"Source": "/parent"}]}, {"user": "0"}, {"network": "bridge"},
                        {"privileged": True}, {"cap_drop": []}, {"security_opt": []}):
            self.transport(isolation={**baseline, **altered})
            result = await self.client.run(self.session, self.source, self.command)
            self.assertEqual(result["decision"], "REJECTED")
            self.assertTrue(result["cleanup"])
            self.assertFalse(any(call.args[0] == "start" for call in self.client._command.await_args_list))

    async def test_failed_cleanup_is_a_durable_admission_blocker(self):
        self.transport()
        self.client._cleanup.return_value = False
        with self.assertRaises(ExecutionUncertain):
            await self.client.run(self.session, self.source, self.command)
        self.vault.finish(self.session, False, "failed cleanup")
        self.vault.create_issue({"title": "must not start"})
        self.assertIsNone(Vault(self.db).claim_next())

    async def test_changed_daemon_during_cleanup_cannot_release_managed_check(self):
        self.transport()
        original = self.client._command.side_effect
        identities = iter((b"original-daemon", b"different-daemon"))
        async def changed(*args, **kwargs):
            if args[0] == "info":
                return 0, next(identities)
            return await original(*args, **kwargs)
        self.client._command.side_effect = changed
        processes = Mock()
        processes.identity.return_value = {"boot": 1, "pid": 2, "birth": 3}
        supervisor = ExecutionSupervisor(self.db, config=ExecutionConfig(self.db, host_id="fixture"), processes=processes)
        with supervisor.execution(self.session):
            with self.assertRaises(ExecutionUncertain):
                await self.client.run(self.session, self.source, self.command)
        with self.vault.database.connect() as connection:
            self.assertEqual(connection.execute("SELECT phase FROM check_runs").fetchone()[0], "UNCERTAIN")

    async def test_cancellation_cleans_up_before_propagating(self):
        self.transport(failure=asyncio.CancelledError())
        with self.assertRaises(asyncio.CancelledError):
            await self.client.run(self.session, self.source, self.command)
        self.client._cleanup.assert_awaited_once()
        with self.vault.database.connect() as connection:
            self.assertEqual(connection.execute("SELECT phase FROM check_runs").fetchone()[0], "STOPPED")

    def test_archive_excludes_git_and_rejects_links_and_budgets(self):
        metadata = self.source / ".git"
        metadata.mkdir()
        (metadata / "config").write_text("private source metadata")
        archive = self.root / "source.tar"
        self.client.archive(self.source, archive)
        with tarfile.open(archive) as saved:
            self.assertEqual(saved.getnames(), ["workspace", "workspace/file.txt"])
            self.assertEqual(saved.getmember("workspace/file.txt").uid, 65534)
        (self.source / "link").symlink_to(self.root)
        with self.assertRaisesRegex(ValueError, "links"):
            self.client.archive(self.source, archive)
        (self.source / "link").unlink()
        self.config.max_source_bytes = 1
        with self.assertRaisesRegex(ValueError, "byte budget"):
            self.client.archive(self.source, archive)
