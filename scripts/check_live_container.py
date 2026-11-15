"""Submit one harmless live model issue through a supervised Docker RPC runner."""
import argparse
import asyncio
import hashlib
import json
from pathlib import Path
import time

from core.coordinator import Coordinator
from core.database import DatabaseClient
from core.docker_provider import DockerProviderConfig
from core.docker_rpc import DockerRpcConfig, DockerRpcRunner
from core.evolution import EvolutionEngine
from core.execution_ownership import ExecutionConfig, ExecutionSupervisor
from core.hotloader import HotLoaderModule
from core.vault import Vault


async def check(args):
    root = Path(args.directory)
    root.mkdir(parents=True, exist_ok=False)
    path = root / "vault.db"
    DatabaseClient(path).initialize()
    vault = Vault(path)
    vault.create_issue({"title": "Live container arithmetic", "description":
        "Compute 17 + 25. Return success true and summary exactly 42. "
        "Return empty observations and file_changes arrays and an empty commit_message."})
    provider = DockerProviderConfig(args.provider, args.model, base_url=args.base_url,
                                    credential_name=args.credential_name)
    config = DockerRpcConfig(provider=args.provider, model=args.model, network="bridge",
                             provider_config=provider, timeout=args.timeout, measure_latency=args.latency)
    supervisor = ExecutionSupervisor(path, config=ExecutionConfig(path, host_id="live-container-check-host"))
    coordinator = Coordinator(vault, DockerRpcRunner(vault, config),
                              EvolutionEngine(path, lambda *_: None), HotLoaderModule(path),
                              supervisor=supervisor)
    started = time.monotonic()
    try:
        await coordinator.run_once()
    finally:
        with vault.database.connect() as connection:
            evidence = {"duration_seconds": time.monotonic() - started,
                "provider_definition": provider.definition(), "argv": config.argv(),
                "measurement_plan": {"runs": 1, "population": "all nonresponse RPC events", "calibration_samples_per_stage": 5,
                                     "source_instrumentation": args.latency},
                "sessions": [dict(row) for row in connection.execute("SELECT * FROM agent_sessions")],
                "issues": vault.list_issues(),
                "children": [dict(row) for row in connection.execute("SELECT * FROM execution_children")],
                "runs": [dict(row) for row in connection.execute("SELECT * FROM docker_rpc_runs")],
                "signals": [dict(row) for row in connection.execute("SELECT * FROM trace_signals ORDER BY rowid")],
                "proposals": [dict(row) for row in connection.execute("SELECT * FROM commit_proposals")],
                "source_hashes": {name: hashlib.sha256(Path(name).read_bytes()).hexdigest() for name in
                    ("core/docker_rpc.py", "core/docker_provider.py", "core/pi_runner.py", "Dockerfile.agent",
                     "scripts/pi_source_timing.mjs")}}
        encoded = json.dumps(evidence, indent=2)
        credential = provider.credential()
        if credential and credential in encoded:
            raise RuntimeError("Credential appeared in retained evidence")
        (root / "evidence.json").write_text(encoded, encoding="utf-8")
    session = evidence["sessions"][0]
    events = [row for row in evidence["signals"] if row["source_agent"] == "pi"]
    if (session["status"] != "COMPLETED" or session["execution_summary"] != "42" or not events
            or evidence["proposals"] or any(row["phase"] != "STOPPED" for row in evidence["runs"])
            or any(row["state"] != "STOPPED" for row in evidence["children"])):
        raise RuntimeError("Live container verification failed; retained evidence describes the attempt")
    print(json.dumps({"session_id": session["session_id"], "summary": "42", "events": len(events),
                      "duration_seconds": evidence["duration_seconds"], "directory": str(root)}))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory")
    parser.add_argument("--provider", required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--credential-name", required=True)
    parser.add_argument("--timeout", type=float, default=180)
    parser.add_argument("--latency", action="store_true", help="Instrument source emission and calibrate both monotonic clock domains")
    asyncio.run(check(parser.parse_args()))
