"""Host-owned proposal capture and disposable independent checkouts."""
from contextlib import contextmanager
from copy import deepcopy
import hashlib
import json
import math
import os
from pathlib import Path
import re
import tempfile
import time
from uuid import uuid4

import git

from core.gatekeeper import GitClient


class ProposalVerificationConfig:
    def __init__(self, *, image="smelt_factory", checks=None, policy_version="checks-v1",
                 timeout=120, cleanup_timeout=10, max_output_bytes=1024 * 1024,
                 memory="512m", cpus="1", pids_limit=128,
                 max_source_bytes=64 * 1024 * 1024, max_source_files=10000):
        from core.config import PiAgentConfig
        self.timeout = PiAgentConfig._positive(timeout, "SMELT_CHECK_TIMEOUT", 120)
        self.cleanup_timeout = PiAgentConfig._positive(cleanup_timeout, "SMELT_CHECK_CLEANUP_TIMEOUT", 10)
        if not isinstance(checks, (tuple, list)) or not checks:
            raise ValueError("At least one host-selected check is required")
        if any(not isinstance(command, (tuple, list)) or not command or
               any(not isinstance(arg, str) or not arg or "\0" in arg for arg in command)
               for command in checks):
            raise ValueError("Checks must be explicit nonempty argument lists")
        if type(max_output_bytes) is not int or max_output_bytes < 1:
            raise ValueError("Output budget must be a positive integer")
        if type(pids_limit) is not int or pids_limit < 1:
            raise ValueError("PID limit must be positive")
        if not isinstance(memory, str) or not re.fullmatch(r"[1-9][0-9]*[kmg]", memory):
            raise ValueError("Memory must be a positive Docker size")
        if (not isinstance(cpus, str) or not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", cpus)
                or not math.isfinite(float(cpus)) or float(cpus) <= 0):
            raise ValueError("CPU limit must be positive")
        for value in (image, policy_version):
            if not isinstance(value, str) or not value.strip() or value.startswith("-") or "\0" in value:
                raise ValueError("Image and policy version must be nonblank strings")
        self.image = image
        self.checks = tuple(tuple(command) for command in checks)
        self.policy_version = policy_version
        self.max_output_bytes = max_output_bytes
        self.memory, self.cpus, self.pids_limit = memory, cpus, pids_limit
        for value in (max_source_bytes, max_source_files):
            if type(value) is not int or value < 1:
                raise ValueError("Source budgets must be positive integers")
        self.max_source_bytes, self.max_source_files = max_source_bytes, max_source_files

    def policy(self):
        return {"image": self.image, "checks": self.checks, "version": self.policy_version,
                "timeout": self.timeout, "cleanup_timeout": self.cleanup_timeout,
                "max_output_bytes": self.max_output_bytes, "memory": self.memory,
                "cpus": self.cpus, "pids_limit": self.pids_limit, "network": "none", "user": "65534:65534",
                "max_source_bytes": self.max_source_bytes, "max_source_files": self.max_source_files,
                "isolation_contract": "no-mounts-unprivileged-v1"}


