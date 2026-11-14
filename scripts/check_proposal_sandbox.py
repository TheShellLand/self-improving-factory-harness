"""Verify real sandbox isolation and rejection paths using a disposable proposal."""
import argparse
import asyncio
import json
from pathlib import Path

from core.check_sandbox import SandboxCheckClient
from core.database import DatabaseClient
from core.gatekeeper import GitClient
from core.proposal_verification import ProposalCheckoutClient, ProposalVerificationConfig, ProposalVerificationClient
from core.vault import Vault


async def check(directory, evidence=False):
    root = Path(directory).resolve()
    root.mkdir(parents=True, exist_ok=False)
    db = root / "vault.db"
    DatabaseClient(db).initialize()
    vault = Vault(db)
    vault.create_issue({"title": "Sandbox source verification", "description": "Disposable isolation fixture"})
    _, session = vault.claim_next()
    git = GitClient(root / "parent", create=True)
    with git.repo.config_writer() as writer:
        writer.set_value("user", "name", "pi agent")
        writer.set_value("user", "email", "naisanza@gmail.com")
    (git.root / "value.txt").write_text("baseline")
    git.repo.index.add(["value.txt"])
    git.repo.index.commit("Disposable baseline")
    credential = Path(git.repo.git_dir) / "private-credential-fixture"
    credential.write_text("synthetic metadata isolation sentinel")
    source = ProposalCheckoutClient(git)
    changes = [{"filename": "value.txt", "content": "verified"}]
    snapshot = source.capture("Verified disposable proposal", changes)
    index = Path(git.repo.index.path).read_bytes()
    policy = ProposalVerificationConfig(timeout=5, max_output_bytes=1024, checks=[
        ["python", "-c", "import os; from pathlib import Path; "
         "assert os.getuid() == 65534; assert not Path('/var/run/docker.sock').exists(); "
         "assert not Path('.git').exists(); "
         f"assert not Path({str(credential)!r}).exists(); "
         "assert Path('value.txt').read_text() == 'verified'; "
         "Path('value.txt').write_text('container-only'); print('isolated')"],
        ["python", "-c", "raise SystemExit(7)"],
        ["python", "-c", "import time; time.sleep(30)"],
        ["python", "-c", "print('x' * 4096)"],
    ])
    results = []
    verification_id = None
    try:
        with source.materialize(snapshot, changes) as checkout:
            client = SandboxCheckClient(vault, policy)
            for command in policy.checks:
                results.append(await client.run(session, checkout, command))
        if [r["decision"] for r in results] != ["ACCEPTED", "REJECTED", "REJECTED", "REJECTED"]:
            raise RuntimeError("Sandbox decisions differ from the required outcomes")
        if results[2].get("failure") != "TimeoutError" or not results[3].get("output_truncated"):
            raise RuntimeError("Timeout or output limit was not enforced")
        if not all(r["cleanup"] for r in results):
            raise RuntimeError("Sandbox termination was not verified")
        if evidence:
            verification = ProposalVerificationClient(vault, git, ProposalVerificationConfig(
                checks=[policy.checks[0]], timeout=5, max_output_bytes=1024))
            verification_id = await verification.verify(session, snapshot["message"], changes)
            verification.require_accepted(verification_id, session, snapshot["message"], changes)
        if (git.get_last_commit() != snapshot["before_sha"] or
                (git.root / "value.txt").read_text() != "baseline" or
                Path(git.repo.index.path).read_bytes() != index):
            raise RuntimeError("Sandbox checks modified the parent repository")
        vault.finish(session, True, "Isolation and rejection paths verified")
    finally:
        (root / "evidence.json").write_text(json.dumps({"session_id": session, "snapshot": snapshot,
            "policy": policy.policy(), "results": results, "verification_id": verification_id}, indent=2), encoding="utf-8")
        git.repo.close()
    print(json.dumps({"session_id": session, "directory": str(root), "checks": len(results),
                      "verification_id": verification_id}))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", help="New directory for disposable repositories and evidence")
    parser.add_argument("--evidence", action="store_true", help="Also persist and validate accepted verification evidence")
    args = parser.parse_args()
    asyncio.run(check(args.directory, args.evidence))
