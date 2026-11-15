"""Host-approved immutable goal admission and runner selection."""
from copy import deepcopy
from dataclasses import asdict
import json
import os
import re

from core.goal import GoalConfig, TextGoalRunner
from core.goal_store import GoalStore
from core.proposal_verification import ProposalCheckoutClient
from core.source_goal import SourceGoalConfig, SourceGoalRunner
from core.strategy import StrategyProposal


class GoalPolicyConfig:
    def __init__(self, policies=None):
        if policies is None:
            raw = os.getenv("SIFH_GOAL_POLICIES", "{}")
            if len(raw.encode()) > 65536:
                raise ValueError("Goal policy configuration exceeds budget")
            policies = json.loads(raw, object_pairs_hook=StrategyProposal.unique_object)
        if not isinstance(policies, dict) or len(policies) > 32:
            raise ValueError("Goal policies must be a bounded host registry")
        self.policies = {}
        limits = {"max_iterations", "timeout", "max_result_bytes", "no_progress_limit"}
        for identifier, value in policies.items():
            if not isinstance(identifier, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", identifier) or not isinstance(value, dict):
                raise ValueError("Invalid host goal policy")
            kind = value.get("kind")
            allowed = {"kind", "expected"} | limits if kind == "text" else {"kind", "source_files", "max_context_bytes"} | limits
            if set(value) - allowed or kind not in ("text", "source"):
                raise ValueError("Unsupported goal policy fields or kind")
            settings = {key: item for key, item in value.items() if key in limits}
            if kind == "text":
                expected = value.get("expected")
                if not isinstance(expected, str) or not expected or len(expected.encode()) > 65536:
                    raise ValueError("A bounded expected summary is required")
                self.policies[identifier] = {"kind": kind, "expected": expected, "config": GoalConfig(**settings)}
            else:
                source_files = value.get("source_files")
                if not isinstance(source_files, list):
                    raise ValueError("Host source file allowlist is required")
                if "max_context_bytes" in value:
                    settings["max_context_bytes"] = value["max_context_bytes"]
                self.policies[identifier] = {"kind": kind, "config": SourceGoalConfig(source_files=tuple(source_files), **settings)}


class GoalAdmissionClient:
    def __init__(self, vault, config=None, *, verification=None):
        self.vault = vault
        self.config = config or GoalPolicyConfig()
        self.verification = verification
        if verification is None and any(value["kind"] == "source" for value in self.config.policies.values()):
            raise ValueError("Source goal policies require isolated proposal verification")

    def definition(self, identifier):
        value = self.config.policies.get(identifier)
        if value is None:
            raise ValueError("Unknown host goal policy")
        if value["kind"] == "text":
            return {"kind": "text", "verifier_id": "summary-exact-v1", "expected": value["expected"],
                    "requirements": {"summary": "Final summary must equal " + json.dumps(value["expected"], ensure_ascii=False)},
                    "limits": asdict(value["config"])}
        runner = SourceGoalRunner(None, self.vault, self.verification, value["config"])
        return deepcopy(runner.verifier_policy)

    def catalog(self):
        return [{"policy_id": identifier, "policy_hash": ProposalCheckoutClient.digest(definition), **definition}
                for identifier in sorted(self.config.policies) for definition in [self.definition(identifier)]]

    def submit(self, report, policy_id, *, actor):
        policy = self.definition(policy_id)
        report = deepcopy(report)
        report["context_blob"] = {"goal_request": {"policy_id": policy_id, "policy_hash": ProposalCheckoutClient.digest(policy)}}
        return self.vault.create_issue(report, actor=actor, goal_policy={"policy_id": policy_id, "policy": policy})

    def for_issue(self, issue_id):
        with self.vault.database.connect() as connection:
            row = connection.execute("SELECT * FROM issue_goal_policies WHERE issue_id = ?", (issue_id,)).fetchone()
        if row is None:
            return None
        policy = json.loads(row["policy"], object_pairs_hook=StrategyProposal.unique_object)
        if (ProposalCheckoutClient.digest(policy) != row["policy_hash"]
                or ProposalCheckoutClient.digest(self.definition(row["policy_id"])) != row["policy_hash"]):
            raise ValueError("Host goal policy changed after admission; submit a new goal")
        return policy


class GoalDispatchRunner:
    def __init__(self, runner, admission):
        self.runner, self.admission = runner, admission

    async def __call__(self, issue, session_id, strategy):
        policy = self.admission.for_issue(issue["issue_id"])
        if policy is None:
            return await self.runner(issue, session_id, strategy)
        if policy["kind"] == "text":
            expected = policy["expected"]
            runner = TextGoalRunner(self.runner, self.admission.vault, policy["requirements"],
                {"summary": lambda summary: summary == expected}, GoalConfig(**policy["limits"]),
                goal_store=GoalStore(self.admission.vault), verifier_policy=policy)
        else:
            limits = dict(policy["limits"])
            limits["source_files"] = tuple(limits["source_files"])
            runner = SourceGoalRunner(self.runner, self.admission.vault, self.admission.verification, SourceGoalConfig(**limits))
        return await runner(issue, session_id, strategy)
