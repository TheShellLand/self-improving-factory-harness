"""Conservative read-only stop assessment while holding a durable launch fence."""
import json
import re
import subprocess
import threading
import time
from contextlib import contextmanager

from core.config import DockerConfig
from core.execution_ownership import ExecutionSupervisor
from core.signals import SignalPulse
from core.vault import Vault


class DockerStopConfig:
    def __init__(self, timeout=5):
        if type(timeout) not in (int, float) or not 0 < timeout <= 60:
            raise ValueError("Stop inspection timeout must be between zero and 60 seconds")
        self.timeout = timeout


class DockerStopClient:
    def __init__(self, config=None):
        self.config = config or DockerStopConfig()
        self.docker = DockerConfig()

    def _read(self, *argv):
        result = subprocess.run(["docker", *argv], env=self.docker.environment(),
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                timeout=self.config.timeout, check=False)
        if result.returncode or len(result.stdout) > 65536:
            raise RuntimeError("Docker stop inspection unavailable")
        return result.stdout.decode().strip()

    def absent(self, identity, owner_id):
        if not identity.get("daemon") or self._read("info", "--format", "{{.ID}}") != identity["daemon"]:
            return False
        container_id = identity.get("container_id")
        if not isinstance(container_id, str) or not re.fullmatch("[0-9a-f]{64}", container_id):
            return False
        # Require deletion, not merely exited state: no restart policy can revive
        # an absent ID, and a delayed start cannot recreate it.
        return (not self._read("ps", "-aq", "--no-trunc", "--filter", "id=" + container_id)
                and not self._read("ps", "-aq", "--no-trunc", "--filter", "name=^/" + identity["name"] + "$")
                and not self._read("ps", "-aq", "--no-trunc", "--filter", "label=sifh.owner=" + owner_id))


