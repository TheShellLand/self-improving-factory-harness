"""Demonstrate expiring operator credentials over verified local TLS with isolated state."""
from contextlib import contextmanager
import argparse
import hashlib
import json
import os
from pathlib import Path
import secrets
import socket
import ssl
import subprocess
import sys
import time
from uuid import uuid4
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from core.config import PROJECT_ROOT
from core.database import DatabaseClient
from core.operator_auth import PERMISSIONS


class OperatorApiCheckConfig:
    def __init__(self, directory, *, docker=False):
        self.directory = Path(directory).resolve()
        self.startup_timeout = 20
        self.cleanup_timeout = 5
        self.docker = docker
        self.image = os.getenv("SIFH_IMAGE", "sifh_runtime")


class OperatorApiCheckClient:
    def __init__(self, base_url, certificate):
        self.base_url = base_url
        self.context = ssl.create_default_context(cafile=str(certificate))

    def request(self, method, path, token=None, body=None):
        headers = {"Content-Type": "application/json"}
        if token is not None:
            headers["Authorization"] = "Bearer " + token
        request = Request(self.base_url + path, method=method, headers=headers,
                          data=None if body is None else json.dumps(body).encode())
        try:
            response = urlopen(request, context=self.context, timeout=2)
        except HTTPError as error:
            response = error
        with response:
            raw = response.read(1024 * 1024 + 1)
            if len(raw) > 1024 * 1024:
                raise RuntimeError("Operator API response budget exceeded")
            return response.status, json.loads(raw)


