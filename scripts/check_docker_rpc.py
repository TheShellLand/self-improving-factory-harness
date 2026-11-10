"""Exercise the host Docker RPC transport without inference in a fresh vault."""
import argparse
import asyncio
import json
from pathlib import Path

from core.database import DatabaseClient
from core.vault import Vault
from core.docker_rpc import DockerRpcClient, DockerRpcConfig
from core.pi_client import PiAgentError


class StalledRpcClient(DockerRpcClient):
    """Exercise lifecycle deadlines after a real successful RPC, without inference."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.ready = asyncio.Event()

    async def _exchange(self, *args):
        await super()._exchange(*args)
        self.ready.set()
        await asyncio.Future()


async def check(directory, lifecycle=False):
    root = Path(directory)
    root.mkdir(parents=True, exist_ok=False)
    path = root / "vault.db"
    DatabaseClient(path).initialize()
    vault = Vault(path)
    vault.create_issue({"title": "Docker RPC check", "description": "Offline get_state"})
    _, session = vault.claim_next()
    state = await DockerRpcClient(vault, session).perform_action("get_state")
    if not isinstance(state, dict):
        raise RuntimeError("Expected pi state object")
    vault.finish(session, True, "Offline Docker RPC verified")
    sessions = [session]
    if lifecycle:
        for operation in ("timeout", "cancellation"):
            vault.create_issue({"title": operation, "description": "Offline lifecycle check"})
            _, session = vault.claim_next()
            sessions.append(session)
            client = StalledRpcClient(vault, session, DockerRpcConfig(timeout=5))
            if operation == "timeout":
                try:
                    await client.perform_action("get_state")
                except PiAgentError:
                    if not client.ready.is_set():
                        raise RuntimeError("Deadline occurred before real RPC completed")
                else:
                    raise RuntimeError("Expected timeout")
            else:
                task = asyncio.create_task(client.perform_action("get_state"))
                try:
                    await asyncio.wait_for(client.ready.wait(), 5)
                finally:
                    task.cancel()
                    try:
                        await task
                    except asyncio.CancelledError:
                        pass
            with vault.database.connect() as connection:
                phase = connection.execute("SELECT phase FROM docker_rpc_runs WHERE session_id = ?",
                                           (session,)).fetchone()[0]
            if phase != "STOPPED":
                raise RuntimeError("Termination was not proven")
            vault.finish(session, False, f"Expected {operation}; termination verified")
    with vault.database.connect() as connection:
        evidence = {"runs": [dict(row) for row in connection.execute("SELECT * FROM docker_rpc_runs")],
                    "signals": [dict(row) for row in connection.execute("SELECT * FROM trace_signals ORDER BY rowid")]}
    (root / "evidence.json").write_text(json.dumps(evidence, indent=2), encoding="utf-8")
    print(json.dumps({"sessions": sessions, "directory": str(root)}))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory")
    parser.add_argument("--lifecycle", action="store_true",
                        help="Also check timeout and cancellation after offline RPC")
    args = parser.parse_args()
    asyncio.run(check(args.directory, args.lifecycle))
