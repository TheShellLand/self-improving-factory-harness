"""Durable single-owner scheduling; retries remain explicit recovery operations."""
import asyncio
from contextlib import contextmanager
import math
import os
from uuid import uuid4

from core.database import DatabaseClient
from core.execution_ownership import ExecutionFenceClient
from core.signals import SignalPulse
from core.vault import Vault


class SchedulerConfig:
    def __init__(self, *, poll_interval=None, shutdown_grace=None, cleanup_wait=None):
        self.poll_interval = self._positive(poll_interval, "SMELT_SCHEDULER_POLL", 0.25)
        self.shutdown_grace = self._positive(shutdown_grace, "SMELT_SHUTDOWN_GRACE", 30)
        self.cleanup_wait = self._positive(cleanup_wait, "SMELT_SHUTDOWN_CLEANUP", 30)

    @staticmethod
    def _positive(value, name, default):
        value = os.getenv(name, str(default)) if value is None else value
        if isinstance(value, bool):
            raise ValueError("Scheduler timing must be finite and positive")
        value = float(value)
        if not math.isfinite(value) or value <= 0:
            raise ValueError("Scheduler timing must be finite and positive")
        return value


class SchedulerClient:
    def __init__(self, database_path):
        self.database = DatabaseClient(database_path)
        with self.database.connect() as connection:
            connection.execute("INSERT OR IGNORE INTO scheduler_state VALUES (1, NULL, 0, 0, 'PAUSED', NULL, 0, 0)")

    def control(self, operation, *, actor, reason, ownership_version, issue_id=None):
        if not isinstance(actor, str) or not actor.strip() or not isinstance(reason, str) or not reason.strip():
            raise ValueError("Scheduler control requires an operator and reason")
        if operation not in ("pause", "resume", "shutdown", "select") or type(ownership_version) is not int:
            raise ValueError("Invalid scheduler control")
        with self.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            state = dict(connection.execute("SELECT * FROM scheduler_state WHERE singleton = 1").fetchone())
            if ownership_version != state["ownership_version"]:
                raise RuntimeError("Scheduler owner changed; inspect current state")
            if operation == "select":
                if issue_id is not None and not connection.execute(
                    "SELECT 1 FROM issues WHERE issue_id = ? AND status IN ('OPEN', 'WAITING')", (issue_id,)).fetchone():
                    raise ValueError("Only queued issues can be selected")
                connection.execute("UPDATE scheduler_state SET selected_issue = ? WHERE singleton = 1", (issue_id,))
            else:
                shutdown = (0 if operation == "resume" else 1 if operation == "shutdown"
                            else state["shutdown_requested"])
                connection.execute("UPDATE scheduler_state SET mode = ?, shutdown_requested = ? WHERE singleton = 1",
                                   ("ENABLED" if operation == "resume" else "PAUSED", shutdown))
            connection.execute("UPDATE scheduler_state SET revision = revision + 1 WHERE singleton = 1")
            current = dict(connection.execute("SELECT * FROM scheduler_state WHERE singleton = 1").fetchone())
            Vault._record(connection, SignalPulse(source_agent="scheduler", action_type="OBSERVATION",
                payload={"operation": operation, "actor": actor, "reason": reason,
                         "previous": state, "current": current}))
        return current

    def status(self):
        with self.database.connect() as connection:
            state = dict(connection.execute("SELECT * FROM scheduler_state WHERE singleton = 1").fetchone())
            state["active_sessions"] = [row[0] for row in connection.execute(
                "SELECT session_id FROM agent_sessions WHERE status = 'RUNNING' ORDER BY start_time")]
            blockers = []
            for table, condition, reason in (("agent_sessions", "status = 'RUNNING'", "Running or interrupted session"),
                    ("commit_proposals", "status = 'PREPARED'", "Unresolved Git proposal"),
                    ("execution_owners", "state != 'STOPPED'", "Unresolved execution ownership"),
                    ("docker_rpc_runs", "phase != 'STOPPED'", "Uncertain Docker RPC termination"),
                    ("docker_rpc_attempts", "phase != 'STOPPED'", "Uncertain prior Docker RPC termination"),
                    ("check_runs", "phase != 'STOPPED'", "Uncertain verification termination")):
                if connection.execute(f"SELECT 1 FROM {table} WHERE {condition} LIMIT 1").fetchone():
                    blockers.append(reason)
            if not state["owner_active"]:
                blockers.append("No active scheduler owner")
            if state["mode"] != "ENABLED":
                blockers.append("Processing paused")
            if state["shutdown_requested"]:
                blockers.append("Shutdown requested")
            state["blockers"] = blockers
            return state


