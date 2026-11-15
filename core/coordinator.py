"""One-at-a-time issue processing with explicit execution and reflection adapters.

This module does not select a model, run a daemon, or interpret pi RPC events.
The host supplies an async runner returning ExecutionOutcome.
"""
import inspect
from contextlib import nullcontext

from pydantic import BaseModel, ConfigDict, Field

from core.observer import ObserverModule
from core.signals import SignalPulse


class FileChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    filename: str = Field(min_length=1)
    content: str


class ExecutionOutcome(BaseModel):
    model_config = ConfigDict(extra="forbid")
    success: bool = Field(strict=True)
    summary: str
    observations: list[dict] = Field(default_factory=list)
    file_changes: list[FileChange] = Field(default_factory=list)
    commit_message: str = ""


class Coordinator:
    def __init__(self, vault, runner, evolution, hotloader, commit_service=None, *, supervisor=None):
        self.vault = vault
        self.runner = runner
        self.evolution = evolution
        self.hotloader = hotloader
        self.commit_service = commit_service
        self.supervisor = supervisor
        self.active_session_id = None

    async def run_once(self, *, scheduler_owner=None, ownership_version=None):
        """Process at most one issue. Failed attempts remain visible, not requeued.

        Cancellation leaves the session RUNNING so another worker cannot overlap
        an execution that may still be alive. Recovery must reconcile it first.
        """
        claim = self.vault.claim_next(scheduler_owner=scheduler_owner, ownership_version=ownership_version)
        if claim is None:
            return None
        issue, session_id = claim
        self.active_session_id = session_id
        try:
            with self.supervisor.execution(session_id) if self.supervisor else nullcontext():
                return await self._execute(issue, session_id)
        finally:
            self.active_session_id = None

    async def _execute(self, issue, session_id):
        try:
            self.hotloader.sync_once()
            strategy = self.vault.session_strategy(session_id)
            if strategy is None:
                strategy = self.hotloader.get_active_config()
            outcome = ExecutionOutcome.model_validate(await self.runner(
                issue, session_id, strategy))
            observer = ObserverModule(self.vault)
            for payload in outcome.observations:
                observer.process_telemetry(SignalPulse(
                    source_agent="runner", action_type="OBSERVATION",
                    payload={**payload, "session_id": session_id}).model_dump())
            self.vault.record(SignalPulse(source_agent="runner", action_type="RESULT", payload={
                "session_id": session_id, "success": outcome.success, "summary": outcome.summary}))
            if outcome.success and outcome.file_changes:
                if self.commit_service is None:
                    raise RuntimeError("Code changes require the configured gatekeeper")
                changes = [change.model_dump() for change in outcome.file_changes]
                verification_id = await self.commit_service.verify(session_id, outcome.commit_message, changes)
                commit_sha = self.commit_service.apply(session_id, outcome.commit_message, changes,
                                                       verification_id=verification_id)
                from core.goal_store import GoalStore
                GoalStore(self.vault).complete_source(session_id, verification_id, commit_sha)
            reflection = self.evolution.reflect_session(issue, session_id)
            if inspect.isawaitable(reflection):
                await reflection
            self.hotloader.sync_once()
            self.vault.finish(session_id, outcome.success, outcome.summary)
        except Exception as error:
            self.vault.finish(session_id, False, str(error))
            raise
        return session_id