class ProposalCheckoutClient:
    def __init__(self, gatekeeper):
        self.gatekeeper = gatekeeper

    @staticmethod
    def digest(value):
        return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False,
                                         separators=(",", ":")).encode()).hexdigest()

    def capture(self, message, changes):
        with self.gatekeeper.exclusive():
            return self._capture_exclusive(message, changes)

    def _capture_exclusive(self, message, changes):
        with self.gatekeeper.repo.git.custom_environment(GIT_OPTIONAL_LOCKS="0"):
            self.gatekeeper._validate(message, changes)
        snapshot = self.gatekeeper.proposal_snapshot(message, changes)
        if not isinstance(snapshot["before_sha"], str) or not re.fullmatch(r"[0-9a-f]{40}", snapshot["before_sha"]):
            raise ValueError("Proposal checks require a committed base revision")
        if not changes:
            raise ValueError("A proposal must contain file replacements")
        return deepcopy(snapshot)

    @contextmanager
    def materialize(self, snapshot, changes):
        """Never share Git metadata or object hardlinks with the parent checkout."""
        if snapshot["repository"] != str(self.gatekeeper.root):
            raise ValueError("Proposal repository differs from the host-selected checkout")
        if self.gatekeeper.proposal_snapshot(snapshot["message"], changes) != snapshot:
            # A changed parent can be reverified from a newly captured proposal, not silently rebased.
            raise ValueError("Proposal content or base revision changed")
        with tempfile.TemporaryDirectory(prefix="smelt-proposal-") as directory:
            root = Path(directory) / "checkout"
            template = Path(directory) / "empty-template"
            template.mkdir()
            environment = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
                           "GIT_ATTR_NOSYSTEM": "1", "GIT_CONFIG_COUNT": "1",
                           "GIT_CONFIG_KEY_0": "core.hooksPath", "GIT_CONFIG_VALUE_0": os.devnull,
                           "GIT_TEMPLATE_DIR": str(template)}
            repo = git.Repo.clone_from(str(self.gatekeeper.root), root, no_hardlinks=True,
                                       no_checkout=True, env=environment)
            try:
                repo.git.update_environment(**environment)
                repo.git.checkout("--detach", snapshot["before_sha"])
                checkout = GitClient(root)
                replacements = checkout._validate(snapshot["message"], changes)
                for path, content in replacements.items():
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(content.encode("utf-8"))
                yield root
            finally:
                repo.close()