class Scheduler:
    # Dedicated namespace key; session IDs remain random and cannot collide
    # with a lock in this scheduler-only directory.
    LOCK_ID = "00000000-0000-0000-0000-000000000001"

    def __init__(self, coordinator, *, config=None):
        if coordinator.supervisor is None:
            raise ValueError("Scheduling requires supervised execution")
        self.coordinator = coordinator
        self.config = config or SchedulerConfig()
        self.client = SchedulerClient(coordinator.vault.db_path)
        self.owner_id, self.version = None, None
        # Use the existing identity-safe nonreentrant fence in its own directory.
        from core.execution_ownership import ExecutionConfig
        supervisor_config = coordinator.supervisor.config
        fence_config = ExecutionConfig(coordinator.vault.db_path, host_id=supervisor_config.host_id,
                                       fence_directory=supervisor_config.fence_directory / "scheduler")
        self.fences = ExecutionFenceClient(fence_config)

    @contextmanager
    def ownership(self):
        if self.owner_id is not None:
            raise RuntimeError("Scheduler already owns execution")
        with self.fences.hold(self.LOCK_ID):
            owner_id = str(uuid4())
            with self.client.database.connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                connection.execute("UPDATE scheduler_state SET owner_id = ?, owner_active = 1, "
                                   "ownership_version = ownership_version + 1, revision = revision + 1 WHERE singleton = 1",
                                   (owner_id,))
                version = connection.execute("SELECT ownership_version FROM scheduler_state WHERE singleton = 1").fetchone()[0]
                Vault._record(connection, SignalPulse(source_agent="scheduler", action_type="ACTION_START",
                    payload={"operation": "acquire", "owner_id": owner_id, "ownership_version": version}))
            self.owner_id, self.version = owner_id, version
            try:
                yield
            finally:
                try:
                    with self.client.database.connect() as connection:
                        cursor = connection.execute("UPDATE scheduler_state SET owner_active = 0, revision = revision + 1 "
                            "WHERE singleton = 1 AND owner_id = ? AND ownership_version = ?", (owner_id, version))
                        if cursor.rowcount:
                            Vault._record(connection, SignalPulse(source_agent="scheduler", action_type="RESULT",
                                payload={"operation": "release", "owner_id": owner_id, "ownership_version": version}))
                finally:
                    self.owner_id, self.version = None, None

    async def run_once(self):
        if self.owner_id is None:
            raise RuntimeError("Scheduler must acquire ownership before admission")
        return await self.coordinator.run_once(scheduler_owner=self.owner_id, ownership_version=self.version)

    async def _settle(self, attempt, *, cancel=False):
        if cancel:
            attempt.cancel()
        try:
            await asyncio.wait_for(asyncio.shield(attempt),
                                   self.config.cleanup_wait if cancel else self.config.shutdown_grace)
        except TimeoutError:
            if not cancel:
                return await self._settle(attempt, cancel=True)
            # The session/child ownership records and fence remain blockers.
            raise RuntimeError("Worker cleanup did not finish; recovery remains required")
        except asyncio.CancelledError:
            if not attempt.done():
                raise

    async def run(self):
        with self.ownership():
            while not self.client.status()["shutdown_requested"]:
                attempt = asyncio.create_task(self.run_once())
                try:
                    while not attempt.done():
                        await asyncio.wait({attempt}, timeout=self.config.poll_interval)
                        if self.client.status()["shutdown_requested"]:
                            await self._settle(attempt)
                            break
                    attempt.result()
                except asyncio.CancelledError:
                    if not attempt.done():
                        await self._settle(attempt, cancel=True)
                    if self.client.status()["shutdown_requested"]:
                        return
                    # An interrupted child keeps its RUNNING claim. External
                    # cancellation ends the scheduler; it never requeues work.
                    raise
                except Exception as error:
                    self.coordinator.vault.record(SignalPulse(source_agent="scheduler", action_type="OBSERVATION",
                        payload={"operation": "attempt_error", "owner_id": self.owner_id,
                                 "ownership_version": self.version, "error_type": type(error).__name__}))
                finally:
                    if not attempt.done():
                        await self._settle(attempt, cancel=True)
                await asyncio.sleep(self.config.poll_interval)
