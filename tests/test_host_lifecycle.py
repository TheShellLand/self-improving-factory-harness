import asyncio
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from core.host_runtime import HostRuntimeClient


class HostLifecycleTests(unittest.IsolatedAsyncioTestCase):
    def host(self):
        host = HostRuntimeClient.__new__(HostRuntimeClient)
        host._task = host._loop = None
        host._closing = host._resume_requested = False
        host.last_error = None
        host.config = SimpleNamespace(scheduler=SimpleNamespace(shutdown_grace=.01, cleanup_wait=.1))
        host.coordinator = SimpleNamespace(active_session_id=None)
        host.gatekeeper = Mock()
        host.scheduler = SimpleNamespace(owner_id=None)
        return host

    async def test_resume_during_shutdown_restarts_once_after_old_worker_finishes(self):
        host = self.host()
        release = asyncio.Event()
        calls = []
        async def run():
            calls.append(len(calls))
            await release.wait()
            release.clear()
        host.scheduler.run = run
        await host.start()
        original = host._task
        host.notify("resume")
        await asyncio.sleep(0)
        self.assertIs(host._task, original)
        release.set()
        for _ in range(5):
            await asyncio.sleep(0)
        self.assertEqual(len(calls), 2)
        self.assertIsNot(host._task, original)
        await host.close()
        host.gatekeeper.repo.close.assert_called_once()

    async def test_shutdown_cancels_bounded_worker_and_does_not_restart(self):
        host = self.host()
        stopped = asyncio.Event()
        async def run():
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()
        host.scheduler.run = run
        await host.start()
        await host.close()
        self.assertTrue(stopped.is_set())
        self.assertFalse(host.status()["running"])
        self.assertTrue(host._closing)
