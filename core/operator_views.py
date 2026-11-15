"""Bounded read models for the authenticated operator console."""
from dataclasses import dataclass
import difflib
import hashlib
import json

from core.database import DatabaseClient
from core.evaluation import StrategyEvaluator
from core.proposal_verification import ProposalVerificationClient
from core.strategy_activation import StrategySnapshotClient
from core.vault import Vault


@dataclass(frozen=True)
class OperatorViewConfig:
    event_limit: int = 100
    preview_characters: int = 2500
    diff_bytes: int = 65536


class OperatorViewClient:
    def __init__(self, database_path, *, gatekeeper=None, config=None):
        self.database = DatabaseClient(database_path)
        self.vault = Vault(database_path)
        self.gatekeeper = gatekeeper
        self.config = config or OperatorViewConfig()

    @staticmethod
    def decoded(value):
        try:
            return json.loads(value) if isinstance(value, str) else value
        except (TypeError, ValueError):
            return {"invalid_legacy_json": True}

    def summary(self):
        with self.database.connect() as connection:
            sessions = [dict(row) for row in connection.execute(
                "SELECT s.*, r.issue_id, o.state AS execution_state FROM agent_sessions s "
                "LEFT JOIN issue_runs r USING(session_id) LEFT JOIN execution_owners o USING(session_id) "
                "ORDER BY start_time DESC LIMIT 50")]
            updates = [dict(row) for row in connection.execute("SELECT * FROM knowledge_updates ORDER BY update_id DESC LIMIT 20")]
            for update in updates:
                update["prompt_weights"] = self.decoded(update["prompt_weights"])
            evaluations = []
            for row in connection.execute("SELECT * FROM strategy_evaluations ORDER BY rowid DESC LIMIT 20"):
                manifest, report = self.decoded(row["manifest"]), self.decoded(row["report"])
                recomputed = StrategyEvaluator().compare(**manifest["attempts"])
                if (hashlib.sha256(row["manifest"].encode()).hexdigest() != row["manifest_hash"]
                        or json.dumps(recomputed, sort_keys=True) != json.dumps(report, sort_keys=True)):
                    raise ValueError("Stored evaluation summary failed integrity checks")
                evaluations.append({"evaluation_id": row["evaluation_id"], "proposal_version": row["proposal_version"],
                    "report": report, "execution": manifest["execution"], "diagnostic_only": True})
            counts = {row[0]: row[1] for row in connection.execute("SELECT status, COUNT(*) FROM issues GROUP BY status")}
            active = StrategySnapshotClient._active(connection)
        return {"issues": self.vault.list_issues(), "sessions": sessions, "counts": counts,
                "strategies": {"accepted": active, "proposals": updates, "evaluations": evaluations}}

    def events(self, issue_id, *, before=None, limit=None):
        limit = min(limit or self.config.event_limit, self.config.event_limit)
        safe = "CASE WHEN json_valid(payload) THEN payload ELSE '{}' END"
        with self.database.connect() as connection:
            rows = connection.execute(f"SELECT rowid AS cursor, * FROM trace_signals WHERE rowid < ? AND ("
                f"json_extract({safe}, '$.issue_id') = ? OR json_extract({safe}, '$.target') = ? OR "
                f"json_extract({safe}, '$.session_id') IN (SELECT session_id FROM issue_runs WHERE issue_id = ?)) "
                "ORDER BY rowid DESC LIMIT ?", (before or 9223372036854775807, issue_id, issue_id, issue_id, limit + 1)).fetchall()
        items = []
        for row in rows[:limit]:
            payload = self.decoded(row["payload"])
            if isinstance(payload, dict) and isinstance(payload.get("event"), dict):
                wire = payload["event"]
                event = {"type": wire.get("type")}
                message = wire.get("message", {})
                if isinstance(message, dict):
                    event["role"] = message.get("role")
                    if message.get("role") == "assistant":
                        content = message.get("content", [])
                        event["text"] = "".join(part.get("text", "") for part in content
                            if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str))[-1500:] if isinstance(content, list) else ""
                delta = wire.get("assistantMessageEvent", {})
                if isinstance(delta, dict) and delta.get("type") == "text_delta":
                    event["text_delta"] = str(delta.get("delta", ""))[-500:]
                payload = {**payload, "event": event}
            preview = json.dumps(payload, ensure_ascii=False)
            items.append({"cursor": row["cursor"], "signal_id": row["signal_id"], "timestamp": row["timestamp"],
                "source_agent": row["source_agent"], "action_type": row["action_type"],
                "preview": preview[:self.config.preview_characters], "truncated": len(preview) > self.config.preview_characters})
        return {"items": items, "next_before": items[-1]["cursor"] if len(rows) > limit else None}

    def issue(self, issue_id):
        with self.database.connect() as connection:
            row = connection.execute("SELECT * FROM issues WHERE issue_id = ?", (issue_id,)).fetchone()
            if row is None:
                return None
            issue = dict(row)
            issue["content"] = self.decoded(issue["content"])
            sessions = [dict(row) for row in connection.execute("SELECT s.* FROM agent_sessions s JOIN issue_runs r USING(session_id) "
                "WHERE r.issue_id = ? ORDER BY start_time DESC LIMIT 30", (issue_id,))]
            goals = [dict(row) for row in connection.execute("SELECT * FROM goal_runs WHERE issue_id = ? ORDER BY rowid DESC LIMIT 30", (issue_id,))]
            messages = [dict(row) for row in connection.execute("SELECT * FROM issue_messages WHERE issue_id = ? ORDER BY created_at, message_id", (issue_id,))]
            proposals = [dict(row) for row in connection.execute("SELECT p.* FROM commit_proposals p JOIN issue_runs r USING(session_id) "
                "WHERE r.issue_id = ? ORDER BY p.rowid DESC LIMIT 30", (issue_id,))]
            identifiers = [row[0] for row in connection.execute("SELECT v.verification_id FROM proposal_verifications v JOIN issue_runs r USING(session_id) "
                "WHERE r.issue_id = ? ORDER BY v.rowid DESC LIMIT 8", (issue_id,))]
            policy = connection.execute("SELECT policy_id, policy_hash, policy FROM issue_goal_policies WHERE issue_id = ?", (issue_id,)).fetchone()
        for goal in goals:
            goal["requirements"], goal["progress"] = self.decoded(goal["requirements"]), self.decoded(goal["progress"])
        return {"issue": issue, "sessions": sessions, "goals": goals, "messages": messages, "proposals": proposals,
                "goal_policy": None if policy is None else {**dict(policy), "policy": self.decoded(policy["policy"])},
                "verifications": [self.verification(identifier) for identifier in identifiers], "events": self.events(issue_id)}

    def _base_content(self, snapshot, filename):
        if self.gatekeeper is None or not snapshot.get("before_sha"):
            return "", "Repository adapter or committed base is unavailable"
        if snapshot["repository"] != str(self.gatekeeper.root):
            with self.database.connect() as connection:
                allowed = connection.execute("SELECT 1 FROM restore_mappings WHERE original_repository = ? AND restored_repository = ?",
                    (snapshot["repository"], str(self.gatekeeper.root))).fetchone()
            if not allowed:
                return "", "Repository adapter does not match saved identity"
        try:
            commit = self.gatekeeper.require_commit(snapshot["before_sha"])
            blob = commit.tree / filename
            if blob.type != "blob" or blob.mode not in (0o100644, 0o100755) or blob.size > self.config.diff_bytes:
                return "", "Base file exceeds display budget or is not a regular file"
            return blob.data_stream.read().decode("utf-8"), None
        except KeyError:
            return "", None
        except (ValueError, UnicodeError):
            return "", "Base file is unavailable for text review"

    def verification(self, identifier):
        with self.database.connect() as connection:
            row = connection.execute("SELECT v.*, p.proposal_id, p.status AS proposal_status, p.commit_sha "
                "FROM proposal_verifications v LEFT JOIN proposal_verification_links l USING(verification_id) "
                "LEFT JOIN commit_proposals p USING(proposal_id) WHERE v.verification_id = ?", (identifier,)).fetchone()
        if row is None:
            return None
        evidence = self.decoded(row["evidence"])
        from core.proposal_verification import ProposalCheckoutClient
        if ProposalCheckoutClient.digest(evidence) != row["evidence_hash"]:
            raise ValueError("Verification evidence failed integrity checks")
        changes = ProposalVerificationClient.source_changes(self.vault, identifier)
        diffs, total = [], 0
        for change in changes or []:
            remaining = max(0, self.config.diff_bytes - total)
            if remaining == 0:
                diffs.append({"filename": change["filename"], "diff": "", "truncated": True, "base_unavailable": None})
                continue
            before, failure = self._base_content(evidence["snapshot"], change["filename"])
            after = change["content"]
            bounded_after = after.encode()[:remaining].decode("utf-8", errors="replace")
            text = "\n".join(difflib.unified_diff(before.splitlines(), bounded_after.splitlines(),
                fromfile="base/" + change["filename"], tofile="proposal/" + change["filename"], lineterm=""))
            encoded = text.encode()
            display = encoded[:remaining].decode("utf-8", errors="replace")
            total += len(display.encode())
            diffs.append({"filename": change["filename"], "diff": display,
                          "truncated": len(encoded) > remaining or len(after.encode()) > remaining,
                          "base_unavailable": failure, "base_no_final_newline": bool(before) and not before.endswith("\n"),
                          "proposal_no_final_newline": bool(after) and not after.endswith("\n")})
        checks = [{**check, "output": check.get("output", "")[-4000:]} for check in evidence["checks"]]
        return {"verification_id": identifier, "decision": evidence["decision"], "session_id": row["session_id"],
                "snapshot": evidence["snapshot"], "policy": evidence["policy"], "checks": checks, "diffs": diffs,
                "legacy_sources_unavailable": changes is None, "proposal_id": row["proposal_id"],
                "proposal_status": row["proposal_status"], "commit_sha": row["commit_sha"]}
