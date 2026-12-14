"""Durable execution ownership and nonreentrant per-attempt launch fences."""
import contextvars
import fcntl
import json
import os
import stat
from contextlib import contextmanager
from pathlib import Path
from uuid import UUID, uuid4

import psutil

from core.database import DatabaseClient
from core.signals import SignalPulse
from core.vault import Vault


CURRENT_EXECUTION = contextvars.ContextVar("smelt_execution", default=None)


def require_execution_scope(vault, session_id):
    """Managed attempts cannot be resumed by a caller outside their owner scope."""
    with vault.database.connect() as connection:
        row = connection.execute("SELECT owner_id FROM execution_owners WHERE session_id = ?", (session_id,)).fetchone()
    handle = CURRENT_EXECUTION.get()
    if row and (handle is None or handle.owner_id != row[0] or handle.session_id != session_id):
        raise RuntimeError("Managed execution requires its active owner scope")
    return handle


class ExecutionConfig:
    def __init__(self, database_path, *, host_id=None, fence_directory=None):
        self.host_id = os.getenv("SMELT_HOST_ID") if host_id is None else host_id
        if not isinstance(self.host_id, str) or not self.host_id.strip():
            raise ValueError("A stable SMELT_HOST_ID is required for execution ownership")
        self.fence_directory = Path(fence_directory or
                                    Path(database_path).parent / "execution-fences")


class HostProcessClient:
    def identity(self):
        return {"boot": psutil.boot_time(), "pid": os.getpid(),
                "birth": psutil.Process().create_time()}

    def stopped(self, identity):
        # A changed boot or reused PID is ambiguity, never a positive stop proof.
        if identity["boot"] != psutil.boot_time():
            return False
        try:
            process = psutil.Process(identity["pid"])
            if process.create_time() != identity["birth"]:
                return False
            return False
        except psutil.NoSuchProcess:
            return True
        except (psutil.AccessDenied, OSError):
            return False

    def valid(self, identity):
        if identity["boot"] != psutil.boot_time():
            return False
        try:
            return psutil.Process(identity["pid"]).create_time() == identity["birth"]
        except psutil.NoSuchProcess:
            return True
        except (psutil.AccessDenied, OSError):
            return False


class ExecutionFenceClient:
    def __init__(self, config):
        self.config = config

    @contextmanager
    def hold(self, session_id):
        if str(UUID(session_id)) != session_id:
            raise ValueError("Canonical session UUID required")
        directory = self.config.fence_directory
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        if directory.is_symlink() or not directory.is_dir():
            raise RuntimeError("Execution fence directory is unsafe")
        descriptor = os.open(directory / (session_id + ".lock"),
                             os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        try:
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                raise RuntimeError("Execution fence must be a regular file")
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise RuntimeError("Execution is still owned by a worker") from error
            yield
        finally:
            os.close(descriptor)


class ExecutionHandle:
    def __init__(self, supervisor, session_id, owner_id):
        self.supervisor, self.session_id, self.owner_id = supervisor, session_id, owner_id

    def prepare(self, kind, identity=None):
        child_id = str(uuid4())
        with self.supervisor.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT * FROM execution_owners WHERE session_id = ?",
                                     (self.session_id,)).fetchone()
            if row is None or row["owner_id"] != self.owner_id or row["fenced"] or row["state"] != "ACTIVE":
                raise RuntimeError("Execution ownership is no longer active")
            if connection.execute("SELECT 1 FROM execution_children WHERE owner_id = ? AND state != 'STOPPED'",
                                  (self.owner_id,)).fetchone():
                raise RuntimeError("A previous child has not been proven stopped")
            connection.execute("INSERT INTO execution_children VALUES (?, ?, ?, ?, ?, ?)",
                               (child_id, self.owner_id, self.session_id, kind, "PREPARED",
                                json.dumps(identity or {}, allow_nan=False)))
        return child_id

    def update(self, child_id, identity=None, *, stopped=False):
        with self.supervisor.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            owner = connection.execute("SELECT state, fenced FROM execution_owners WHERE owner_id = ?",
                                       (self.owner_id,)).fetchone()
            if owner is None or owner["state"] != "ACTIVE" or owner["fenced"]:
                raise RuntimeError("Execution ownership is no longer active")
            row = connection.execute("SELECT identity, state FROM execution_children WHERE child_id = ? AND owner_id = ?",
                                     (child_id, self.owner_id)).fetchone()
            if row is None or row["state"] == "STOPPED":
                raise RuntimeError("Child ownership is missing or already settled")
            values = json.loads(row["identity"])
            values.update(identity or {})
            connection.execute("UPDATE execution_children SET identity = ?, state = ? WHERE child_id = ?",
                               (json.dumps(values, allow_nan=False), "STOPPED" if stopped else "BOUND", child_id))


class ExecutionSupervisor:
    def __init__(self, database_path, *, config=None, processes=None):
        self.database = DatabaseClient(database_path)
        self.config = config or ExecutionConfig(database_path)
        self.processes = processes or HostProcessClient()
        self.fences = ExecutionFenceClient(self.config)

    @contextmanager
    def execution(self, session_id):
        with self.fences.hold(session_id):
            owner_id = str(uuid4())
            identity = self.processes.identity()
            with self.database.connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                row = connection.execute("SELECT status FROM agent_sessions WHERE session_id = ?",
                                         (session_id,)).fetchone()
                if row is None or row[0] != "RUNNING":
                    raise RuntimeError("Execution requires a running session")
                # Never overwrite an interrupted identity, even if its fence is free.
                connection.execute("INSERT INTO execution_owners VALUES (?, ?, ?, ?, 'ACTIVE', 0, 1)",
                                   (session_id, owner_id, self.config.host_id, json.dumps(identity)))
                Vault._record(connection, SignalPulse(source_agent="execution-owner", action_type="ACTION_START",
                    payload={"session_id": session_id, "owner_id": owner_id,
                             "host_id": self.config.host_id, "parent_identity": identity, "version": 1}))
            handle = ExecutionHandle(self, session_id, owner_id)
            token = CURRENT_EXECUTION.set(handle)
            try:
                yield handle
            finally:
                CURRENT_EXECUTION.reset(token)
                with self.database.connect() as connection:
                    pending = connection.execute("SELECT 1 FROM execution_children WHERE owner_id = ? AND state != 'STOPPED'",
                                                 (owner_id,)).fetchone()
                    connection.execute("UPDATE execution_owners SET state = ? WHERE owner_id = ?",
                                       ("QUIESCENT" if pending else "STOPPED", owner_id))
                    Vault._record(connection, SignalPulse(source_agent="execution-owner", action_type="OBSERVATION",
                        payload={"session_id": session_id, "owner_id": owner_id,
                                 "state": "QUIESCENT" if pending else "STOPPED"}))