class ExecutionStopClient:
    def __init__(self, supervisor: ExecutionSupervisor, *, docker=None):
        self.supervisor = supervisor
        self.database = supervisor.database
        self.docker = docker or DockerStopClient()
        self._local = threading.local()

    @contextmanager
    def inspection_guard(self, session_id):
        """Read-only backup assessment; caller must exclude all DB writers.

        Hold this session's real launch lock for the entire capture. This is
        not a recovery grant: it never fences durable state or permits finalize.
        """
        if not self.database.fence.exclusive_held:
            raise RuntimeError("Read-only stop inspection requires database capture exclusion")
        with self.supervisor.fences.hold(session_id):
            with self.database.connect() as connection:
                row = connection.execute("SELECT * FROM execution_owners WHERE session_id = ?", (session_id,)).fetchone()
            if row is None or row["host_id"] != self.supervisor.config.host_id:
                raise RuntimeError("Execution owner is missing or belongs to another host")
            active = getattr(self._local, "active", {})
            evidence = {"session_id": session_id, "inspected_at": time.time(),
                        "owner_id": row["owner_id"], "version": row["version"],
                        "readonly_capture": True, "decision": False, "reason": "Not inspected"}
            active[session_id] = evidence
            self._local.active = active
            try:
                if self(session_id) is not True:
                    raise RuntimeError("Execution termination is uncertain during capture")
                yield evidence
            finally:
                active.pop(session_id, None)

    @contextmanager
    def guard(self, session_id, actor, reason):
        if not isinstance(actor, str) or not actor.strip() or not isinstance(reason, str) or not reason.strip():
            raise ValueError("Stop fencing requires an operator and reason")
        with self.supervisor.fences.hold(session_id):
            with self.database.connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                row = connection.execute("SELECT * FROM execution_owners WHERE session_id = ?", (session_id,)).fetchone()
                if row is None or row["host_id"] != self.supervisor.config.host_id:
                    raise RuntimeError("Execution owner is missing or belongs to another host")
                connection.execute("UPDATE execution_owners SET fenced = 1 WHERE session_id = ?", (session_id,))
            active = getattr(self._local, "active", {})
            active[session_id] = {"owner_id": row["owner_id"], "version": row["version"],
                                  "decision": False, "reason": "Not inspected"}
            self._local.active = active
            try:
                yield
            finally:
                evidence = active.pop(session_id)
                with self.database.connect() as connection:
                    Vault._record(connection, SignalPulse(source_agent="execution-stop", action_type="OBSERVATION",
                        payload={"session_id": session_id, "actor": actor, "operator_reason": reason,
                                 "inspected_at": time.time(), **evidence}))

    def __call__(self, session_id):
        evidence = getattr(self._local, "active", {}).get(session_id)
        if evidence is None:
            return False
        try:
            with self.database.connect() as connection:
                row = connection.execute("SELECT * FROM execution_owners WHERE session_id = ?", (session_id,)).fetchone()
                children = connection.execute("SELECT * FROM execution_children WHERE session_id = ? ORDER BY child_id",
                                              (session_id,)).fetchall()
                if (row is None or not (row["fenced"] or evidence.get("readonly_capture")) or row["host_id"] != self.supervisor.config.host_id
                        or row["owner_id"] != evidence["owner_id"] or row["version"] != evidence["version"]):
                    raise RuntimeError("Execution ownership changed")
                identity = json.loads(row["identity"])
                evidence["parent_identity"] = identity
                current = self.supervisor.processes.identity()
                if identity["boot"] != current["boot"]:
                    raise RuntimeError("Host boot identity changed")
                if not self.supervisor.processes.valid(identity):
                    raise RuntimeError("Parent process identity is ambiguous")
                if row["state"] not in ("STOPPED", "QUIESCENT") and not self.supervisor.processes.stopped(identity):
                    raise RuntimeError("Parent execution may still resume")
                evidence["children"] = []
                registered = {json.loads(child["identity"]).get("name") for child in children if child["kind"] == "docker"}
                expected = {item[0] for item in connection.execute(
                    "SELECT container_name FROM docker_rpc_runs WHERE session_id = ? UNION "
                    "SELECT container_name FROM check_runs WHERE session_id = ? UNION "
                    "SELECT container_name FROM docker_rpc_attempts WHERE session_id = ?", (session_id, session_id, session_id))}
                if not expected <= registered:
                    raise RuntimeError("Child inventory is incomplete")
                for child in children:
                    identity = json.loads(child["identity"])
                    result = False
                    if child["owner_id"] != row["owner_id"]:
                        raise RuntimeError("Child belongs to another owner")
                    if identity.get("no_launch") is True and child["state"] == "STOPPED":
                        result = True
                    elif child["kind"] == "docker":
                        result = self.docker.absent(identity, row["owner_id"])
                    elif child["kind"] == "process" and {"pid", "birth", "boot"} <= identity.keys():
                        result = self.supervisor.processes.stopped(identity)
                    evidence["children"].append({"child_id": child["child_id"], "kind": child["kind"],
                                                 "identity": identity, "stopped": result})
                    if result is not True:
                        raise RuntimeError("Child termination is uncertain")
            evidence.update(decision=True, reason="Parent fenced and all registered children proven stopped")
            return True
        except Exception as error:
            evidence.update(decision=False, reason=str(error) if isinstance(error, RuntimeError) else type(error).__name__)
            return False

    def finalize(self, connection, session_id):
        evidence = getattr(self._local, "active", {}).get(session_id)
        if evidence is None or evidence["decision"] is not True or evidence.get("readonly_capture"):
            raise RuntimeError("No current fenced stop proof")
        connection.execute("UPDATE execution_owners SET state = 'STOPPED' WHERE session_id = ? AND fenced = 1",
                           (session_id,))
        connection.execute("UPDATE execution_children SET state = 'STOPPED' WHERE session_id = ?", (session_id,))
        connection.execute("UPDATE docker_rpc_runs SET phase = 'STOPPED' WHERE session_id = ?", (session_id,))
        connection.execute("UPDATE docker_rpc_attempts SET phase = 'STOPPED' WHERE session_id = ?", (session_id,))
        connection.execute("UPDATE check_runs SET phase = 'STOPPED' WHERE session_id = ?", (session_id,))
        Vault._record(connection, SignalPulse(source_agent="execution-stop", action_type="RESULT",
            payload={"session_id": session_id, "inspected_at": time.time(), **evidence}))
