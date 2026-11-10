import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock

from core.coordinator import Coordinator, ExecutionOutcome
from core.critic import CriticModule
from core.database import DatabaseClient
from core.evolution import EvolutionEngine
from core.hotloader import HotLoaderModule
from core.pi_client import PiAgentError
from core.reflection_client import PiReflectionClient, ReflectionConfig
from core.signals import SignalPulse
from core.strategy_activation import StrategySnapshotClient
from core.vault import Vault


class ReflectionClientTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temporary = TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.database = Path(self.temporary.name) / "vault.db"
        DatabaseClient(self.database).initialize()
        self.vault = Vault(self.database)
        self.store = StrategySnapshotClient(self.database)
        self.store.initialize({"accepted": True})
        self.vault.create_issue({"title": "Example"})
        self.issue, self.session = self.vault.claim_next()
        self.vault.record(SignalPulse(source_agent="runner", action_type="RESULT",
            payload={"session_id": self.session, "success": False, "summary": "Insufficient context"}))
        self.client = AsyncMock()
        self.provider = PiReflectionClient(self.vault, self.client)

    def traces(self):
        return CriticModule(self.database).correlate_failures_to_signals(self.session)

    def updates(self):
        with self.vault.database.connect() as connection:
            return connection.execute("SELECT COUNT(*) FROM knowledge_updates").fetchone()[0]

    async def test_analysis_proposal_is_retained_and_not_activated(self):
        async def infer(prompt, on_event):
            context = json.loads(prompt.split("\nEvidence:\n")[1])
            self.assertEqual(context["session_id"], self.session)
            self.assertEqual(len(context["traces"]), 1)
            on_event({"type": "agent_settled", "aborted": False})
            return {"text": '{"logic_description":"Request missing context",'
                            '"prompt_weights":{"ask_context":true}}'}
        self.client.run_inference.side_effect = infer
        engine = EvolutionEngine(self.database, self.provider)
        self.assertEqual(await engine.reflect_session_async(self.issue, self.session), 1)
        self.assertEqual(await engine.reflect_session_async(self.issue, self.session), 1)
        self.assertEqual(self.client.run_inference.await_count, 1)
        loader = HotLoaderModule(self.database)
        loader.sync_once()
        self.assertEqual(loader.get_active_config(), {"accepted": True})
        with self.vault.database.connect() as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM trace_signals "
                "WHERE source_agent = 'pi-reflection'").fetchone()[0], 1)

    async def test_invalid_null_and_failed_results_do_not_create_updates(self):
        engine = EvolutionEngine(self.database, self.provider)
        for text in ("not json", "[]", '{"logic_description":"ok","prompt_weights":{"a":NaN}}',
                     '{"logic_description":"ok","logic_description":"duplicate","prompt_weights":{}}',
                     '{"logic_description":"ok","prompt_weights":{},"unknown":true}'):
            self.client.run_inference.return_value = {"text": text}
            with self.subTest(text=text), self.assertRaises(PiAgentError):
                await engine.reflect_session_async(self.issue, self.session)
        self.client.run_inference.return_value = {"text": "null"}
        self.assertIsNone(await engine.reflect_session_async(self.issue, self.session))
        self.client.run_inference.side_effect = PiAgentError("provider unavailable")
        with self.assertRaises(PiAgentError):
            await engine.reflect_session_async(self.issue, self.session)
        self.assertEqual(self.updates(), 0)
        self.assertEqual(self.store.active()["version"], 0)

    async def test_evidence_mismatch_and_budget_fail_before_invocation(self):
        wrong = {**self.issue, "issue_id": "different"}
        with self.assertRaisesRegex(ValueError, "belong"):
            await self.provider(wrong, self.traces())
        other = {**self.traces()[0], "payload": json.dumps({"session_id": "other"})}
        with self.assertRaisesRegex(ValueError, "exact session"):
            await self.provider(self.issue, self.traces() + [other])
        self.provider.config = ReflectionConfig(max_evidence_bytes=1)
        with self.assertRaisesRegex(ValueError, "budget"):
            await self.provider(self.issue, self.traces())
        self.client.run_inference.assert_not_awaited()

    async def test_cancellation_keeps_coordinator_claim_and_does_not_adopt(self):
        self.vault.finish(self.session, False, "setup complete")
        self.vault.create_issue({"title": "Cancelled reflection"})
        self.client.run_inference.side_effect = asyncio.CancelledError()
        async def runner(*_):
            return ExecutionOutcome(success=True, summary="Done")
        coordinator = Coordinator(self.vault, runner, EvolutionEngine(self.database, self.provider),
                                  HotLoaderModule(self.database))
        with self.assertRaises(asyncio.CancelledError):
            await coordinator.run_once()
        self.assertIsNone(self.vault.claim_next())
        self.assertEqual(self.updates(), 0)

    async def test_model_analysis_requires_snapshot_gate(self):
        other = Path(self.temporary.name) / "legacy.db"
        DatabaseClient(other).initialize()
        provider = PiReflectionClient(Vault(other), self.client)
        with self.assertRaisesRegex(ValueError, "snapshot mode"):
            await provider(self.issue, self.traces())
        self.client.run_inference.assert_not_awaited()
