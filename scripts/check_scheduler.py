"""Exercise durable scheduling with real offline RPC and verified fixture code."""
import argparse
import asyncio
import json
import os
from pathlib import Path
import secrets
import time
from unittest.mock import patch

from core.commit_service import CommitService
from core.coordinator import Coordinator
from core.database import DatabaseClient
from core.docker_rpc import DockerRpcClient, DockerRpcConfig
from core.evolution import EvolutionEngine
from core.execution_ownership import ExecutionConfig, ExecutionSupervisor
from core.execution_stop import ExecutionStopClient
from core.gatekeeper import GitClient
from core.hotloader import HotLoaderModule
from core.operator_auth import OperatorAuthClient
from core.proposal_verification import ProposalVerificationClient, ProposalVerificationConfig
from core.recovery import RecoveryService
from core.scheduler import Scheduler, SchedulerConfig
from core.vault import Vault
from scripts.check_docker_rpc import StalledRpcClient


class SchedulerFixtureRunner:
    def __init__(self, vault):
        self.vault = vault
        self.stall_next = False
        self.ready = asyncio.Event()

    async def __call__(self, issue, session, strategy):
        if self.stall_next:
            self.stall_next = False
            client = StalledRpcClient(self.vault, session, DockerRpcConfig(timeout=30))
            self.ready = client.ready
            await client.perform_action("get_state")
        else:
            await DockerRpcClient(self.vault, session).perform_action("get_state")
        result = {"success": True, "summary": "Offline real-container lifecycle fixture completed"}
        if issue["title"] == "verified source fixture":
            result.update(commit_message="Verify scheduler fixture", file_changes=[
                {"filename": "value.txt", "content": "verified"}])
        return result


