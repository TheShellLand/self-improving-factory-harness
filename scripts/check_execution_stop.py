"""Retain real Docker termination and authenticated interrupted-attempt recovery."""
import argparse
import asyncio
import json
import os
from pathlib import Path
import secrets
import time
from unittest.mock import patch

from fastapi.testclient import TestClient

from core.database import DatabaseClient
from core.docker_rpc import DockerRpcClient
from core.execution_ownership import ExecutionConfig, ExecutionSupervisor
from core.execution_stop import ExecutionStopClient
from core.recovery import RecoveryService
from core.vault import Vault
from ui_backend.bridge import create_app


async def check(directory):
    root = Path(directory)
    root.mkdir(parents=True, exist_ok=False)
    path = root / "vault.db"
    DatabaseClient(path).initialize()
    vault = Vault(path)
    issue = vault.create_issue({"title": "Interrupted real child", "description": "Offline termination proof"})
    _, session = vault.claim_next()
    supervisor = ExecutionSupervisor(path, config=ExecutionConfig(path, host_id="local-stop-demonstration"))
    try:
        with supervisor.execution(session):
            state = await DockerRpcClient(vault, session).perform_action("get_state")
            if not isinstance(state, dict):
                raise RuntimeError("Real RPC did not complete")
            raise asyncio.CancelledError()
    except asyncio.CancelledError:
        pass
    verifier = ExecutionStopClient(supervisor)
    recovery = RecoveryService(path, execution_stopped=verifier)
    token = secrets.token_urlsafe(48)
    credentials = json.dumps([{"credential_id": "ephemeral-check", "actor": "stop-check-operator",
        "token": token, "permissions": ["recovery.session", "issue.retry", "audit.read"],
        "expires_at": time.time() + 300}])
    statuses = {}
    with patch.dict(os.environ, {"SIFH_OPERATOR_CREDENTIALS": credentials}):
        with TestClient(create_app(path, recovery_service=recovery), base_url="https://testserver") as client:
            route = f"/api/sessions/{session}/recover"
            statuses["unauthorized"] = client.post(route, json={"reason": "not authorized"}).status_code
            # Query an unreachable real Docker endpoint; absence must not be
            # confused with failure to reach the recorded daemon.
            with patch.dict(os.environ, {"DOCKER_HOST": "unix:///tmp/sifh-missing-daemon.sock"}):
                statuses["unreachable_daemon"] = client.post(route, json={"reason": "inspect unavailable daemon"},
                    headers={"Authorization": "Bearer " + token}).status_code
            if vault.claim_next() is not None:
                raise RuntimeError("Uncertain inspection released admission")
            statuses["reconciled"] = client.post(route, json={"reason": "real child removed and parent fenced"},
                headers={"Authorization": "Bearer " + token}).status_code
            statuses["retried"] = client.post(f"/api/issues/{issue}/retry", json={"reason": "explicit safe retry"},
                headers={"Authorization": "Bearer " + token}).status_code
    if statuses != {"unauthorized": 401, "unreachable_daemon": 409, "reconciled": 200, "retried": 200}:
        raise RuntimeError("Recovery checks failed: " + json.dumps(statuses))
    with vault.database.connect() as connection:
        evidence = {"session_id": session, "issue_id": issue, "statuses": statuses,
                    "transport": "ASGI authenticated requests; real Docker lifecycle and inspection",
                    "owners": [dict(row) for row in connection.execute("SELECT * FROM execution_owners")],
                    "children": [dict(row) for row in connection.execute("SELECT * FROM execution_children")],
                    "signals": [dict(row) for row in connection.execute("SELECT * FROM trace_signals ORDER BY rowid")]}
    encoded = json.dumps(evidence, indent=2)
    if token in encoded:
        raise RuntimeError("Credential leaked into retained evidence")
    (root / "evidence.json").write_text(encoded, encoding="utf-8")
    print(json.dumps({"session_id": session, "statuses": statuses, "directory": str(root)}))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory")
    asyncio.run(check(parser.parse_args().directory))
