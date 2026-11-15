import asyncio
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from core.docker_provider import DockerProviderConfig
from core.pi_client import PiAgentError
from scripts.check_live_strategy import PrivatePiClient, PrivatePiConfig


class TestLiveStrategyClient(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.provider = DockerProviderConfig("fixture", "local", base_url="http://model.invalid/v1", credential_name="TEST_MODEL_KEY")
        self.config = PrivatePiConfig(self.provider, self.temp.name)
        self.client = PrivatePiClient(self.config)

    async def test_each_operation_gets_private_reference_only_configuration_and_no_shared_state(self):
        paths = []
        async def operation(*args, **kwargs):
            environment = self.config.environment()
            path = Path(environment["PI_CODING_AGENT_DIR"])
            paths.append(path)
            self.assertEqual(environment["TEST_MODEL_KEY"], ' "exact value" ')
            self.assertNotIn(' "exact value" ', (path / "models.json").read_text())
            self.assertEqual((path / "models.json").read_bytes(), self.config.definition)
            self.assertFalse((path / "auth.json").exists())
            (path / "settings.json").write_text('{"operation_local":true}')
            return {"text": "result"}
        with patch.dict(os.environ, {"TEST_MODEL_KEY": ' "exact value" '}):
            with patch("core.pi_client.PiClient.perform_action", side_effect=operation):
                await self.client.perform_action("get_state")
                await self.client.perform_action("get_state")
        self.assertNotEqual(paths[0], paths[1])
        self.assertTrue(all(not path.exists() for path in paths))
        self.assertIsNone(self.config.agent_directory)

    async def test_definition_drift_is_rejected_even_after_provider_failure(self):
        async def failed(*args, **kwargs):
            self.provider.max_tokens += 1
            raise PiAgentError("provider failed")
        with patch("core.pi_client.PiClient.perform_action", side_effect=failed):
            with self.assertRaisesRegex(ValueError, "definition drifted"):
                await self.client.perform_action("get_state")
        self.assertIsNone(self.config.agent_directory)

    async def test_runtime_configuration_mutation_cannot_escape_postflight_check(self):
        async def changed(*args, **kwargs):
            (self.config.agent_directory / "models.json").write_text("{}")
            return {"text": "untrusted result"}
        with patch("core.pi_client.PiClient.perform_action", side_effect=changed):
            with self.assertRaisesRegex(ValueError, "Runtime model definition"):
                await self.client.perform_action("get_state")
        self.assertEqual(list(Path(self.temp.name).iterdir()), [])

    async def test_simultaneous_operations_cannot_overlap_model_execution(self):
        active = maximum = 0
        async def operation(*args, **kwargs):
            nonlocal active, maximum
            active += 1
            maximum = max(maximum, active)
            await asyncio.sleep(0.01)
            active -= 1
            return {}
        with patch("core.pi_client.PiClient.perform_action", side_effect=operation):
            await asyncio.gather(self.client.perform_action("get_state"), self.client.perform_action("get_state"))
        self.assertEqual(maximum, 1)
