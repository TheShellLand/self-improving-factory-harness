import asyncio
from concurrent.futures import ThreadPoolExecutor
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock
import zipfile

from core.config import PiAgentConfig
from core.coordinator import ExecutionOutcome
from core.database import DatabaseClient
from core.evaluation import EvaluationConfig
from core.evaluation_runner import EvaluationRunner
from core.hotloader import HotLoaderModule
from core.strategy_activation import StrategySnapshotClient, StrategyActivationConfig
from core.vault import Vault


class StrategyActivationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temporary = TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.database = self.root / "vault.db"
        DatabaseClient(self.database).initialize()
        self.baseline = {"nested": {"flag": False, "value": None}, "integer": 1}
        self.candidate = {**self.baseline, "candidate_only": [True, 1, "1", None]}
        self.store = StrategySnapshotClient(self.database, authorize_evidence=lambda _: True)
        self.store.initialize(self.baseline)
        self.vault = Vault(self.database)

    async def evaluation(self, *, improvement=True, regression=False):
        client = AsyncMock()
        client.config = PiAgentConfig(provider="test", model="test")
        async def result(prompt, on_event):
            context = json.loads(prompt.split("\nContext:\n")[1])
            case = context["issue"]["title"]
            success, summary = EvaluationConfig.expected[case]
            if improvement and "candidate_only" not in context["strategy"] and case == "sum":
                summary = "wrong"
            if regression and "candidate_only" in context["strategy"] and case == "unicode":
                summary = "wrong"
            on_event({"type": "agent_settled", "aborted": False})
            return ExecutionOutcome(success=success, summary=summary)
        client.run_structured.side_effect = result
        runner = EvaluationRunner(client, provenance={"source_revision": "a" * 40, "pi_version": "test"})
        path = self.root / "evaluation"
        report = await runner.run(path, self.baseline, self.candidate)
        self.assertEqual(report["decision"], "REGRESSION" if regression else
                         "IMPROVEMENT" if improvement else "NO_CHANGE")
        return path

    async def test_activation_restore_and_restart_preserve_exact_types(self):
        path = await self.evaluation()
        self.assertEqual(self.store.activate("activation", 0, path), 1)
        loader = HotLoaderModule(self.database)
        self.assertEqual(loader.sync_once(), 1)
        self.assertEqual(loader.get_active_config(), self.candidate)
        self.assertEqual(self.store.restore("rollback", 1, reason="Host acceptance check failed"), 2)
        self.assertEqual(self.store.restore("rollback", 1, reason="Host acceptance check failed"), 2)
        loader = HotLoaderModule(self.database)
        loader.sync_once()
        self.assertEqual(loader.get_active_config(), self.baseline)
        self.assertNotIn("candidate_only", loader.get_active_config())
        self.assertEqual(loader.accepted_version, 2)
        with self.store.database.connect() as connection:
            rows = connection.execute("SELECT * FROM strategy_snapshots ORDER BY version").fetchall()
        self.assertEqual(len(rows), 3)
        with zipfile.ZipFile(io.BytesIO(rows[1]["evidence"])) as archive:
            self.assertEqual(json.loads(archive.read("manifest.json"))["report"]["decision"], "IMPROVEMENT")
        # Retrying after a lost response uses durable evidence even if originals are gone.
        (path / "manifest.json").unlink()
        self.assertEqual(self.store.activate("activation", 0, path), 1)
        self.assertEqual(self.store.active()["version"], 2)

    async def test_non_improvement_and_unauthorized_evidence_do_not_activate(self):
        path = await self.evaluation(improvement=False)
        with self.assertRaisesRegex(ValueError, "IMPROVEMENT"):
            self.store.activate("no-change", 0, path)
        self.assertEqual(self.store.active()["version"], 0)
        with self.store.database.connect() as connection:
            rejections = connection.execute("SELECT payload FROM trace_signals "
                "WHERE source_agent = 'strategy-activation' AND action_type = 'OBSERVATION'").fetchall()
        self.assertEqual(json.loads(rejections[0][0])["decision"], "REJECTED")

    async def test_authorization_tampering_budget_and_stale_versions(self):
        path = await self.evaluation()
        unauthorized = StrategySnapshotClient(self.database)
        with self.assertRaises(PermissionError):
            unauthorized.activate("unauthorized", 0, path)
        tiny = StrategySnapshotClient(self.database, config=StrategyActivationConfig(max_evidence_bytes=1))
        with self.assertRaisesRegex(ValueError, "budget"):
            tiny.activate("budget", 0, path)
        artifact = path / "baseline-sum-1.json"
        original = artifact.read_bytes()
        artifact.write_text("{}")
        with self.assertRaisesRegex(ValueError, "IMPROVEMENT"):
            self.store.activate("tampered", 0, path)
        artifact.write_bytes(original)
        self.assertEqual(self.store.activate("good", 0, path), 1)
        with self.assertRaisesRegex(ValueError, "stale"):
            self.store.activate("stale", 0, path)
        with self.assertRaisesRegex(ValueError, "different request"):
            self.store.activate("good", 1, path)
        self.store.restore("restoration", 1, reason="failed acceptance")
        with self.assertRaisesRegex(ValueError, "stale"):
            self.store.restore("stale-restoration", 1, reason="late")

    async def test_harmful_evaluation_leaves_baseline_active(self):
        path = await self.evaluation(regression=True)
        with self.assertRaisesRegex(ValueError, "IMPROVEMENT"):
            self.store.activate("harmful", 0, path)
        self.assertEqual(self.store.active()["snapshot"], self.baseline)

    async def test_baseline_hash_is_checked_alongside_version(self):
        path = await self.evaluation()
        other_path = self.root / "other.db"
        DatabaseClient(other_path).initialize()
        other = StrategySnapshotClient(other_path, authorize_evidence=lambda _: True)
        other.initialize({})
        with self.assertRaisesRegex(ValueError, "stale"):
            other.activate("wrong-baseline", 0, path)
        self.assertEqual(other.active()["version"], 0)

    def test_invalid_snapshots_rejected(self):
        for snapshot in ("{}", [], None, {"value": float("nan")}, {1: "key"}):
            with self.subTest(snapshot=snapshot), self.assertRaises(ValueError):
                self.store.encoded(snapshot)

    async def test_concurrent_activation_accepts_one_baseline(self):
        path = await self.evaluation()
        def activate(identifier):
            try:
                return self.store.activate(identifier, 0, path)
            except ValueError:
                return "rejected"
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(activate, ("first", "second")))
        self.assertEqual(outcomes.count(1), 1)
        self.assertEqual(outcomes.count("rejected"), 1)
        self.assertEqual(self.store.active()["version"], 1)

    async def test_claim_keeps_baseline_after_concurrent_activation(self):
        path = await self.evaluation()
        self.vault.create_issue({"title": "captured baseline"})
        _, session = self.vault.claim_next()
        self.store.activate("activate", 0, path)
        self.assertEqual(self.vault.session_strategy(session), self.baseline)
        self.vault.finish(session, True, "done")
        self.vault.create_issue({"title": "new candidate"})
        _, next_session = self.vault.claim_next()
        self.assertEqual(self.vault.session_strategy(next_session), self.candidate)

    async def test_corrupt_accepted_snapshot_blocks_claim_without_mutation(self):
        self.vault.create_issue({"title": "blocked"})
        with self.store.database.connect() as connection:
            connection.execute("UPDATE strategy_snapshots SET snapshot = '{}' WHERE version = 0")
        with self.assertRaisesRegex(ValueError, "corrupt"):
            self.vault.claim_next()
        with self.assertRaisesRegex(ValueError, "corrupt"):
            HotLoaderModule(self.database).sync_once()
        with self.store.database.connect() as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM agent_sessions").fetchone()[0], 0)

    async def test_failed_transaction_cannot_advance_pointer(self):
        path = await self.evaluation()
        with self.store.database.connect() as connection:
            connection.execute("CREATE TRIGGER reject_strategy_audit BEFORE INSERT ON trace_signals "
                "WHEN NEW.source_agent = 'strategy-activation' AND NEW.action_type = 'REFLECTION' "
                "BEGIN SELECT RAISE(ABORT, 'injected failure'); END")
        with self.assertRaises(Exception):
            self.store.activate("crash", 0, path)
        self.assertEqual(self.store.active()["version"], 0)
        with self.store.database.connect() as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM strategy_snapshots").fetchone()[0], 1)

    async def test_legacy_reflection_is_not_adopted_after_snapshot_initialization(self):
        with self.store.database.connect() as connection:
            connection.execute("INSERT INTO knowledge_updates "
                "(applied_at, version_number, logic_description, prompt_weights) VALUES (1, 1, 'candidate', ?)",
                (json.dumps({"unverified": True}),))
        loader = HotLoaderModule(self.database)
        loader.sync_once()
        self.assertEqual(loader.get_active_config(), self.baseline)


if __name__ == "__main__":
    unittest.main()
