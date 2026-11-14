"""Host-owned proposal capture and disposable independent checkouts."""
from contextlib import contextmanager
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile

import git

from core.gatekeeper import GitClient


class ProposalVerificationConfig:
    def __init__(self, *, image="sifh_runtime", checks=None, policy_version="checks-v1",
                 timeout=120, cleanup_timeout=10, max_output_bytes=1024 * 1024,
                 memory="512m", cpus="1", pids_limit=128,
                 max_source_bytes=64 * 1024 * 1024, max_source_files=10000):
        from core.config import PiAgentConfig
        self.timeout = PiAgentConfig._positive(timeout, "SIFH_CHECK_TIMEOUT", 120)
        self.cleanup_timeout = PiAgentConfig._positive(cleanup_timeout, "SIFH_CHECK_CLEANUP_TIMEOUT", 10)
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
        if not isinstance(cpus, str) or not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", cpus) or float(cpus) <= 0:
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
                "max_source_bytes": self.max_source_bytes, "max_source_files": self.max_source_files}


class ProposalCheckoutClient:
    def __init__(self, gatekeeper):
        self.gatekeeper = gatekeeper

    @staticmethod
    def digest(value):
        return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False,
                                         separators=(",", ":")).encode()).hexdigest()

    def capture(self, message, changes):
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
        with tempfile.TemporaryDirectory(prefix="sifh-proposal-") as directory:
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
