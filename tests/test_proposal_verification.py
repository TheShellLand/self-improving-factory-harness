from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from core.gatekeeper import GitClient
from core.proposal_verification import ProposalCheckoutClient, ProposalVerificationConfig


class ProposalCheckoutTests(unittest.TestCase):
    def setUp(self):
        self.temporary = TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name) / "parent"
        self.git = GitClient(self.root, create=True)
        with self.git.repo.config_writer() as writer:
            writer.set_value("user", "name", "Test")
            writer.set_value("user", "email", "test@example.invalid")
        (self.root / "value.txt").write_text("before")
        self.git.repo.index.add(["value.txt"])
        self.git.repo.index.commit("Baseline")
        self.addCleanup(self.git.repo.close)
        self.client = ProposalCheckoutClient(self.git)
        self.changes = [{"filename": "value.txt", "content": "after\n東京"},
                        {"filename": "new/file.txt", "content": "new"}]

    def test_materialization_preserves_parent_and_independent_metadata(self):
        head = self.git.get_last_commit()
        index = Path(self.git.repo.index.path).read_bytes()
        snapshot = self.client.capture("Proposed change", self.changes)
        with self.client.materialize(snapshot, self.changes) as checkout:
            self.assertEqual((checkout / "value.txt").read_bytes(), "after\n東京".encode())
            self.assertEqual((checkout / "new/file.txt").read_text(), "new")
            self.assertTrue((checkout / ".git").is_dir())
            self.assertFalse((checkout / ".git/objects/info/alternates").exists())
            (checkout / ".git/config").write_text("discarded metadata")
        self.assertFalse(checkout.exists())
        self.assertEqual(self.git.get_last_commit(), head)
        self.assertEqual((self.root / "value.txt").read_text(), "before")
        self.assertEqual(Path(self.git.repo.index.path).read_bytes(), index)
        self.assertFalse((self.root / "new").exists())

    def test_stale_and_altered_proposals_rejected(self):
        snapshot = self.client.capture("Proposed change", self.changes)
        altered = [{**self.changes[0], "content": "different"}]
        with self.assertRaises(ValueError), self.client.materialize(snapshot, altered):
            pass
        self.git.repo.index.commit("Intervening commit")
        with self.assertRaises(ValueError), self.client.materialize(snapshot, self.changes):
            pass

    def test_unsafe_paths_and_dirty_parent_rejected(self):
        for path in ("../escape", ".git/config", "/absolute"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.client.capture("Bad", [{"filename": path, "content": "bad"}])
        (self.root / "untracked").write_text("unrelated")
        with self.assertRaisesRegex(ValueError, "clean"):
            self.client.capture("Dirty", self.changes)

    def test_policy_requires_host_checks_and_bounded_settings(self):
        for options in ({}, {"checks": []}, {"checks": ["python -m unittest"]},
                        {"checks": [["python"]], "timeout": 0},
                        {"checks": [["python"]], "max_output_bytes": True},
                        {"checks": [["python"]], "cpus": "9" * 400}):
            with self.subTest(options=options), self.assertRaises(ValueError):
                ProposalVerificationConfig(**options)
        self.assertEqual(ProposalVerificationConfig(checks=[["python", "-V"]]).policy()["network"], "none")
