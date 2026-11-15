"""Durable source-goal iteration over exact host-verified proposals."""
from dataclasses import asdict, dataclass
import copy
import os
import stat
from pathlib import PurePosixPath

from core.goal import GoalConfig, TextGoalRunner
from core.goal_store import GoalStore
from core.proposal_verification import ProposalCheckoutClient


@dataclass(frozen=True)
class SourceGoalConfig(GoalConfig):
    source_files: tuple[str, ...] = ()
    max_context_bytes: int = 65536

    def __post_init__(self):
        super().__post_init__()
        if (type(self.source_files) is not tuple or not 1 <= len(self.source_files) <= 64
                or any(not isinstance(name, str) for name in self.source_files)
                or len(set(self.source_files)) != len(self.source_files)):
            raise ValueError("Source goals require a bounded immutable host file allowlist")
        for name in self.source_files:
            if (not isinstance(name, str) or name in ("", ".") or "\\" in name or "\0" in name
                    or PurePosixPath(name).is_absolute() or ".." in PurePosixPath(name).parts
                    or any(part.lower() == ".git" for part in PurePosixPath(name).parts)
                    or PurePosixPath(name).as_posix() != name):
                raise ValueError("Source goal paths must be canonical repository paths")
        if type(self.max_context_bytes) is not int or self.max_context_bytes <= 0:
            raise ValueError("Source context byte budget must be positive")


class SourceGoalRunner(TextGoalRunner):
    def __init__(self, runner, vault, verification, config):
        if not isinstance(config, SourceGoalConfig):
            raise ValueError("Host source-goal settings are required")
        if verification.vault.db_path.resolve() != vault.db_path.resolve():
            raise ValueError("Goal verification must use the goal's vault")
        self.verification = verification
        requirements = {"source_checks": "The exact proposed files must pass every host-selected isolated source check."}
        super().__init__(runner, vault, requirements, {"source_checks": self._source_requirement}, config,
                         goal_store=GoalStore(vault))
        self.supports_source = True
        self.verifier_policy = copy.deepcopy(self._policy())
        self._policy_hash = ProposalCheckoutClient.digest(self.verifier_policy)

    @staticmethod
    def _source_requirement(summary):
        raise RuntimeError("Source verification requires asynchronous isolated checks")

    def _policy(self):
        return {"kind": "source", "verifier_id": "isolated-exact-proposal-v1",
                "requirements": self._requirements, "limits": asdict(self.config),
                "check_policy": self.verification.config.policy()}

    def _require_policy(self):
        if (ProposalCheckoutClient.digest(self._policy()) != self._policy_hash
                or ProposalCheckoutClient.digest(self.verifier_policy) != self._policy_hash):
            raise ValueError("Host goal acceptance policy changed during execution")

    def _prepare_context(self, context):
        self._require_policy()
        gatekeeper = self.verification.checkout.gatekeeper
        sources, total = {}, 0
        with gatekeeper.exclusive():
            gatekeeper._validate("Source goal context", [{"filename": name, "content": ""}
                                                          for name in self.config.source_files])
            for name in self.config.source_files:
                path = gatekeeper.root / name
                if not path.exists():
                    sources[name] = {"exists": False, "content": None}
                    continue
                descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                with os.fdopen(descriptor, "rb") as source:
                    if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                        raise ValueError("Source goal context must contain regular files")
                    data = source.read(self.config.max_context_bytes - total + 1)
                total += len(data)
                if total > self.config.max_context_bytes:
                    raise ValueError("Source goal context byte budget exceeded")
                sources[name] = {"exists": True, "content": data.decode("utf-8")}
            context["host_goal"].update(source_files=sources, base_revision=gatekeeper.get_last_commit(),
                                       verifier_policy=self.verifier_policy)
        return context

    async def _verify(self, result, session_id):
        self._require_policy()
        if (not result.success or not result.file_changes or not result.commit_message
                or any(change.filename not in self.config.source_files for change in result.file_changes)):
            return {"source_checks": False}, {"failure": "A successful proposal for allowed source files is required"}
        changes = [change.model_dump() for change in result.file_changes]
        identifier = await self.verification.verify(session_id, result.commit_message, changes)
        self._require_policy()
        record = self.verification.inspect(identifier)
        passed = record["decision"] == "ACCEPTED"
        if passed:
            self.verification.require_accepted(identifier, session_id, result.commit_message, changes)
        return {"source_checks": passed}, {
            "verification_id": identifier, "manifest_hash": ProposalCheckoutClient.digest(record["snapshot"]),
            "check_feedback": [{"exit_code": check.get("exit_code"), "decision": check.get("decision"),
                                "output_tail": check.get("output", "")[-512:], "failure": check.get("failure")}
                               for check in record["checks"][:8]]}

    def _completion(self, iteration, details):
        # Completion is deferred until Coordinator promotes the same artifacts.
        return {"iteration": iteration, "source_candidate": {
            "verification_id": details["verification_id"], "manifest_hash": details["manifest_hash"]}}

    def _progress(self, result, checks):
        return result.model_dump_json(), tuple(checks.items())

    def _feedback(self, result, checks, details):
        return {"summary": result.summary, "verification": checks, "proposal": result.model_dump(), **details}
