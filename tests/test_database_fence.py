from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest

from core.database import DatabaseClient
from core.database_fence import DatabaseFenceClient, DatabaseFenceConfig
from core.vault import Vault


class TestDatabaseFence(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "vault.db"
        self.database = DatabaseClient(self.path)
        self.database.initialize()

    def test_capture_excludes_independent_connection_writers(self):
        outcome = []
        def writer():
            database = DatabaseClient(self.path)
            database.fence.config = DatabaseFenceConfig(0.03)
            try:
                with database.connect() as connection:
                    connection.execute("INSERT INTO issues (issue_id, title, status) VALUES ('blocked', 'blocked', 'OPEN')")
            except TimeoutError:
                outcome.append("blocked")
        with self.database.frozen():
            thread = threading.Thread(target=writer)
            thread.start()
            thread.join(1)
            self.assertFalse(thread.is_alive())
            with DatabaseClient(self.path).connect() as connection:
                self.assertIsNone(connection.execute("SELECT 1 FROM issues").fetchone())
        self.assertEqual(outcome, ["blocked"])
        Vault(self.path).create_issue({"title": "allowed"})

    def test_existing_writer_prevents_capture_without_mutating_data(self):
        outcomes = []
        def capture():
            fence = DatabaseFenceClient(self.path, DatabaseFenceConfig(0.03))
            try:
                with fence.exclusive():
                    outcomes.append("incorrect")
            except TimeoutError:
                outcomes.append("refused")
        with self.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            thread = threading.Thread(target=capture)
            thread.start()
            thread.join(1)
            self.assertFalse(thread.is_alive())
        self.assertEqual(outcomes, ["refused"])

    def test_nested_capture_and_same_thread_connections_preserve_exclusion(self):
        other = DatabaseClient(self.path)
        with self.database.frozen(), other.frozen():
            self.assertTrue(other.fence.exclusive_held)
            with other.connect() as connection:
                self.assertEqual(connection.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        self.assertFalse(other.fence.exclusive_held)
        with other.connect():
            with self.assertRaisesRegex(RuntimeError, "Close database"):
                with self.database.frozen():
                    pass

    def test_symlink_fence_is_refused(self):
        self.database.fence.path.unlink()
        self.database.fence.path.symlink_to(self.path)
        with self.assertRaises(OSError):
            with self.database.frozen():
                pass