class OperatorApiCheck:
    def __init__(self, config):
        self.config = config
        self.root = config.directory
        self.admin = secrets.token_urlsafe(48)
        self.viewer = secrets.token_urlsafe(48)
        self.observations = []
        self.containers = []
        self.database_path = self.root / "data/vault.db" if config.docker else self.root / "vault.db"
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            self.port = listener.getsockname()[1]

    def environment(self, *, revoked=False, configured=True):
        environment = os.environ.copy()
        environment.update(PYTHONPATH=str(PROJECT_ROOT), SIFH_API_HOST="127.0.0.1", SIFH_API_PORT=str(self.port),
            SIFH_DB_PATH=str(self.root / "vault.db"), SIFH_TLS_CERT_FILE=str(self.root / "certificate.pem"),
            SIFH_TLS_KEY_FILE=str(self.root / "key.pem"), SIFH_OPERATOR_ALLOW_HTTP="false", SIFH_OPERATOR_ORIGINS="[]")
        if configured:
            environment["SIFH_OPERATOR_CREDENTIALS"] = json.dumps([
                {"credential_id": "fixture-admin", "actor": "fixture-admin", "token": self.admin,
                 "permissions": sorted(PERMISSIONS), "expires_at": time.time() + 3600, "revoked": revoked},
                {"credential_id": "fixture-viewer", "actor": "fixture-viewer", "token": self.viewer,
                 "permissions": ["audit.read"], "expires_at": time.time() + 3600}])
        else:
            environment.pop("SIFH_OPERATOR_CREDENTIALS", None)
        return environment

    @contextmanager
    def server(self, phase, **options):
        if self.config.docker:
            with self.docker_server(phase, **options):
                yield
            return
        with (self.root / f"server-{phase}.log").open("w") as output:
            process = subprocess.Popen([sys.executable, "-m", "scripts.main"], cwd=PROJECT_ROOT,
                env=self.environment(**options), stdout=output, stderr=subprocess.STDOUT)
            try:
                deadline = time.monotonic() + self.config.startup_timeout
                while True:
                    if process.poll() is not None:
                        raise RuntimeError("Operator API server exited during startup")
                    try:
                        if self.client.request("GET", "/healthz")[0] == 200:
                            break
                    except (URLError, TimeoutError, ConnectionError):
                        pass
                    if time.monotonic() >= deadline:
                        raise RuntimeError("Operator API startup deadline exceeded")
                    time.sleep(0.1)
                yield
            finally:
                process.terminate()
                try:
                    process.wait(timeout=self.config.cleanup_timeout)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=self.config.cleanup_timeout)

    @contextmanager
    def docker_server(self, phase, **options):
        name = "sifh-operator-check-" + uuid4().hex
        environment = self.environment(**options)
        command = ["docker", "run", "-d", "--name", name, "-p", f"127.0.0.1:{self.port}:8000",
            "--env", "SIFH_OPERATOR_ALLOW_HTTP=false", "--env", "SIFH_API_HOST=0.0.0.0",
            "--env", "SIFH_API_PORT=8000", "--env", "SIFH_DB_PATH=/data/vault.db",
            "--env", "SIFH_TLS_CERT_FILE=/run/tls/certificate.pem", "--env", "SIFH_TLS_KEY_FILE=/run/tls/key.pem",
            "--mount", f"type=bind,source={self.root / 'data'},target=/data",
            "--mount", f"type=bind,source={self.root / 'certificate.pem'},target=/run/tls/certificate.pem,readonly",
            "--mount", f"type=bind,source={self.root / 'key.pem'},target=/run/tls/key.pem,readonly"]
        if options.get("configured", True):
            command.extend(["--env", "SIFH_OPERATOR_CREDENTIALS"])
        command.append(self.config.image)
        with (self.root / f"server-{phase}.log").open("w") as output:
            record = {"phase": phase, "name": name, "cleanup": False}
            self.containers.append(record)
            try:
                result = subprocess.run(command, env=environment, stdout=subprocess.PIPE, stderr=output,
                                        timeout=30, check=True)
                record["container_id"] = result.stdout.decode().strip()
                deadline = time.monotonic() + self.config.startup_timeout
                while True:
                    try:
                        if self.client.request("GET", "/healthz")[0] == 200:
                            break
                    except (URLError, TimeoutError, ConnectionError):
                        pass
                    if time.monotonic() >= deadline:
                        raise RuntimeError("TLS API container startup deadline exceeded")
                    time.sleep(0.1)
                code = "import hashlib,json,pathlib; names=" + repr(list(self.source_hashes)) + \
                       "; print(json.dumps({n:hashlib.sha256(pathlib.Path('/app',n).read_bytes()).hexdigest() for n in names}))"
                source = subprocess.run(["docker", "exec", name, "python", "-c", code],
                    stdout=subprocess.PIPE, stderr=output, timeout=10, check=True)
                if json.loads(source.stdout) != self.source_hashes:
                    raise RuntimeError("Built API image source differs from the checked host source")
                image = subprocess.run(["docker", "inspect", "--format", "{{.Image}}", name],
                    stdout=subprocess.PIPE, stderr=output, timeout=10, check=True)
                record["image_id"] = image.stdout.decode().strip()
                yield
            finally:
                subprocess.run(["docker", "logs", name], stdout=output, stderr=output, timeout=5, check=False)
                subprocess.run(["docker", "rm", "-f", name], stdout=output, stderr=output,
                               timeout=self.config.cleanup_timeout, check=False)
                remaining = subprocess.run(["docker", "ps", "-aq", "--filter", f"name=^/{name}$"],
                    stdout=subprocess.PIPE, stderr=output, timeout=self.config.cleanup_timeout, check=True)
                record["cleanup"] = not remaining.stdout.strip()
                if not record["cleanup"]:
                    raise RuntimeError("TLS API container termination was not verified")

    def expect(self, name, expected, method, path, token=None, body=None):
        status, response = self.client.request(method, path, token, body)
        self.observations.append({"check": name, "status": status, "expected": expected})
        if status != expected:
            raise RuntimeError(f"Operator API check failed: {name}")
        return response

    def prepare_tls(self):
        self.root.mkdir(parents=True, mode=0o700, exist_ok=False)
        if self.config.docker:
            (self.root / "data").mkdir()
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
            "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost,IP:127.0.0.1",
            "-keyout", str(self.root / "key.pem"), "-out", str(self.root / "certificate.pem")],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30, check=True)
        self.client = OperatorApiCheckClient(f"https://127.0.0.1:{self.port}", self.root / "certificate.pem")

    def run(self):
        self.prepare_tls()
        source_files = ("core/operator_auth.py", "core/config.py", "ui_backend/bridge.py", "scripts/main.py")
        source_hashes = {name: hashlib.sha256((PROJECT_ROOT / name).read_bytes()).hexdigest() for name in source_files}
        self.source_hashes = source_hashes
        try:
            with self.server("authorized"):
                self.expect("anonymous inspection", 401, "GET", "/api/issues")
                self.expect("authorized inspection", 200, "GET", "/api/issues", self.viewer)
                self.expect("read-only mutation denial", 403, "POST", "/api/report-bug", self.viewer,
                            {"title": "Denied", "description": "fixture"})
                self.expect("authorized submission", 200, "POST", "/api/report-bug", self.admin,
                            {"title": "Authorized", "description": "TLS operator fixture"})
            with self.server("revoked", revoked=True):
                self.expect("revoked operator denial", 401, "GET", "/api/issues", self.admin)
                self.expect("independent viewer retained", 200, "GET", "/api/issues", self.viewer)
            with self.server("unconfigured", configured=False):
                self.expect("missing configuration denial", 503, "POST", "/api/report-bug", self.admin,
                            {"title": "Denied", "description": "fixture"})
            with DatabaseClient(self.database_path).connect() as connection:
                if connection.execute("SELECT COUNT(*) FROM issues").fetchone()[0] != 1:
                    raise RuntimeError("Denied actions changed the issue queue")
                signals = [dict(row) for row in connection.execute("SELECT * FROM trace_signals ORDER BY rowid")]
            for path in self.root.glob("server-*.log"):
                if self.admin in path.read_text() or self.viewer in path.read_text():
                    raise RuntimeError("Operator credentials appeared in server logs")
            evidence = {"transport": "TLS with verified fixture CA and localhost SAN", "observations": self.observations,
                        "signals": signals, "issues": 1, "source_hashes": source_hashes,
                        "containers": self.containers, "database": str(self.database_path.relative_to(self.root))}
            if source_hashes != {name: hashlib.sha256((PROJECT_ROOT / name).read_bytes()).hexdigest() for name in source_files}:
                raise RuntimeError("Operator API source changed during verification")
            encoded = json.dumps(evidence, indent=2)
            if self.admin in encoded or self.viewer in encoded:
                raise RuntimeError("Operator credentials appeared in evidence")
            (self.root / "evidence.json").write_text(encoded, encoding="utf-8")
        finally:
            (self.root / "checks.json").write_text(json.dumps(self.observations, indent=2), encoding="utf-8")
        print(json.dumps({"directory": str(self.root), "checks": len(self.observations), "issues": 1}))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", help="New directory for TLS fixture, isolated vault and evidence")
    parser.add_argument("--docker", action="store_true", help="Verify the fresh API image instead of a host process")
    args = parser.parse_args()
    OperatorApiCheck(OperatorApiCheckConfig(args.directory, docker=args.docker)).run()
