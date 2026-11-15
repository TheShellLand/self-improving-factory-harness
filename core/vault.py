"""Transactional issue, session, and telemetry operations."""
import json
import time
from uuid import uuid4

from core.database import DatabaseClient
from core.signals import SignalPulse


class Vault:
    def __init__(self, database_path):
        self.database = DatabaseClient(database_path)
        self.db_path = self.database.config.database_path

    @staticmethod
    def _record(connection, pulse):
        # Round-trip validation also checks in-place changes to mutable payloads.
        pulse = SignalPulse.model_validate_json(pulse.to_json())
        metadata = {**pulse.metadata, "viewport": pulse.viewport.model_dump(),
                    "visual_state": pulse.visual_state}
        connection.execute(
            "INSERT INTO trace_signals VALUES (?, ?, ?, ?, ?, ?)",
            (pulse.signal_id, pulse.timestamp, pulse.source_agent, pulse.action_type,
             json.dumps(pulse.payload, allow_nan=False), json.dumps(metadata, allow_nan=False)))

    def record(self, pulse):
        with self.database.connect() as connection:
            self._record(connection, pulse)

    def create_issue(self, report, *, actor=None, goal_policy=None):
        issue_id = str(uuid4())
        pulse = SignalPulse(source_agent="bridge", payload={"issue_id": issue_id, **report},
                            viewport=report.get("client_viewport") or {})
        if actor is not None:
            pulse.payload.update(actor=actor, operation="issue.submit", outcome="ALLOWED")
        with self.database.connect() as connection:
            connection.execute(
                "INSERT INTO issues VALUES (?, ?, ?, 'OPEN', ?, ?)",
                (issue_id, report["title"], json.dumps(report, allow_nan=False),
                 report.get("priority", 10.0), json.dumps(report.get("client_viewport", {}))))
            if goal_policy is not None:
                from core.proposal_verification import ProposalCheckoutClient
                policy_hash = ProposalCheckoutClient.digest(goal_policy["policy"])
                connection.execute("INSERT INTO issue_goal_policies VALUES (?, ?, ?, ?)",
                    (issue_id, goal_policy["policy_id"], json.dumps(goal_policy["policy"], allow_nan=False), policy_hash))
                pulse.payload["admitted_goal"] = {"policy_id": goal_policy["policy_id"], "policy_hash": policy_hash}
            self._record(connection, pulse)
        return issue_id

    def list_issues(self):
        with self.database.connect() as connection:
            return [dict(row) for row in connection.execute(
                "SELECT * FROM issues ORDER BY priority_score DESC, issue_id LIMIT 100")]

    def vote(self, issue_id, delta, *, actor=None):
        if delta not in (-1, 1):
            raise ValueError("Votes must be +1 or -1")
        with self.database.connect() as connection:
            cursor = connection.execute(
                "UPDATE issues SET priority_score = priority_score + ? "
                "WHERE issue_id = ? AND status IN ('OPEN', 'WAITING')", (delta, issue_id))
            if not cursor.rowcount:
                raise ValueError("Issue is missing or no longer queued")
            payload = {"issue_id": issue_id, "vote": delta}
            if actor is not None:
                payload.update(actor=actor, operation="issue.vote", outcome="ALLOWED")
            self._record(connection, SignalPulse(source_agent="bridge", payload=payload))

    def append_message(self, issue_id, body, *, actor):
        if not isinstance(body, str) or not body.strip() or len(body.encode()) > 65536 or not actor:
            raise ValueError("A bounded message and authenticated operator are required")
        identifier = str(uuid4())
        with self.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if not connection.execute("SELECT 1 FROM issues WHERE issue_id = ? AND status IN ('OPEN', 'WAITING')", (issue_id,)).fetchone():
                raise ValueError("Messages can be added to queued tasks; submit a new follow-up once execution starts")
            used = connection.execute("SELECT COUNT(*), COALESCE(SUM(length(CAST(body AS BLOB))), 0) FROM issue_messages WHERE issue_id = ?", (issue_id,)).fetchone()
            if used[0] >= 20 or used[1] + len(body.encode()) > 65536:
                raise ValueError("Queued conversation budget exceeded; submit a separate task")
            connection.execute("INSERT INTO issue_messages VALUES (?, ?, ?, ?, ?)", (identifier, issue_id, actor, body, time.time()))
            self._record(connection, SignalPulse(source_agent="bridge", action_type="INPUT",
                payload={"issue_id": issue_id, "message_id": identifier, "message": body, "actor": actor,
                         "operation": "issue.message", "outcome": "ALLOWED"}))
        return identifier

    def claim_next(self, *, scheduler_owner=None, ownership_version=None):
        """Claim one issue across all workers; leave interrupted runs visible."""
        with self.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            scheduler = connection.execute("SELECT * FROM scheduler_state WHERE singleton = 1").fetchone()
            if scheduler is not None:
                if (scheduler_owner != scheduler["owner_id"] or ownership_version != scheduler["ownership_version"]
                        or not scheduler["owner_active"] or scheduler["mode"] != "ENABLED"
                        or scheduler["shutdown_requested"]):
                    return None
            elif scheduler_owner is not None or ownership_version is not None:
                return None
            if connection.execute("SELECT 1 FROM agent_sessions WHERE status = 'RUNNING'").fetchone():
                return None
            if connection.execute("SELECT 1 FROM docker_rpc_runs WHERE phase != 'STOPPED'").fetchone():
                return None
            if connection.execute("SELECT 1 FROM docker_rpc_attempts WHERE phase != 'STOPPED'").fetchone():
                return None
            if connection.execute("SELECT 1 FROM execution_owners WHERE state != 'STOPPED'").fetchone():
                return None
            if connection.execute("SELECT 1 FROM check_runs WHERE phase != 'STOPPED'").fetchone():
                return None
            if connection.execute("SELECT 1 FROM commit_proposals WHERE status = 'PREPARED'").fetchone():
                return None
            from core.strategy_activation import StrategySnapshotClient
            strategy = StrategySnapshotClient._active(connection)
            selected = scheduler["selected_issue"] if scheduler is not None else None
            row = connection.execute(
                "SELECT * FROM issues WHERE status IN ('OPEN', 'WAITING') AND (? IS NULL OR issue_id = ?) "
                "ORDER BY priority_score DESC, issue_id LIMIT 1", (selected, selected)).fetchone()
            if row is None:
                return None
            session_id = str(uuid4())
            connection.execute("UPDATE issues SET status = 'IN PROGRESS' WHERE issue_id = ?", (row["issue_id"],))
            connection.execute(
                "INSERT INTO agent_sessions (session_id, start_time, status) VALUES (?, ?, 'RUNNING')",
                (session_id, time.time()))
            connection.execute("INSERT INTO issue_runs VALUES (?, ?)", (session_id, row["issue_id"]))
            if scheduler is not None:
                connection.execute("UPDATE scheduler_state SET selected_issue = NULL, revision = revision + 1 WHERE singleton = 1")
            if strategy is not None:
                connection.execute("INSERT INTO session_strategies VALUES (?, ?)",
                                   (session_id, strategy["version"]))
            self._record(connection, SignalPulse(action_type="ACTION_START", payload={
                "issue_id": row["issue_id"], "session_id": session_id,
                "scheduler_owner": scheduler_owner, "ownership_version": ownership_version}))
            issue = dict(row)
            messages = [dict(message) for message in connection.execute(
                "SELECT actor, body, created_at FROM issue_messages WHERE issue_id = ? ORDER BY created_at, message_id", (row["issue_id"],))]
            if messages:
                issue["operator_messages"] = messages
            return issue, session_id

    def session_strategy(self, session_id):
        from core.strategy_activation import StrategySnapshotClient
        from core.strategy import StrategyProposal
        with self.database.connect() as connection:
            row = connection.execute("SELECT s.snapshot, s.snapshot_hash FROM session_strategies c "
                "JOIN strategy_snapshots s USING(version) WHERE c.session_id = ?", (session_id,)).fetchone()
        if row is None:
            return None
        snapshot = json.loads(row[0], object_pairs_hook=StrategyProposal.unique_object)
        if StrategySnapshotClient.digest(StrategySnapshotClient.encoded(snapshot)) != row[1]:
            raise ValueError("Captured strategy snapshot is corrupt")
        return snapshot

    def finish(self, session_id, success, summary):
        with self.database.connect() as connection:
            cursor = connection.execute(
                "UPDATE agent_sessions SET status = ?, end_time = ?, success = ?, execution_summary = ? "
                "WHERE session_id = ? AND status = 'RUNNING'",
                ("COMPLETED" if success else "FAILED", time.time(), success, summary, session_id))
            if not cursor.rowcount:
                raise ValueError("Session is missing or already finished")
            connection.execute(
                "UPDATE issues SET status = ? WHERE issue_id = "
                "(SELECT issue_id FROM issue_runs WHERE session_id = ?)",
                ("CLOSED" if success else "FAILED", session_id))
            self._record(connection, SignalPulse(action_type="RESULT", payload={
                "session_id": session_id, "success": success, "summary": summary}))
