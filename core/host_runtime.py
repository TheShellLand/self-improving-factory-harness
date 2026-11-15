"""Native Docker-host composition for the authorized browser control plane."""
import asyncio
import json
import os
from pathlib import Path

from core.commit_service import CommitService
from core.config import ApiConfig, DatabaseConfig
from core.coordinator import Coordinator
from core.database import DatabaseClient
from core.docker_provider import DockerProviderConfig
from core.docker_rpc import DockerRpcClient, DockerRpcConfig, DockerRpcRunner, ExecutionUncertain
from core.evaluation_registry import EvaluationRegistryClient
from core.evolution import EvolutionEngine
from core.execution_ownership import ExecutionConfig, ExecutionSupervisor
from core.execution_stop import ExecutionStopClient
from core.gatekeeper import GitClient
from core.goal_admission import GoalAdmissionClient, GoalDispatchRunner, GoalPolicyConfig
from core.hotloader import HotLoaderModule
from core.operator_auth import OperatorAuthClient
from core.proposal_verification import ProposalVerificationClient, ProposalVerificationConfig
from core.recovery import RecoveryService
from core.reflection_client import PiReflectionClient
from core.scheduler import Scheduler, SchedulerConfig
from core.strategy import StrategyProposal
from core.strategy_activation import StrategySnapshotClient
from core.vault import Vault


class HostRuntimeConfig:
    def __init__(self):
        self.database = DatabaseConfig()
        self.api = ApiConfig()
        self.execution = ExecutionConfig(self.database.database_path)
        self.scheduler = SchedulerConfig()
        self.goals = GoalPolicyConfig()
        self.repository = Path(os.getenv("SIFH_REPO_PATH", str(Path.cwd()))).resolve()
        self.operator_auth = OperatorAuthClient()
        authentication = self.operator_auth.configuration()
        if not self.api.tls_cert_file and (not authentication.allow_http or self.api.host not in ("127.0.0.1", "localhost", "::1")):
            raise ValueError("Configure TLS or explicitly allow HTTP on a loopback-only listener")
        provider = os.getenv("SIFH_PROVIDER")
        model = os.getenv("SIFH_MODEL")
        self.provider = DockerProviderConfig(provider, model)
        self.model = DockerRpcConfig(provider=provider, model=model, provider_config=self.provider,
                                     network=os.getenv("SIFH_AGENT_NETWORK", "bridge"))
        self.model.credentials()
        checks = json.loads(os.getenv("SIFH_CHECK_COMMANDS", '[["python","-m","unittest","discover","-s","tests","-q"]]'),
                            object_pairs_hook=StrategyProposal.unique_object)
        self.verification = ProposalVerificationConfig(image=os.getenv("SIFH_CHECK_IMAGE", "sifh_runtime"), checks=checks)
        reflection = os.getenv("SIFH_REFLECTION_ENABLED", "true")
        if reflection not in ("true", "false"):
            raise ValueError("SIFH_REFLECTION_ENABLED must be true or false")
        self.reflection_enabled = reflection == "true"
        self.baseline = json.loads(os.getenv("SIFH_STRATEGY_BASELINE", "{}"), object_pairs_hook=StrategyProposal.unique_object)
        StrategySnapshotClient.encoded(self.baseline)
        self.legacy_update_id = int(os.getenv("SIFH_LEGACY_STRATEGY_UPDATE_ID", "0"))
        if self.legacy_update_id < 0:
            raise ValueError("Legacy strategy watermark must be nonnegative")
        self.evaluation_directory = os.getenv("SIFH_EVALUATION_DIRECTORY")


class SessionReflectionClient:
    def __init__(self, vault, model_config):
        self.vault, self.model_config = vault, model_config

    async def __call__(self, issue, traces):
        selected = []
        for trace in traces:
            payload = json.loads(trace["payload"])
            event = payload.get("event", {})
            if (trace["action_type"] == "RESULT" or trace["source_agent"] == "goal"
                    or event.get("type") == "message_end" and event.get("message", {}).get("role") == "assistant"):
                selected.append(trace)
        sessions = {json.loads(trace["payload"]).get("session_id") for trace in selected}
        if len(sessions) != 1 or not next(iter(sessions), None):
            raise ValueError("Reflection requires exact-session host-selected evidence")
        client = DockerRpcClient(self.vault, next(iter(sessions)), self.model_config)
        return await PiReflectionClient(self.vault, client)(issue, selected)


