"""Connect the local factory API to the supervised Docker worker."""
import asyncio
import logging

from core.coordinator import Coordinator
from core.docker_rpc import DockerRpcRunner
from core.evolution import EvolutionEngine
from core.execution_ownership import ExecutionConfig, ExecutionSupervisor
from core.hotloader import HotLoaderModule
from core.scheduler import Scheduler
from core.vault import Vault


class FactoryWorker:
    def __init__(self, database_path, agent_config):
        vault = Vault(database_path)
        vault.database.initialize()
        supervisor = ExecutionSupervisor(database_path, config=ExecutionConfig(
            database_path, host_id="smelt-local-factory"))
        self.coordinator = Coordinator(
            vault, DockerRpcRunner(vault, agent_config),
            EvolutionEngine(database_path, reflection_provider=lambda *_: None),
            HotLoaderModule(database_path), supervisor=supervisor,
        )
        self.scheduler = Scheduler(self.coordinator)
        self.task = None
        self.loop = None
        self.resume_requested = False
        self.closing = False

    def _start_worker(self):
        if self.closing or (self.task is not None and not self.task.done()):
            return
        self.resume_requested = False
        self.task = self.loop.create_task(self.scheduler.run())
        self.task.add_done_callback(self._finished)

    def _finished(self, task):
        if not task.cancelled() and (error := task.exception()) is not None:
            logging.getLogger(__name__).error("Factory worker stopped: %s", type(error).__name__)
        if self.resume_requested:
            self._start_worker()

    async def start(self):
        self.loop = asyncio.get_running_loop()
        self._start_worker()
        await asyncio.sleep(0)

    def notify(self, operation):
        self.loop.call_soon_threadsafe(self._notify, operation)

    def _notify(self, operation):
        self.resume_requested = operation == "resume"
        if self.resume_requested:
            self._start_worker()

    def status(self):
        return {
            "configured": True,
            "running": self.task is not None and not self.task.done(),
            "active_session_id": self.coordinator.active_session_id,
        }

    async def close(self):
        self.closing = True
        if self.task is None:
            return
        if self.scheduler.owner_id is not None:
            self.scheduler.client.control(
                "shutdown", actor="factory-shutdown", reason="Factory server closing",
                ownership_version=self.scheduler.version,
            )
        await asyncio.gather(self.task, return_exceptions=True)
