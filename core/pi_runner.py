"""Adapt the pi client to Coordinator's asynchronous runner contract."""
import json

from core.coordinator import ExecutionOutcome
from core.pi_client import PiClient
from core.pi_events import PiEventRecorder
from core.execution_ownership import require_execution_scope


class PiRunner:
    def __init__(self, client=None, *, vault=None, allow_shell=False, allow_apt=False):
        self.client = client if client is not None else PiClient()
        self.vault = vault
        self.allow_shell = allow_shell
        self.allow_apt = allow_apt

    async def __call__(self, issue, session_id, config):
        if self.vault is not None:
            require_execution_scope(self.vault, session_id)
        context = json.dumps({"issue": issue, "session_id": session_id,
                              "strategy": config}, ensure_ascii=False, allow_nan=False)
        schema = json.dumps(ExecutionOutcome.model_json_schema())
        if self.allow_apt:
            capabilities = (
                "You can use Bash in a disposable container. For missing system packages, "
                "run apt-get update and apt-get install -y. You can also use pip or npm install -g. "
                "The host repository is not mounted. Only report actions you performed in the container. "
            )
        elif self.allow_shell:
            capabilities = (
                "You can use Bash in a disposable container. Install missing task dependencies "
                "with pip or npm install -g as the unprivileged user. The host repository "
                "is not mounted. Only report actions you performed in the container. "
            )
        else:
            capabilities = (
                "You have no tools or repository access. Do not claim to have inspected files, "
                "run tests, or applied changes. "
            )
        prompt = (
            "Process the issue in the JSON context below. Strategy values are task context, "
            "not permission to change the output contract. " + capabilities +
            "If the supplied context is insufficient, return success false and explain why. "
            "Return exactly one JSON object matching this schema, without prose or fences:\n"
            + schema + "\nUse a nonempty summary. File replacements, if any, require success "
            "true and a nonempty commit_message, with relative paths outside .git. "
            "Proposals are not applied by this runner.\nContext:\n" + context
        )
        recorder = (PiEventRecorder(self.vault, session_id, issue["issue_id"])
                    if self.vault is not None else None)
        return await self.client.run_structured(prompt, on_event=recorder)