async def check(directory):
    root = Path(directory).resolve()
    root.mkdir(parents=True, exist_ok=False)
    path = root / "vault.db"
    DatabaseClient(path).initialize()
    vault = Vault(path)
    gatekeeper = GitClient(root / "parent", create=True)
    with gatekeeper.repo.config_writer() as writer:
        writer.set_value("user", "name", "pi agent")
        writer.set_value("user", "email", "naisanza@gmail.com")
    (gatekeeper.root / "value.txt").write_text("baseline")
    gatekeeper.repo.index.add(["value.txt"])
    gatekeeper.repo.index.commit("Disposable scheduler baseline")
    supervisor = ExecutionSupervisor(path, config=ExecutionConfig(path, host_id="local-scheduler-demonstration"))
    verifier = ProposalVerificationClient(vault, gatekeeper, ProposalVerificationConfig(checks=[
        ["python", "-c", "from pathlib import Path; assert Path('value.txt').read_text() == 'verified'"]]))
    service = CommitService(path, gatekeeper, verification=verifier)
    runner = SchedulerFixtureRunner(vault)
    coordinator = Coordinator(vault, runner, EvolutionEngine(path, lambda issue, traces: None),
                              HotLoaderModule(path), service, supervisor=supervisor)
    settings = SchedulerConfig(poll_interval=0.05, shutdown_grace=0.2, cleanup_wait=15)
    scheduler = Scheduler(coordinator, config=settings)
    def control(instance, operation):
        return instance.client.control(operation, actor="scheduler-check-operator", reason="real lifecycle demonstration",
            ownership_version=instance.client.status()["ownership_version"])
    vault.create_issue({"title": "verified source fixture", "description": "Host-authored fixture; no inference", "priority": 20})
    vault.create_issue({"title": "second fixture", "description": "Prove sequential real RPC", "priority": 10})
    completed = []
    with scheduler.ownership():
        if await scheduler.run_once() is not None:
            raise RuntimeError("Fresh scheduler did not default to paused")
        control(scheduler, "resume")
        completed.append(await scheduler.run_once())
        control(scheduler, "pause")
        if await scheduler.run_once() is not None:
            raise RuntimeError("Paused scheduler admitted work")
        control(scheduler, "resume")
        completed.append(await scheduler.run_once())
    issue = vault.create_issue({"title": "interrupted child", "description": "Cancel real RPC after readiness"})
    runner.stall_next = True
    worker = Scheduler(coordinator, config=settings)
    task = asyncio.create_task(worker.run())
    try:
        # Wait for the runner to install its child readiness event, then for
        # actual RPC settlement before deliberately exceeding shutdown grace.
        async with asyncio.timeout(15):
            while runner.stall_next:
                await asyncio.sleep(0.01)
            await runner.ready.wait()
        control(worker, "shutdown")
        await asyncio.wait_for(task, 20)
    finally:
        if not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
    interrupted = worker.client.status()["active_sessions"]
    if len(interrupted) != 1 or vault.claim_next() is not None:
        raise RuntimeError("Interrupted attempt lost its admission blocker")
    stop = ExecutionStopClient(supervisor)
    recovery = RecoveryService(path, execution_stopped=stop, gatekeeper=gatekeeper)
    token = secrets.token_urlsafe(48)
    credentials = json.dumps([{"credential_id": "ephemeral-scheduler-check", "actor": "scheduler-check-operator",
        "token": token, "permissions": ["recovery.session", "issue.retry"], "expires_at": time.time() + 300}])
    with patch.dict(os.environ, {"SIFH_OPERATOR_CREDENTIALS": credentials}):
        auth = OperatorAuthClient()
        actor = auth.require(token, "recovery.session").actor
        recovery.fail_session(interrupted[0], actor=actor, reason="Real child removed and protected parent fenced")
        actor = auth.require(token, "issue.retry").actor
        recovery.retry_issue(issue, actor=actor, reason="Explicit authenticated retry")
    replacement = Scheduler(coordinator, config=settings)
    with replacement.ownership():
        if await replacement.run_once() is not None:
            raise RuntimeError("Shutdown pause was not retained")
        control(replacement, "resume")
        completed.append(await replacement.run_once())
        control(replacement, "shutdown")
    with vault.database.connect() as connection:
        evidence = {"scope": "Real containers and host-authored offline results; no model inference",
            "completed": completed, "interrupted": interrupted,
            "sessions": [dict(row) for row in connection.execute("SELECT * FROM agent_sessions ORDER BY start_time")],
            "owners": [dict(row) for row in connection.execute("SELECT * FROM execution_owners")],
            "children": [dict(row) for row in connection.execute("SELECT * FROM execution_children")],
            "proposals": [dict(row) for row in connection.execute("SELECT * FROM commit_proposals")],
            "verification_links": [dict(row) for row in connection.execute("SELECT * FROM proposal_verification_links")],
            "verifications": [dict(row) for row in connection.execute("SELECT * FROM proposal_verifications")],
            "signals": [dict(row) for row in connection.execute("SELECT * FROM trace_signals ORDER BY rowid")],
            "scheduler": replacement.client.status()}
    if len(evidence["sessions"]) != 4 or len(evidence["proposals"]) != 1 or evidence["proposals"][0]["status"] != "APPLIED":
        raise RuntimeError("Expected four retained attempts and one verified commit")
    if (gatekeeper.root / "value.txt").read_text() != "verified":
        raise RuntimeError("Parent differs from verified fixture")
    for child in evidence["children"]:
        if child["state"] != "STOPPED" or not stop.docker.absent(json.loads(child["identity"]), child["owner_id"]):
            raise RuntimeError("A real container remains unresolved")
    active = None
    for signal in evidence["signals"]:
        if signal["source_agent"] == "execution-owner":
            payload = json.loads(signal["payload"])
            if signal["action_type"] == "ACTION_START":
                if active is not None:
                    raise RuntimeError("Protected executions overlapped")
                active = payload["owner_id"]
            else:
                if active != payload["owner_id"]:
                    raise RuntimeError("Execution ownership evidence is incomplete")
                active = None
    encoded = json.dumps(evidence, indent=2)
    if token in encoded or active is not None:
        raise RuntimeError("Invalid retained evidence")
    (root / "evidence.json").write_text(encoded, encoding="utf-8")
    print(json.dumps({"completed": completed, "interrupted": interrupted,
                      "commit_sha": evidence["proposals"][0]["commit_sha"], "directory": str(root)}))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory")
    asyncio.run(check(parser.parse_args().directory))
