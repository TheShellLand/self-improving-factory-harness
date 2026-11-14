from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from core.config import GitConfig
from core.database import DatabaseClient
from core.gatekeeper import GitClient
from core.recovery import RecoveryService
from core.vault import Vault


class CheckoutLockTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.git = GitClient(self.root / "repo", create=True)
        self.addCleanup(self.git.repo.close)
        with self.git.repo.config_writer() as writer:
            writer.set_value("user", "name", "Test")
            writer.set_value("user", "email", "test@example.invalid")
        (self.git.root / "baseline").write_text("base")
        self.git.repo.index.add(["baseline"])
        self.git.repo.index.commit("Base")
        self.other = GitClient(config=GitConfig(self.git.root, lock_timeout=0.03))
        self.addCleanup(self.other.repo.close)

    def test_nested_access_and_timeout_preserve_repository(self):
        head = self.git.get_last_commit()
        index = Path(self.git.repo.index.path).read_bytes()
        with self.git.exclusive(), self.git.exclusive():
            with self.assertRaises(TimeoutError):
                self.other.execute_proposed_commit("blocked", [{"filename": "new", "content": "bad"}])
        self.assertEqual(self.git.get_last_commit(), head)
        self.assertEqual(Path(self.git.repo.index.path).read_bytes(), index)
        self.assertFalse((self.git.root / "new").exists())
        self.assertTrue(self.other.execute_proposed_commit("allowed", [{"filename": "new", "content": "good"}]))

    def test_parallel_managed_writers_produce_separate_linear_commits(self):
        clients = [GitClient(self.git.root) for _ in range(2)]
        for client in clients:
            self.addCleanup(client.repo.close)
        def write(index):
            return clients[index].execute_proposed_commit(f"Change {index}",
                [{"filename": f"file-{index}", "content": str(index)}])
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(list(pool.map(write, (0, 1))), [True, True])
        self.assertEqual(len(list(self.git.repo.iter_commits())), 3)
        for index in range(2):
            self.assertEqual((self.git.root / f"file-{index}").read_text(), str(index))

    def test_other_process_holds_the_same_writer_fence(self):
        # A plain trusted fixture confirms this is an OS lock, not only a Python mutex.
        with self.git.exclusive():
            lock_path = str(self.git._writer_lock.path)
        code = "import fcntl,sys; f=open(sys.argv[1],'r+'); fcntl.flock(f,fcntl.LOCK_EX); print('held',flush=True); sys.stdin.readline()"
        process = subprocess.Popen([sys.executable, "-u", "-c", code, lock_path],
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        try:
            self.assertEqual(process.stdout.readline().strip(), "held")
            with self.assertRaises(TimeoutError), self.other.exclusive():
                pass
        finally:
            process.communicate("release\n", timeout=5)
        with self.other.exclusive():
            pass

    def test_recovery_cannot_race_an_active_writer(self):
        db = self.root / "vault.db"
        DatabaseClient(db).initialize()
        vault = Vault(db)
        vault.create_issue({"title": "Interrupted"})
        _, session = vault.claim_next()
        snapshot = self.git.proposal_snapshot("Pending", [{"filename": "new", "content": "proposed"}])
        with vault.database.connect() as connection:
            connection.execute("INSERT INTO commit_proposals VALUES ('pending', ?, 'PREPARED', NULL, NULL)", (session,))
            connection.execute("INSERT INTO proposal_evidence VALUES ('pending', ?)", (json.dumps(snapshot),))
        recovery = RecoveryService(db, gatekeeper=self.other, execution_stopped=lambda _: True)
        with self.git.exclusive(), self.assertRaises(TimeoutError):
            recovery.resolve_proposal("pending", actor="test", reason="fixture")
        self.assertEqual(recovery.pending()["proposals"][0]["status"], "PREPARED")
        recovery.resolve_proposal("pending", actor="test", reason="fixture")
        self.assertEqual(recovery.pending()["proposals"], [])

    def test_symlink_lock_is_rejected_without_touching_target(self):
        sentinel = self.root / "sentinel"
        sentinel.write_text("preserve")
        self.git._writer_lock.path.symlink_to(sentinel)
        with self.assertRaises(OSError), self.git.exclusive():
            pass
        self.assertEqual(sentinel.read_text(), "preserve")
        self.git._writer_lock.path.unlink()
        os.mkfifo(self.git._writer_lock.path)
        with self.assertRaises(ValueError), self.git.exclusive():
            pass
