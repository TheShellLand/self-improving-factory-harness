"""Demonstrate stopped real-child backup, unreachable revision retention and restore."""
import argparse
import asyncio
import hashlib
import json
from pathlib import Path
from unittest.mock import patch

from core.backup import BackupClient, BackupConfig, BackupRestoreClient
from core.commit_service import CommitService
from core.database import DatabaseClient
from core.docker_rpc import DockerRpcClient
from core.evolution import EvolutionEngine
from core.execution_ownership import ExecutionConfig, ExecutionSupervisor
from core.execution_stop import ExecutionStopClient
from core.gatekeeper import GitClient
from core.proposal_verification import ProposalVerificationClient, ProposalVerificationConfig
from core.signals import SignalPulse
from core.strategy_activation import StrategySnapshotClient
from core.vault import Vault


async def check(directory):
    root = Path(directory).resolve()
    root.mkdir(parents=True, exist_ok=False)
    database = root / "source.db"
    DatabaseClient(database).initialize()
    vault = Vault(database)
    StrategySnapshotClient(database).initialize({"nested": {"retained": None}, "enabled": True})
    git = GitClient(root / "source-repository", create=True)
    with git.repo.config_writer() as writer:
        writer.set_value("user", "name", "pi agent")
        writer.set_value("user", "email", "naisanza@gmail.com")
    (git.root / "value.txt").write_text("baseline")
    git.repo.index.add(["value.txt"])
    git.repo.index.commit("Disposable backup baseline")
    baseline = git.get_last_commit()
    supervisor = ExecutionSupervisor(database, config=ExecutionConfig(database, host_id="backup-demonstration-host"))
    verification = ProposalVerificationClient(vault, git, ProposalVerificationConfig(checks=[
        ["python", "-c", "from pathlib import Path; assert Path('value.txt').read_text() in ('applied', 'pending')"]]))
    service = CommitService(database, git, verification=verification)
    vault.create_issue({"title": "Applied backup fixture", "description": "Host-authored offline lifecycle fixture"})
    _, applied_session = vault.claim_next()
    with supervisor.execution(applied_session):
        await DockerRpcClient(vault, applied_session).perform_action("get_state")
        changes = [{"filename": "value.txt", "content": "applied"}]
        identifier = await service.verify(applied_session, "Applied backup fixture", changes)
        applied = service.apply(applied_session, "Applied backup fixture", changes, verification_id=identifier)
        vault.finish(applied_session, True, "Verified fixture commit")
    # Intentionally construct the required unreachable-object case only in this
    # new disposable fixture. The backup service itself never resets a source.
    with git.exclusive():
        git.repo.head.reset(baseline, index=True, working_tree=True)
    vault.record(SignalPulse(source_agent="backup-fixture", action_type="OBSERVATION",
        payload={"session_id": applied_session, "operation": "make_fixture_commit_unreachable", "commit_sha": applied}))
    vault.create_issue({"title": "Failed fixture", "description": "Host-authored failure"})
    _, failed = vault.claim_next()
    with supervisor.execution(failed):
        vault.finish(failed, False, "Deliberate fixture failure")
    evolution = EvolutionEngine(database)
    evolution._commit_knowledge_update("First retained strategy proposal", {"nested": {"retained": None}})
    evolution._commit_knowledge_update("Second retained strategy proposal", {"enabled": False})
    vault.create_issue({"title": "Interrupted proposal fixture", "description": "Preserve RUNNING and PREPARED"})
    _, interrupted = vault.claim_next()
    class Interrupted(BaseException):
        pass
    with supervisor.execution(interrupted):
        changes = [{"filename": "value.txt", "content": "pending"}]
        identifier = await service.verify(interrupted, "Prepared backup fixture", changes)
        with patch.object(git, "execute_proposed_commit", side_effect=Interrupted()):
            try:
                service.apply(interrupted, "Prepared backup fixture", changes, verification_id=identifier)
            except Interrupted:
                pass
            else:
                raise RuntimeError("Fixture interruption did not preserve PREPARED intent")
    def fingerprint():
        return {"database": hashlib.sha256(database.read_bytes()).hexdigest(), "head": git.get_last_commit(),
                "index": hashlib.sha256(Path(git.repo.index.path).read_bytes()).hexdigest(),
                "value": (git.root / "value.txt").read_text()}
    before = fingerprint()
    application = GitClient(Path(__file__).resolve().parents[1]).get_last_commit()
    config = BackupConfig(application)
    manifest = BackupClient(database, ExecutionStopClient(supervisor), config).capture(root / "backup",
        actor="backup-check-operator", reason="Real stopped child and unreachable commit capture")
    report = BackupRestoreClient(config).restore(root / "backup", root / "restored",
        actor="backup-check-operator", reason="Separate environment verification")
    if (fingerprint() != before or applied not in manifest["repositories"][0]["required_commits"]
            or report["validated_state_before_mapping"]["unresolved_sessions"] != [interrupted]
            or not report["validated_state_before_mapping"]["unresolved_proposals"]
            or report["validated_state_before_mapping"]["knowledge_versions"] != [1, 2]
            or Vault(root / "restored/vault.db").claim_next() is not None):
        raise RuntimeError("Capture/restore did not preserve source or unresolved evidence")
    evidence = {"manifest": manifest, "restore_report": report, "source_before": before,
                "source_after": fingerprint(), "unreachable_applied_commit": applied,
                "applied_session": applied_session, "failed_session": failed, "interrupted_session": interrupted,
                "scope": "Real offline RPC and isolated checks; host-authored lifecycle fixtures; no model inference",
                "implementation_sha256": {name: hashlib.sha256(Path(name).read_bytes()).hexdigest() for name in
                    ("core/backup.py", "core/database.py", "core/database_fence.py", "core/execution_stop.py",
                     "core/gatekeeper.py", "core/recovery.py")}}
    (root / "evidence.json").write_text(json.dumps(evidence, indent=2), encoding="utf-8")
    print(json.dumps({"backup_id": manifest["backup_id"], "unreachable_commit": applied,
                      "interrupted_session": interrupted, "restore_status": report["status"], "directory": str(root)}))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory")
    asyncio.run(check(parser.parse_args().directory))
