"""Session-bound Docker RPC transport with conservative cleanup."""
import asyncio
import json
import os
import re
import io
import tarfile
import time
from pathlib import Path
from uuid import uuid4

from automon.helpers.osWrapper import environ

from core.config import PiAgentConfig, DockerConfig
from core.pi_client import PiClient, PiAgentError
from core.signals import SignalPulse
from core.pi_runner import PiRunner
from core.execution_ownership import require_execution_scope


class ExecutionUncertain(BaseException):
    """Do not release the coordinator's RUNNING claim without recovery."""


class DockerRpcRunner:
    """Create a session-bound child for each coordinator claim."""

    def __init__(self, vault, config=None):
        self.vault = vault
        self.config = config if config is not None else DockerRpcConfig()

    async def __call__(self, issue, session_id, config):
        client = DockerRpcClient(self.vault, session_id, self.config)
        runner = PiRunner(client, vault=self.vault, allow_shell=self.config.allow_shell,
                          allow_apt=self.config.allow_apt)
        return await runner(issue, session_id, config)


class DockerRpcConfig(PiAgentConfig):
    def __init__(self, *, image=None, network=None, credential_names=None, allow_shell=None,
                 allow_apt=None,
                 max_output_bytes=16777216, provider_config=None, models_path=None,
                 measure_latency=False, **kwargs):
        super().__init__(**kwargs)
        self.image = image if image is not None else os.getenv("SMELT_AGENT_IMAGE", "smelt_agent")
        if not isinstance(self.image, str) or not self.image.strip() or self.image.startswith("-") or "\0" in self.image:
            raise ValueError("A Docker image is required")
        network = network if network is not None else os.getenv("SMELT_AGENT_NETWORK", "none")
        if not isinstance(network, str) or not network.strip() or network.startswith("-") or "\0" in network:
            raise ValueError("A Docker network is required")
        self.allow_shell = allow_shell if allow_shell is not None else environ("SMELT_AGENT_ALLOW_SHELL", False)
        if type(self.allow_shell) is not bool:
            raise ValueError("SMELT_AGENT_ALLOW_SHELL must be true or false")
        self.allow_apt = allow_apt if allow_apt is not None else environ("SMELT_AGENT_ALLOW_APT", False)
        if type(self.allow_apt) is not bool:
            raise ValueError("SMELT_AGENT_ALLOW_APT must be true or false")
        self.allow_shell = self.allow_shell or self.allow_apt
        if type(max_output_bytes) is not int or max_output_bytes < 1:
            raise ValueError("max_output_bytes must be positive")
        if credential_names is None:
            names = os.getenv("SMELT_AGENT_CREDENTIAL_NAMES", "")
            credential_names = tuple(name.strip() for name in names.split(",")) if names else ()
        if not isinstance(credential_names, (list, tuple)) or any(
            not isinstance(name, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name)
            for name in credential_names):
            raise ValueError("Credential names must be environment variable names")
        self.network = network
        self.credential_names = tuple(credential_names)
        self.max_output_bytes = max_output_bytes
        self.provider_config = provider_config
        models_path = models_path if models_path is not None else self._text(
            None, "SMELT_PI_MODELS_PATH")
        self.models_json = None
        if models_path is not None:
            if provider_config is not None:
                raise ValueError("Choose a models.json file or generated provider settings")
            limit = 1024 * 1024
            try:
                with Path(models_path).open("rb") as source:
                    data = source.read(limit + 1)
                if len(data) > limit:
                    raise ValueError
                models = json.loads(data)
                if not isinstance(models, dict) or not isinstance(models.get("providers"), dict):
                    raise ValueError
            except (OSError, TypeError, ValueError):
                raise ValueError("Expected a readable pi models.json with a providers object, up to 1 MiB") from None
            self.models_json = data
        if type(measure_latency) is not bool:
            raise ValueError("Latency measurement must be explicitly enabled or disabled")
        self.measure_latency = measure_latency
        if provider_config is not None:
            from core.docker_provider import DockerProviderConfig
            if (not isinstance(provider_config, DockerProviderConfig) or provider_config.provider != self.provider
                    or provider_config.model != self.model):
                raise ValueError("Container provider settings must match the selected model")
            self.credential_names = tuple(dict.fromkeys((*self.credential_names, provider_config.credential_name)))

    def credentials(self):
        values = {name: os.getenv(name) for name in self.credential_names}
        if any(value is None for value in values.values()):
            raise ValueError("A required provider credential is missing")
        return values

    def argv(self):
        args = super().argv()
        if self.allow_shell:
            tool_index = args.index("--no-tools")
            args[tool_index:tool_index + 1] = ["--tools", "bash"]
        return args + ["--thinking", "off"] if self.provider_config is not None else args

    def create_argv(self, name, session_id):
        args = ["docker", "create", "--name", name, "--label", f"smelt.session={session_id}",
                "--network", self.network, "--workdir", "/workspace",
                "--security-opt", "no-new-privileges", "-i"]
        if self.allow_apt:
            # The provider model file lives under this home in both worker modes.
            args.extend(["--user", "root", "--env", "HOME=/home/node",
                         "--env", "DEBIAN_FRONTEND=noninteractive"])
        else:
            args.extend(["--user", "node", "--cap-drop", "ALL"])
        for key in self.credential_names:
            args.extend(["--env", key])
        if self.measure_latency:
            args.extend(["--env", "NODE_OPTIONS=--import=/opt/smelt/pi_source_timing.mjs"])
        return args + [self.image] + self.argv()[1:]