class ProposalVerificationClient:
    def __init__(self, vault, gatekeeper, config, *, sandbox=None):
        from core.check_sandbox import SandboxCheckClient
        self.vault, self.config = vault, config
        self.checkout = ProposalCheckoutClient(gatekeeper)
        self.sandbox = sandbox if sandbox is not None else SandboxCheckClient(vault, config)

    def inspect(self, verification_id):
        from core.strategy import StrategyProposal
        with self.vault.database.connect() as connection:
            row = connection.execute("SELECT * FROM proposal_verifications WHERE verification_id = ?",
                                     (verification_id,)).fetchone()
        if row is None:
            raise ValueError("Verification evidence is missing")
        record = json.loads(row["evidence"], object_pairs_hook=StrategyProposal.unique_object)
        if (self.checkout.digest(record) != row["evidence_hash"] or record["verification_id"] != row["verification_id"]
                or record["session_id"] != row["session_id"]
                or self.checkout.digest(record["snapshot"]) != row["manifest_hash"]):
            raise ValueError("Verification evidence failed integrity validation")
        return record

    def _passed(self, record):
        from core.check_sandbox import SandboxCheckClient
        checks = record["checks"]
        policy = record["policy"]
        if len(checks) != len(policy["checks"]) or not checks:
            return False
        if len({result.get("run_id") for result in checks}) != len(checks):
            return False
        for expected, result in zip(policy["checks"], checks):
            if (list(expected) != result.get("argv") or result.get("cleanup") is not True
                    or result.get("decision") != "ACCEPTED" or type(result.get("exit_code")) is not int
                    or result["exit_code"] != 0 or result.get("failure") or result.get("output_truncated")
                    or not isinstance(result.get("image_id"), str)
                    or not re.fullmatch(r"sha256:[0-9a-f]{64}", result["image_id"])
                    or not isinstance(result.get("output"), str)
                    or not SandboxCheckClient.isolation_is_valid(result.get("isolation"))
                    or not all(isinstance(result.get(key), str) and result[key]
                               for key in ("container_id", "container_name"))):
                return False
            times = [result.get(key) for key in ("started_at", "ended_at")]
            if any(type(value) not in (int, float) or not math.isfinite(value) or value <= 0 for value in times):
                return False
            if times[1] < times[0]:
                return False
            with self.vault.database.connect() as connection:
                run = connection.execute("SELECT session_id, phase FROM check_runs WHERE run_id = ?",
                                         (result["run_id"],)).fetchone()
            if run is None or tuple(run) != (record["session_id"], "STOPPED"):
                return False
        return len({result["image_id"] for result in checks}) == 1

    async def verify(self, session_id, message, changes):
        from core.signals import SignalPulse
        changes = deepcopy(changes)
        encoded_changes = json.dumps(changes, allow_nan=False)
        if len(encoded_changes.encode()) > self.config.max_source_bytes:
            raise ValueError("Proposal source evidence exceeds the host budget")
        snapshot = self.checkout.capture(message, changes)
        policy = deepcopy(self.config.policy())
        with self.vault.database.connect() as connection:
            session = connection.execute("SELECT r.issue_id FROM issue_runs r JOIN agent_sessions s USING(session_id) "
                                         "WHERE session_id = ? AND s.status = 'RUNNING'", (session_id,)).fetchone()
            if session is None:
                raise ValueError("Verification requires a running claimed session")
            if connection.execute("SELECT 1 FROM commit_proposals WHERE status = 'PREPARED'").fetchone():
                raise ValueError("Resolve pending Git work before verification")
        record = {"schema": 1, "verification_id": str(uuid4()), "session_id": session_id,
                  "issue_id": session[0], "snapshot": snapshot, "policy": policy,
                  "started_at": time.time(), "checks": [], "decision": "REJECTED"}
        try:
            with self.checkout.materialize(snapshot, changes) as root:
                for command in policy["checks"]:
                    record["checks"].append(await self.sandbox.run(session_id, root, command))
            if (self.checkout.digest(self.config.policy()) != self.checkout.digest(policy)
                    or self.checkout.capture(message, changes) != snapshot):
                raise ValueError("Proposal or policy changed during verification")
            if self._passed(record):
                record["decision"] = "ACCEPTED"
        except BaseException as error:
            record["failure"] = type(error).__name__
            raise
        finally:
            record["ended_at"] = time.time()
            with self.vault.database.connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                connection.execute("INSERT INTO proposal_verifications VALUES (?, ?, ?, ?, ?)",
                    (record["verification_id"], session_id, self.checkout.digest(snapshot), self.checkout.digest(record),
                     json.dumps(record, allow_nan=False)))
                connection.execute("INSERT INTO proposal_sources VALUES (?, ?, ?)",
                    (record["verification_id"], encoded_changes, self.checkout.digest(changes)))
                self.vault._record(connection, SignalPulse(source_agent="proposal-verification", action_type="RESULT",
                    payload={"verification_id": record["verification_id"], "session_id": session_id,
                             "issue_id": record["issue_id"], "decision": record["decision"],
                             "manifest_hash": self.checkout.digest(snapshot)}))
        return record["verification_id"]

    @staticmethod
    def source_changes(vault, verification_id):
        import hashlib
        from core.strategy import StrategyProposal
        with vault.database.connect() as connection:
            row = connection.execute("SELECT s.*, v.evidence, v.evidence_hash FROM proposal_sources s "
                "JOIN proposal_verifications v USING(verification_id) WHERE verification_id = ?", (verification_id,)).fetchone()
        if row is None:
            return None
        changes = json.loads(row["changes"], object_pairs_hook=StrategyProposal.unique_object)
        record = json.loads(row["evidence"], object_pairs_hook=StrategyProposal.unique_object)
        if (ProposalCheckoutClient.digest(changes) != row["changes_hash"]
                or ProposalCheckoutClient.digest(record) != row["evidence_hash"]
                or {Path(change["filename"]).as_posix(): hashlib.sha256(change["content"].encode()).hexdigest()
                    for change in changes} != record["snapshot"]["files"]):
            raise ValueError("Retained proposal sources differ from their verified manifest")
        return changes

    def require_accepted(self, verification_id, session_id, message, changes):
        record = self.inspect(verification_id)
        snapshot = self.checkout.capture(message, changes)
        if (record["decision"] != "ACCEPTED" or record["session_id"] != session_id
                or self.checkout.digest(record["snapshot"]) != self.checkout.digest(snapshot)
                or self.checkout.digest(record["policy"]) != self.checkout.digest(self.config.policy())
                or not self._passed(record)
                or self.sandbox.image_identity() != record["checks"][0]["image_id"]):
            raise ValueError("Exact proposal, session and current policy require accepted verification")
        return deepcopy(record)
