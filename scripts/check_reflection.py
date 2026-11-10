"""Run live analysis of a clearly labeled synthetic failed attempt; retain evidence."""
import argparse
import asyncio
import json
from pathlib import Path

from core.database import DatabaseClient
from core.evolution import EvolutionEngine
from core.hotloader import HotLoaderModule
from core.reflection_client import PiReflectionClient
from core.signals import SignalPulse
from core.strategy_activation import StrategySnapshotClient
from core.vault import Vault


async def check(directory):
    root = Path(directory)
    root.mkdir(parents=True, exist_ok=False)
    database = root / "vault.db"
    DatabaseClient(database).initialize()
    vault = Vault(database)
    StrategySnapshotClient(database).initialize({})
    vault.create_issue({"title": "Synthetic missing-context analysis fixture",
        "description": "The synthetic runner guessed instead of requesting the missing bug report. "
                       "Analyze the recorded failure and propose how to request context first."})
    issue, session = vault.claim_next()
    vault.record(SignalPulse(source_agent="synthetic-fixture", action_type="RESULT",
        payload={"session_id": session, "success": False, "summary": "Host verification rejected an "
                 "unsupported guessed fix. No source files or test outputs were supplied. "
                 "This is synthetic evidence for analysis transport, not a real failed model run."}))
    vault.finish(session, False, "Synthetic fixture; missing context")
    version = None
    try:
        version = await EvolutionEngine(database, PiReflectionClient(vault)).reflect_session_async(issue, session)
        loader = HotLoaderModule(database)
        loader.sync_once()
        if loader.get_active_config() != {}:
            raise RuntimeError("Analysis must not activate its proposal")
        if version is None:
            raise RuntimeError("Analysis returned no proposal; live update not demonstrated")
    finally:
        with vault.database.connect() as connection:
            evidence = {"session_id": session, "version": version,
                "fixture": "synthetic failed execution; real analysis invocation",
                "updates": [dict(row) for row in connection.execute("SELECT * FROM knowledge_updates")],
                "signals": [dict(row) for row in connection.execute("SELECT * FROM trace_signals ORDER BY rowid")]}
        (root / "evidence.json").write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"session_id": session, "proposal_version": version, "directory": str(root)}))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", help="New directory for isolated analysis evidence")
    asyncio.run(check(parser.parse_args().directory))
