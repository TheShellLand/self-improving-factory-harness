"""Bounded host-selected checks in credential-free disposable Docker containers."""
import asyncio
import json
import os
from pathlib import Path
import stat
import subprocess
import tarfile
import tempfile
import time
from uuid import uuid4

from core.config import DockerConfig
from core.docker_rpc import ExecutionUncertain
from core.signals import SignalPulse
from core.execution_ownership import require_execution_scope


class CheckOutputOverflow(RuntimeError):
    pass


class SandboxCheckClient:
    def __init__(self, vault, config):
        self.vault, self.config = vault, config
        self.docker = DockerConfig(cleanup_timeout=config.cleanup_timeout)

    def image_identity(self):
        """Recheck the host's image selection immediately before promotion."""
        result = subprocess.run(["docker", "image", "inspect", "--format", "{{.Id}}", self.config.image],
            env=self.docker.environment(), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=self.config.cleanup_timeout, check=False)
        if result.returncode or len(result.stdout) > 256:
            raise ValueError("The current check image cannot be verified")
        return result.stdout.decode().strip()

    @staticmethod
    def isolation_is_valid(value):
        return (isinstance(value, dict) and value.get("mounts") == []
                and value.get("user") == "65534:65534" and value.get("network") == "none"
                and value.get("privileged") is False and isinstance(value.get("cap_drop"), list)
                and "ALL" in value["cap_drop"] and isinstance(value.get("security_opt"), list)
                and any(isinstance(option, str) and option.split(":")[0] == "no-new-privileges"
                        for option in value["security_opt"]))

    def archive(self, root, destination):
        """Copy regular files only; exclude all Git metadata and linked paths."""
        total = count = 0
        with tarfile.open(destination, "w") as archive:
            workspace = tarfile.TarInfo("workspace")
            workspace.type, workspace.uid, workspace.gid, workspace.mode = tarfile.DIRTYPE, 65534, 65534, 0o755
            archive.addfile(workspace)
            for directory, directories, filenames in os.walk(root, followlinks=False):
                directories[:] = sorted(name for name in directories if name != ".git")
                for name in directories + sorted(filenames):
                    path = Path(directory) / name
                    if name == ".git":
                        continue
                    mode = path.lstat().st_mode
                    if not stat.S_ISDIR(mode) and not stat.S_ISREG(mode):
                        raise ValueError("Sandbox input cannot contain links or special files")
                    count += 1
                    if count > self.config.max_source_files:
                        raise ValueError("Sandbox source file budget exceeded")
                    relative = path.relative_to(root).as_posix()
                    info = tarfile.TarInfo("workspace/" + relative)
                    info.uid, info.gid = 65534, 65534
                    info.mode = 0o755 if stat.S_ISDIR(mode) or mode & 0o111 else 0o644
                    if stat.S_ISDIR(mode):
                        info.type = tarfile.DIRTYPE
                        archive.addfile(info)
                    else:
                        total += path.stat().st_size
                        if total > self.config.max_source_bytes:
                            raise ValueError("Sandbox source byte budget exceeded")
                        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
                        with os.fdopen(descriptor, "rb") as source:
                            info.size = os.fstat(source.fileno()).st_size
                            archive.addfile(info, source)

    async def _command(self, *args, input_path=None):
        process = await asyncio.create_subprocess_exec("docker", *args,
            env=self.docker.environment(), stdin=asyncio.subprocess.PIPE if input_path else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        async def send():
            with open(input_path, "rb") as source:
                while chunk := source.read(65536):
                    process.stdin.write(chunk)
                    await process.stdin.drain()
            process.stdin.close()
        sender = asyncio.create_task(send()) if input_path else None
        try:
            output = bytearray()
            while chunk := await process.stdout.read(8192):
                output.extend(chunk)
                if len(output) > self.config.max_output_bytes:
                    raise CheckOutputOverflow("Check output exceeded the host budget")
            if sender is not None:
                await sender
            await process.wait()
            return process.returncode, bytes(output)
        finally:
            if sender is not None:
                sender.cancel()
                await asyncio.gather(sender, return_exceptions=True)
            if process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
            await asyncio.wait_for(process.wait(), self.config.cleanup_timeout)

    def _phase(self, run_id, phase, **details):
        with self.vault.database.connect() as connection:
            connection.execute("UPDATE check_runs SET phase = ? WHERE run_id = ?", (phase, run_id))
            self.vault._record(connection, SignalPulse(source_agent="check-sandbox", action_type="OBSERVATION",
                payload={"run_id": run_id, "phase": phase, **details}))

    async def _cleanup(self, name):
        async with asyncio.timeout(self.config.cleanup_timeout):
            for _ in range(2):
                await self._command("rm", "-f", name)
                code, remaining = await self._command("ps", "-aq", "--filter", f"name=^/{name}$")
                if code == 0 and not remaining.strip():
                    return True
        return False

    async def run(self, session_id, root, command):
        handle = require_execution_scope(self.vault, session_id)
        if tuple(command) not in self.config.checks:
            raise ValueError("A host-selected check is required")
        run_id, name = str(uuid4()), "smelt-check-" + uuid4().hex
        result = {"run_id": run_id, "container_name": name, "argv": list(command), "started_at": time.time(),
                  "decision": "REJECTED", "exit_code": None, "output": "", "cleanup": False}
        # Record intent before any Docker operation. Admission also checks this table.
        with self.vault.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if not connection.execute("SELECT 1 FROM agent_sessions WHERE session_id = ? AND status = 'RUNNING'",
                                      (session_id,)).fetchone():
                raise ValueError("Checks require an active session")
            if connection.execute("SELECT 1 FROM check_runs WHERE phase != 'STOPPED'").fetchone():
                raise ValueError("An unresolved sandbox prevents another launch")
            connection.execute("INSERT INTO check_runs VALUES (?, ?, ?, 'PREPARED')", (run_id, session_id, name))
            self.vault._record(connection, SignalPulse(source_agent="check-sandbox", action_type="ACTION_START",
                payload={"session_id": session_id, "run_id": run_id, "container_name": name, "argv": list(command)}))
        created = attempted = False
        daemon_id = None
        child_id = handle.prepare("docker", {"name": name}) if handle else None
        try:
            async with asyncio.timeout(self.config.timeout):
                if handle:
                    code, daemon = await self._command("info", "--format", "{{.ID}}")
                    if code or not daemon.strip():
                        raise RuntimeError("Docker daemon identity unavailable")
                    daemon_id = daemon.decode().strip()
                    handle.update(child_id, {"daemon": daemon_id})
                with tempfile.TemporaryDirectory(prefix="smelt-check-input-") as directory:
                    archive = Path(directory) / "source.tar"
                    self.archive(Path(root), archive)
                    code, image = await self._command("image", "inspect", "--format", "{{.Id}}", self.config.image)
                    if code or not image.decode().strip().startswith("sha256:"):
                        raise RuntimeError("Check image must already be available")
                    result["image_id"] = image.decode().strip()
                    attempted = True
                    owner_labels = ["--label", f"smelt.owner={handle.owner_id}"] if handle else []
                    code, identity = await self._command("create", *owner_labels, "--name", name,
                        "--label", f"smelt.session={session_id}", "--label", f"smelt.check={run_id}",
                        "--network", "none", "--user", "65534:65534", "--workdir", "/workspace",
                        "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--pids-limit", str(self.config.pids_limit),
                        "--memory", self.config.memory, "--cpus", self.config.cpus,
                        "--env", "PYTHONPATH=/workspace", "--env", "HOME=/tmp", "--env", "PYTHONDONTWRITEBYTECODE=1",
                        "--entrypoint", command[0], result["image_id"], *command[1:])
                    if code:
                        raise RuntimeError("Could not create check container")
                    created = True
                    result["container_id"] = identity.decode().strip()
                    if handle:
                        handle.update(child_id, {"container_id": result["container_id"]})
                    self._phase(run_id, "CREATED", session_id=session_id, container_id=result["container_id"],
                                image_id=result["image_id"])
                    inspection = ('{"mounts":{{json .Mounts}},"user":{{json .Config.User}},'
                        '"network":{{json .HostConfig.NetworkMode}},"privileged":{{json .HostConfig.Privileged}},'
                        '"cap_drop":{{json .HostConfig.CapDrop}},"security_opt":{{json .HostConfig.SecurityOpt}}}')
                    code, isolation = await self._command("inspect", "--format", inspection, name)
                    if code:
                        raise RuntimeError("Could not inspect sandbox isolation")
                    result["isolation"] = json.loads(isolation)
                    if not self.isolation_is_valid(result["isolation"]):
                        raise RuntimeError("Container isolation differs from the host policy")
                    code, _ = await self._command("cp", "-a", "-", name + ":/", input_path=archive)
                    if code:
                        raise RuntimeError("Could not copy isolated source into container")
                    code, output = await self._command("start", "-a", name)
                    result["output"] = output.decode("utf-8", errors="replace")
                    code, state = await self._command("inspect", "--format", "{{json .State}}", name)
                    if code:
                        raise RuntimeError("Could not inspect check exit state")
                    state = json.loads(state)
                    if state["Running"] or state.get("Status") != "exited":
                        raise RuntimeError("Check has not conclusively exited")
                    result["exit_code"] = state["ExitCode"]
                    result["decision"] = "ACCEPTED" if state["ExitCode"] == 0 else "REJECTED"
        except asyncio.CancelledError:
            result["failure"] = "CancelledError"
            raise
        except (TimeoutError, CheckOutputOverflow, OSError, RuntimeError, ValueError) as error:
            result["failure"] = type(error).__name__
            if isinstance(error, CheckOutputOverflow):
                result["output_truncated"] = True
        finally:
            async def cleanup():
                try:
                    stopped = await self._cleanup(name) if attempted else True
                except Exception:
                    stopped = False
                result["cleanup"] = stopped and (created or not attempted)
                if handle and attempted and result["cleanup"]:
                    try:
                        async with asyncio.timeout(self.config.cleanup_timeout):
                            code, current_daemon = await self._command("info", "--format", "{{.ID}}")
                        result["cleanup"] = code == 0 and current_daemon.decode().strip() == daemon_id
                    except Exception:
                        result["cleanup"] = False
                if handle and result["cleanup"]:
                    handle.update(child_id, {"no_launch": not attempted}, stopped=True)
                if not result["cleanup"]:
                    result["decision"] = "REJECTED"
                result["ended_at"] = time.time()
                self._phase(run_id, "STOPPED" if result["cleanup"] else "UNCERTAIN", session_id=session_id,
                            result=result)
                if not result["cleanup"]:
                    raise ExecutionUncertain("Sandbox termination requires operator recovery")
            task = asyncio.create_task(cleanup())
            cancelled = False
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    cancelled = True
            task.result()
            if cancelled:
                raise asyncio.CancelledError
        return result
