import io
import json
import os
import tarfile
import unittest
from unittest.mock import AsyncMock, patch

from core.docker_provider import DockerProviderConfig
from core.docker_rpc import DockerRpcClient, DockerRpcConfig


class TestDockerProvider(unittest.IsolatedAsyncioTestCase):
    def provider(self, **kwargs):
        return DockerProviderConfig("fixture", "local", base_url="http://model.invalid/v1",
                                    credential_name="SMELT_TEST_MODEL_TOKEN", **kwargs)

    def test_environment_credentials_are_exact_and_never_copied_into_definition(self):
        provider = self.provider()
        token = ' "literal-token" '
        with patch.dict(os.environ, {"SMELT_TEST_MODEL_TOKEN": token}):
            config = DockerRpcConfig(provider="fixture", model="local", provider_config=provider)
            self.assertEqual(provider.credential(), token)
            self.assertEqual(config.credentials(), {"SMELT_TEST_MODEL_TOKEN": token})
            self.assertNotIn(token, provider.encoded().decode())
            self.assertIn("$SMELT_TEST_MODEL_TOKEN", provider.encoded().decode())
            self.assertEqual(config.argv()[-2:], ["--thinking", "off"])
            argv = config.create_argv("container", "session")
            self.assertIn("SMELT_TEST_MODEL_TOKEN", argv)
            self.assertNotIn(token, argv)

    def test_invalid_or_mismatched_provider_settings_fail_before_launch(self):
        for url in ("http://user:secret@model/v1", "http://model/v1?token=secret", "file:///tmp/model"):
            with self.assertRaises(ValueError):
                DockerProviderConfig("fixture", "local", base_url=url, credential_name="TOKEN")
        with self.assertRaises(ValueError):
            DockerRpcConfig(provider="different", model="local", provider_config=self.provider())
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(ValueError):
                self.provider().credential()

    async def test_only_bounded_environment_reference_file_is_copied(self):
        config = DockerRpcConfig(provider="fixture", model="local", provider_config=self.provider())
        client = DockerRpcClient(None, "fixture", config)
        client._command = AsyncMock(return_value=(0, b""))
        await client._install_provider("child")
        call = client._command.call_args
        self.assertEqual(call.args, ("cp", "-a", "-", "child:/home/node/.pi/agent/"))
        with tarfile.open(fileobj=io.BytesIO(call.kwargs["input_bytes"])) as archive:
            self.assertEqual(archive.getnames(), ["models.json"])
            info = archive.getmember("models.json")
            self.assertEqual((info.uid, info.gid, info.mode), (1000, 1000, 0o600))
            self.assertEqual(json.load(archive.extractfile(info)), self.provider().definition())
        client._command = AsyncMock(return_value=(1, b""))
        with self.assertRaises(RuntimeError):
            await client._install_provider("child")
