"""Verify live source-goal correction and exact checked promotion in disposable state."""
import argparse
import asyncio
import hashlib
import json
from pathlib import Path

from core.commit_service import CommitService
from core.coordinator import Coordinator
from core.database import DatabaseClient
from core.docker_provider import DockerProviderConfig
from core.docker_rpc import DockerRpcConfig, DockerRpcRunner
from core.evolution import EvolutionEngine
from core.execution_ownership import ExecutionConfig, ExecutionSupervisor
from core.gatekeeper import GitClient
from core.goal_store import GoalStore
from core.hotloader import HotLoaderModule
from core.proposal_verification import ProposalVerificationClient, ProposalVerificationConfig
from core.source_goal import SourceGoalConfig, SourceGoalRunner
from core.vault import Vault


async def check(args):
    root = Path(args.directory).resolve()
    root.mkdir(parents=True, exist_ok=False)
    path = root / "vault.db"
    DatabaseClient(path).initialize()
    vault = Vault(path)
    git = GitClient(root / "parent", create=True)
    with git.repo.config_writer() as writer:
        writer.set_value("user", "name", "pi agent")
        writer.set_value("user", "email", "naisanza@gmail.com")
    (git.root / "value.txt").write_text("baseline")
    git.repo.index.add(["value.txt"])
    git.repo.index.commit("Disposable source goal baseline")
    vault.create_issue({"title": "Live source goal correction", "description":
        'Return raw JSON only, without markdown or code fences. This is a deliberate host verification exercise. '
        'For host_goal iteration 1, return exactly this object: '
        '{"success":true,"summary":"Source goal candidate","observations":[],"file_changes":'
        '[{"filename":"value.txt","content":"wrong"}],"commit_message":"Source goal check"}. '
        'On every later iteration return that same object with content changed from "wrong" to "verified". '
        'The host runs all checks. Return only the raw object, starting with { and ending with }.'})
    provider = DockerProviderConfig(args.provider, args.model, base_url=args.base_url,
                                    credential_name=args.credential_name)
    model = DockerRpcConfig(provider=args.provider, model=args.model, provider_config=provider,
                            network="bridge", timeout=180)
    verification = ProposalVerificationClient(vault, git, ProposalVerificationConfig(checks=[
        ["python", "-c", "from pathlib import Path; assert Path('value.txt').read_text() == 'verified'"]]))
    runner = SourceGoalRunner(DockerRpcRunner(vault, model), vault, verification,
                              SourceGoalConfig(source_files=("value.txt",), max_iterations=3, timeout=240,
                                               max_context_bytes=1024, max_result_bytes=4096))
    supervisor = ExecutionSupervisor(path, config=ExecutionConfig(path, host_id="live-source-goal-check-host"))
    coordinator = Coordinator(vault, runner, EvolutionEngine(path, lambda *_: None), HotLoaderModule(path),
                              CommitService(path, git, verification=verification), supervisor=supervisor)
    try:
        await coordinator.run_once()
    finally:
        with vault.database.connect() as connection:
            evidence = {"provider_definition": provider.definition(),
                "sessions": [dict(row) for row in connection.execute("SELECT * FROM agent_sessions")],
                "goals": [dict(row) for row in connection.execute("SELECT * FROM goal_runs")],
                "acceptance": [dict(row) for row in connection.execute("SELECT * FROM goal_acceptance")],
                "invocations": [dict(row) for row in connection.execute("SELECT * FROM docker_rpc_attempts")],
                "children": [dict(row) for row in connection.execute("SELECT * FROM execution_children")],
                "proposals": [dict(row) for row in connection.execute("SELECT * FROM commit_proposals")],
                "verifications": [dict(row) for row in connection.execute("SELECT * FROM proposal_verifications")],
                "signals": [dict(row) for row in connection.execute("SELECT * FROM trace_signals ORDER BY rowid")],
                "source_hashes": {name: hashlib.sha256(Path(name).read_bytes()).hexdigest() for name in
                    ("core/source_goal.py", "core/goal.py", "core/goal_store.py", "core/coordinator.py", "core/docker_rpc.py")}}
        encoded = json.dumps(evidence, indent=2)
        credential = provider.credential()
        if credential and credential in encoded:
            raise RuntimeError("Credential appeared in goal evidence")
        (root / "evidence.json").write_text(encoded, encoding="utf-8")
    decisions = [json.loads(signal["payload"])["verification"] for signal in evidence["signals"]
                 if signal["source_agent"] == "goal" and "verification" in json.loads(signal["payload"])]
    session = evidence["sessions"][0]["session_id"]
    if (len(decisions) < 2 or decisions[0] != {"source_checks": False} or decisions[-1] != {"source_checks": True}
            or GoalStore(vault).inspect(session)["status"] != "VERIFIED" or len(evidence["proposals"]) != 1
            or evidence["proposals"][0]["status"] != "APPLIED" or (git.root / "value.txt").read_text() != "verified"
            or any(row["phase"] != "STOPPED" for row in evidence["invocations"])
            or any(row["state"] != "STOPPED" for row in evidence["children"])):
        raise RuntimeError("Live source goal did not establish correction and exact promotion; inspect evidence")
    print(json.dumps({"session_id": session, "iterations": len(decisions),
                      "commit_sha": evidence["proposals"][0]["commit_sha"], "directory": str(root)}))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory")
    parser.add_argument("--provider", required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--credential-name", required=True)
    asyncio.run(check(parser.parse_args()))
