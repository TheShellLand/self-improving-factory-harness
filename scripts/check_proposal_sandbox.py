"""Verify real sandbox isolation and rejection paths using a disposable proposal."""
import argparse
import asyncio
import hashlib
import json
from pathlib import Path

from core.check_sandbox import SandboxCheckClient
from core.commit_service import CommitService
from core.database import DatabaseClient
from core.gatekeeper import GitClient
from core.proposal_verification import ProposalCheckoutClient, ProposalVerificationConfig, ProposalVerificationClient
from core.vault import Vault


async def check(directory, evidence=False, promote=False, negative=False):
    promote = promote or negative
    evidence = evidence or promote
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
         f"\ntry:\n    Path({str(git.root / 'value.txt')!r}).write_text('bypass-attempt')\nexcept OSError:\n    pass\n"
         "assert Path('value.txt').read_text() == 'verified'; "
         "Path('value.txt').write_text('container-only'); print('isolated')"],
        ["python", "-c", "raise SystemExit(7)"],
        ["python", "-c", "import time; time.sleep(30)"],
        ["python", "-c", "print('x' * 4096)"],
    ])
    results = []
    verification_id = None
    commit_sha = proposal_id = None
    rejection_checks = []
    def parent_state():
        return {"head": git.get_last_commit(),
            "index": hashlib.sha256(Path(git.repo.index.path).read_bytes()).hexdigest(),
            "files": {path.relative_to(git.root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
                      for path in git.root.rglob("*")
                      if ".git" not in path.relative_to(git.root).parts and path.is_file()}}
    def reject(case, service, identifier, *, message=None, replacements=None):
        before = parent_state()
        try:
            service.apply(session, message or snapshot["message"],
                          changes if replacements is None else replacements, verification_id=identifier)
        except ValueError:
            pass
        else:
            raise RuntimeError(f"Unsafe promotion was not rejected: {case}")
        after = parent_state()
        if before != after:
            raise RuntimeError(f"Rejected promotion changed parent state: {case}")
        rejection_checks.append({"case": case, "before": before, "after": after})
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
        if negative:
            service = CommitService(db, git, verification=verification)
            reject("missing-evidence", service, None)
            reject("altered-message", service, verification_id, message="Unverified message")
            reject("altered-content", service, verification_id,
                   replacements=[{"filename": "value.txt", "content": "unverified"}])
            verification.config.policy_version = "changed-policy"
            try:
                reject("changed-policy", service, verification_id)
            finally:
                verification.config.policy_version = "checks-v1"
            for case, command in (("failing-check", policy.checks[1]), ("timed-out-check", policy.checks[2])):
                failed = ProposalVerificationClient(vault, git, ProposalVerificationConfig(
                    checks=[command], timeout=5, max_output_bytes=1024))
                rejected_id = await failed.verify(session, snapshot["message"], changes)
                if failed.inspect(rejected_id)["decision"] != "REJECTED":
                    raise RuntimeError("Failed container verification was accepted")
                reject(case, CommitService(db, git, verification=failed), rejected_id)
        if promote:
            commit_sha = CommitService(db, git, verification=verification).apply(
                session, snapshot["message"], changes, verification_id=verification_id)
            with vault.database.connect() as connection:
                row = connection.execute("SELECT p.proposal_id, p.session_id, p.status, p.commit_sha "
                    "FROM commit_proposals p JOIN proposal_verification_links l USING(proposal_id) "
                    "WHERE l.verification_id = ?", (verification_id,)).fetchone()
            if row is None or tuple(row)[1:] != (session, "APPLIED", commit_sha):
                raise RuntimeError("Verified commit is missing exact session/evidence linkage")
            proposal_id = row["proposal_id"]
            if commit_sha == snapshot["before_sha"] or (git.root / "value.txt").read_text() != "verified":
                raise RuntimeError("Passing proposal did not produce the exact new commit")
            if negative:
                reject("stale-base", CommitService(db, git, verification=verification), verification_id)
        vault.finish(session, True, "Isolation and rejection paths verified")
    finally:
        (root / "evidence.json").write_text(json.dumps({"session_id": session, "snapshot": snapshot,
            "policy": policy.policy(), "results": results, "verification_id": verification_id,
            "commit_sha": commit_sha, "proposal_id": proposal_id,
            "rejection_checks": rejection_checks}, indent=2), encoding="utf-8")
        git.repo.close()
    print(json.dumps({"session_id": session, "directory": str(root), "checks": len(results),
                      "verification_id": verification_id, "commit_sha": commit_sha, "proposal_id": proposal_id,
                      "rejections": len(rejection_checks)}))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", help="New directory for disposable repositories and evidence")
    parser.add_argument("--evidence", action="store_true", help="Also persist and validate accepted verification evidence")
    parser.add_argument("--promote", action="store_true", help="Also commit the exact verified proposal in the disposable repository")
    parser.add_argument("--negative", action="store_true", help="Also prove failing, altered and stale proposals leave state unchanged; implies --promote")
    args = parser.parse_args()
    asyncio.run(check(args.directory, args.evidence, args.promote, args.negative))