class DockerRpcClient(PiClient):
    def __init__(self, vault, session_id, config=None):
        super().__init__(config or DockerRpcConfig())
        self.vault = vault
        self.session_id = session_id
        self.docker_config = DockerConfig(cleanup_timeout=self.config.cleanup_timeout)
        self._used = False
        self._output_bytes = 0
        self._source_sequence = 0
        self._source_run_id = None
        self._first_event_received_ns = None

    async def _reap(self, process):
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
        await asyncio.wait_for(process.wait(), self.config.cleanup_timeout)

    def _record(self, **payload):
        self.vault.record(SignalPulse(source_agent="docker-rpc", action_type="OBSERVATION",
            payload={**payload, "session_id": self.session_id}))

    async def _command(self, *args, env=None, input_bytes=None):
        process = await asyncio.create_subprocess_exec("docker", *args,
            env=env or self.docker_config.environment(),
            stdin=asyncio.subprocess.PIPE if input_bytes is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL)
        try:
            if input_bytes is not None:
                process.stdin.write(input_bytes)
                await process.stdin.drain()
                process.stdin.close()
            output = bytearray()
            while chunk := await process.stdout.read(8192):
                output.extend(chunk)
                if len(output) > self.config.max_record_bytes:
                    raise PiAgentError("Docker control output limit exceeded")
            await process.wait()
            return process.returncode, bytes(output)
        finally:
            await self._reap(process)

    async def _install_provider(self, name):
        provider = self.config.provider_config
        data = self.config.models_json
        if provider is not None:
            data = provider.encoded()
            if len(data) > 8192:
                raise ValueError("Provider definition exceeds the host budget")
        if data is None:
            return
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w") as archive:
            entry = tarfile.TarInfo("models.json")
            entry.size, entry.uid, entry.gid, entry.mode = len(data), 1000, 1000, 0o600
            archive.addfile(entry, io.BytesIO(data))
        code, _ = await self._command("cp", "-a", "-", name + ":/home/node/.pi/agent/", input_bytes=buffer.getvalue())
        if code:
            raise PiAgentError("Could not install bounded custom provider settings")

    async def _read(self, process):
        # Count wire bytes, including responses, before JSON decoding.
        try:
            line = await process.stdout.readline()
            received_ns = time.monotonic_ns()
            self._output_bytes += len(line)
            if not line or len(line) > self.config.max_record_bytes:
                raise ValueError("Missing or oversized record")
            if self._output_bytes > self.config.max_output_bytes:
                raise ValueError("Output budget exceeded")
            record = json.loads(line)
            if not isinstance(record, dict) or not isinstance(record.get("type"), str):
                raise ValueError("Expected typed record")
            if self.config.measure_latency:
                source = record.pop("_smelt_source", None)
                if (not isinstance(source, dict) or type(source.get("version")) is not int or source["version"] != 1
                        or type(source.get("sequence")) is not int or source["sequence"] != self._source_sequence + 1
                        or not isinstance(source.get("run_id"), str) or not source["run_id"]
                        or not isinstance(source.get("source_ns"), str) or not source["source_ns"].isdigit()
                        or "_smelt_transport" in record):
                    raise ValueError("Missing or invalid source timing")
                if self._source_run_id not in (None, source["run_id"]):
                    raise ValueError("Source timing process identity changed")
                self._source_sequence, self._source_run_id = source["sequence"], source["run_id"]
                record["_smelt_transport"] = {**source, "received_ns": received_ns}
                if record["type"] != "response" and self._first_event_received_ns is None:
                    self._first_event_received_ns = received_ns
            return record
        except (ValueError, UnicodeError) as error:
            raise PiAgentError("Invalid or excessive Docker RPC output") from error

    async def _calibrate(self, stage):
        async with asyncio.timeout(self.config.cleanup_timeout * 2):
            return await self._calibration_samples(stage)

    async def _calibration_samples(self, stage):
        samples = []
        while len(samples) < 5:
            before = time.monotonic_ns()
            code, output = await self._command("exec", self.container_name, "node", "-p",
                                                "process.hrtime.bigint().toString()")
            after = time.monotonic_ns()
            if code:
                await asyncio.sleep(0.05)
                continue
            source = int(output.strip())
            samples.append({"before_ns": before, "source_ns": source, "after_ns": after})
        self._record(phase="CLOCK_CALIBRATION", stage=stage, samples=samples,
                     source_clock="Linux VM CLOCK_MONOTONIC via node hrtime", host_clock="time.monotonic_ns")

    async def _exchange(self, process, command, params, on_event):
        if not self.config.measure_latency:
            return await super()._exchange(process, command, params, on_event)
        await self._calibrate("before")
        try:
            return await super()._exchange(process, command, params, on_event)
        finally:
            finished_ns = time.monotonic_ns()
            self._record(phase="OPERATION_TIMING", dispatch_ns=getattr(self, "_request_dispatch_ns", None),
                         first_event_received_ns=self._first_event_received_ns, finished_ns=finished_ns)
            await self._calibrate("after")

    async def _cleanup(self, name):
        async with asyncio.timeout(self.config.cleanup_timeout):
            code, output = await self._command("inspect", "--format", "{{json .State}}", name)
            if code == 0:
                state = json.loads(output)
                self._record(container_name=name, phase="CLEANUP", running=state["Running"],
                             exit_code=state["ExitCode"])
            await self._command("rm", "-f", name)
            code, output = await self._command("ps", "-aq", "--filter", f"name=^/{name}$")
            return code == 0 and not output.strip()

    async def perform_action(self, action, params=None, *, on_event=None):
        if action not in {"get_state", "get_available_models", "prompt"}:
            raise ValueError("Unsupported RPC action")
        params = dict(params or {})
        if action == "prompt":
            if set(params) != {"message"} or not isinstance(params["message"], str) or not params["message"].strip():
                raise ValueError("A nonempty prompt is required")
        elif params:
            raise ValueError("This operation accepts no parameters")
        credentials = self.config.credentials()
        handle = require_execution_scope(self.vault, self.session_id)
        async with self._lock:
            if self._used:
                raise ValueError("A Docker RPC client is single-use")
            name = "smelt-rpc-" + uuid4().hex
            operation_id = str(uuid4())
            self.container_name = name
            with self.vault.database.connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                if not connection.execute("SELECT 1 FROM agent_sessions WHERE session_id = ? "
                                          "AND status = 'RUNNING'", (self.session_id,)).fetchone():
                    raise ValueError("Docker execution requires an active session")
                if (connection.execute("SELECT 1 FROM docker_rpc_runs WHERE session_id = ? AND phase != 'STOPPED'",
                                       (self.session_id,)).fetchone() or connection.execute(
                        "SELECT 1 FROM docker_rpc_attempts WHERE session_id = ? AND phase != 'STOPPED'",
                        (self.session_id,)).fetchone()):
                    raise ValueError("Docker execution already registered for this session")
                connection.execute("INSERT INTO docker_rpc_runs VALUES (?, ?, 'PREPARED') "
                                   "ON CONFLICT(session_id) DO UPDATE SET container_name = excluded.container_name, phase = 'PREPARED'",
                                   (self.session_id, name))
                connection.execute("INSERT INTO docker_rpc_attempts VALUES (?, ?, ?, 'PREPARED')",
                                   (operation_id, self.session_id, name))
                self.vault._record(connection, SignalPulse(source_agent="docker-rpc", action_type="OBSERVATION",
                    payload={"session_id": self.session_id, "container_name": name, "phase": "PREPARED"}))
            self._used = True
            process = None
            stderr_task = None
            creation_confirmed = False
            daemon_id = None
            child_id = handle.prepare("docker", {"name": name}) if handle else None
            try:
                async with asyncio.timeout(self.config.timeout):
                    if handle:
                        code, daemon = await self._command("info", "--format", "{{.ID}}")
                        if code or not daemon.strip():
                            raise PiAgentError("Docker daemon identity unavailable")
                        daemon_id = daemon.decode().strip()
                        handle.update(child_id, {"daemon": daemon_id})
                    env = self.docker_config.environment()
                    env.update(credentials)
                    argv = self.config.create_argv(name, self.session_id)[1:]
                    if handle:
                        argv[1:1] = ["--label", f"smelt.owner={handle.owner_id}"]
                    code, output = await self._command(*argv, env=env)
                    if code:
                        raise PiAgentError("Docker container creation failed")
                    creation_confirmed = True
                    if handle:
                        handle.update(child_id, {"container_id": output.decode().strip()})
                    code, image = await self._command("inspect", "--format", "{{.Image}}", name)
                    if code:
                        raise PiAgentError("Could not inspect created container")
                    self._record(container_name=name, container_id=output.decode().strip(),
                                 image_id=image.decode().strip(), phase="CREATED")
                    await self._install_provider(name)
                    process = await asyncio.create_subprocess_exec("docker", "start", "-ai", name,
                        env=self.docker_config.environment(), stdin=asyncio.subprocess.PIPE,
                        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                        limit=self.config.max_record_bytes)
                    stderr_task = asyncio.create_task(self._drain_stderr(process.stderr))
                    return await self._exchange(process, action, params, on_event)
            except TimeoutError as error:
                raise PiAgentError("Docker RPC deadline exceeded") from error
            except OSError as error:
                raise PiAgentError("Could not communicate with Docker") from error
            finally:
                async def cleanup():
                    try:
                        stopped = await self._cleanup(name)
                    except Exception:
                        stopped = False
                    finally:
                        if process is not None:
                            try:
                                await self._reap(process)
                            except Exception:
                                stopped = False
                        if stderr_task is not None:
                            stderr_task.cancel()
                            await asyncio.gather(stderr_task, return_exceptions=True)
                    # Interrupted create may still be accepted by the daemon later.
                    certain = stopped and creation_confirmed
                    if handle and certain:
                        try:
                            async with asyncio.timeout(self.config.cleanup_timeout):
                                code, current_daemon = await self._command("info", "--format", "{{.ID}}")
                            certain = code == 0 and current_daemon.decode().strip() == daemon_id
                        except Exception:
                            certain = False
                    if handle and certain:
                        handle.update(child_id, stopped=True)
                    try:
                        with self.vault.database.connect() as connection:
                            phase = "STOPPED" if certain else "UNCERTAIN"
                            connection.execute("UPDATE docker_rpc_runs SET phase = ? WHERE session_id = ?",
                                               (phase, self.session_id))
                            connection.execute("UPDATE docker_rpc_attempts SET phase = ? WHERE operation_id = ?",
                                               (phase, operation_id))
                            self.vault._record(connection, SignalPulse(source_agent="docker-rpc", action_type="OBSERVATION",
                                payload={"session_id": self.session_id, "container_name": name, "phase": phase}))
                    except Exception as error:
                        if not certain:
                            raise ExecutionUncertain("Could not persist uncertain termination") from error
                        raise
                    if not certain:
                        raise ExecutionUncertain("Container termination requires operator recovery")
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