class HostRuntimeClient:
    def __init__(self, config=None):
        self.config = config or HostRuntimeConfig()
        self.database = DatabaseClient(config=self.config.database)
        self.database.initialize()
        self.vault = Vault(self.config.database.database_path)
        self.gatekeeper = GitClient(self.config.repository)
        snapshots = StrategySnapshotClient(self.vault.db_path)
        if snapshots.active() is None:
            snapshots.initialize(self.config.baseline, expected_legacy_update_id=self.config.legacy_update_id)
        if self.config.evaluation_directory:
            EvaluationRegistryClient(self.vault).register(self.config.evaluation_directory,
                actor="host-startup", reason="Configured diagnostic comparison evidence")
        self.supervisor = ExecutionSupervisor(self.vault.db_path, config=self.config.execution)
        self.stop = ExecutionStopClient(self.supervisor)
        self.recovery = RecoveryService(self.vault.db_path, execution_stopped=self.stop, gatekeeper=self.gatekeeper)
        self.verification = ProposalVerificationClient(self.vault, self.gatekeeper, self.config.verification)
        self.goals = GoalAdmissionClient(self.vault, self.config.goals, verification=self.verification)
        runner = GoalDispatchRunner(DockerRpcRunner(self.vault, self.config.model), self.goals)
        reflection = SessionReflectionClient(self.vault, self.config.model) if self.config.reflection_enabled else lambda *_: None
        self.coordinator = Coordinator(self.vault, runner, EvolutionEngine(self.vault.db_path, reflection),
            HotLoaderModule(self.vault.db_path), CommitService(self.vault.db_path, self.gatekeeper, verification=self.verification),
            supervisor=self.supervisor)
        self.scheduler = Scheduler(self.coordinator, config=self.config.scheduler)
        self._task = None
        self._loop = None
        self._closing = False
        self._resume_requested = False
        self.last_error = None

    async def start(self):
        self._loop = asyncio.get_running_loop()
        self._start_worker()
        await asyncio.sleep(0)

    def _start_worker(self):
        if self._closing or self._task is not None and not self._task.done():
            return
        self._resume_requested = False
        self._task = self._loop.create_task(self.scheduler.run())
        self._task.add_done_callback(self._finished)

    def _finished(self, task):
        if task.cancelled():
            self.last_error = "CancelledError"
        else:
            error = task.exception()
            self.last_error = type(error).__name__ if error is not None else None
        if self._resume_requested and not self._closing:
            self._start_worker()

    def notify(self, operation):
        if self._loop is None or self._closing:
            raise RuntimeError("Host worker lifecycle is unavailable")
        def deliver():
            self._resume_requested = operation == "resume"
            if operation == "resume":
                self._start_worker()
        self._loop.call_soon_threadsafe(deliver)

    def status(self):
        return {"configured": True, "running": self._task is not None and not self._task.done(),
                "active_session_id": self.coordinator.active_session_id, "last_error": self.last_error,
                "shutdown_grace_seconds": self.config.scheduler.shutdown_grace}

    async def close(self):
        self._closing = True
        if self.scheduler.owner_id is not None:
            try:
                self.scheduler.client.control("shutdown", actor="host-shutdown", reason="Host server closing",
                                              ownership_version=self.scheduler.version)
            except (ValueError, RuntimeError):
                pass
        if self._task is not None and not self._task.done():
            try:
                await asyncio.wait_for(asyncio.shield(self._task),
                    self.config.scheduler.shutdown_grace + self.config.scheduler.cleanup_wait + 2)
            except (asyncio.CancelledError, ExecutionUncertain, Exception):
                self._task.cancel()
                try:
                    await asyncio.wait_for(asyncio.shield(self._task), self.config.scheduler.cleanup_wait)
                except (asyncio.CancelledError, ExecutionUncertain, Exception):
                    pass
        self.gatekeeper.repo.close()

    def application(self):
        from ui_backend.bridge import create_app
        return create_app(self.vault.db_path, recovery_service=self.recovery, api_config=self.config.api,
            auth_client=self.config.operator_auth, scheduler_client=self.scheduler.client, goal_service=self.goals,
            gatekeeper=self.gatekeeper, worker_notify=self.notify, worker_status=self.status, lifecycle=self)
