"""Explicit recovery for a quiescent worker and exclusively owned repository.

The host supplies execution_stopped(session_id), which must confirm that both
the parent task and any child execution are stopped. Missing or uncertain probes
fail closed. Operator identity must come from the host's authentication boundary.
"""
import json
import time
from contextlib import ExitStack, nullcontext

from core.database import DatabaseClient
from core.signals import SignalPulse
from core.vault import Vault


class RecoveryService:
    def __init__(self, database_path, *, execution_stopped=None, gatekeeper=None):
        self.database = DatabaseClient(database_path)
        self.db_path = self.database.config.database_path
        self.execution_stopped = execution_stopped
        self.gatekeeper = gatekeeper

    def pending(self):
        with self.database.connect() as connection:
            return {
                "sessions": [dict(row) for row in connection.execute(
                    "SELECT * FROM agent_sessions WHERE status = 'RUNNING' ORDER BY start_time")],
                "proposals": [dict(row) for row in connection.execute(
                    "SELECT * FROM commit_proposals WHERE status = 'PREPARED' ORDER BY proposal_id")],
            }

    def _authorize_recovery(self, session_id, actor, reason):
        if not isinstance(actor, str) or not actor.strip() or not isinstance(reason, str) or not reason.strip():
            raise ValueError("Recovery requires an operator and a reason")
        if self.execution_stopped is None or self.execution_stopped(session_id) is not True:
            raise RuntimeError("Host has not confirmed that execution is stopped")

    def _guard(self, session_id, actor, reason):
        guard = getattr(self.execution_stopped, "guard", None)
        return guard(session_id, actor, reason) if guard else nullcontext()

    def _finalize_stop(self, connection, session_id):
        finalize = getattr(self.execution_stopped, "finalize", None)
        if finalize:
            finalize(connection, session_id)

    @staticmethod
    def _audit(connection, session_id, actor, reason, operation, **details):
        Vault._record(connection, SignalPulse(source_agent="recovery", action_type="RESULT", payload={
            "session_id": session_id, "actor": actor, "reason": reason,
            "operation": operation, **details}))

    def resolve_proposal(self, proposal_id, *, actor, reason, commit_sha=None):
        if self.gatekeeper is None:
            raise RuntimeError("Recovery requires a configured gatekeeper")
        with self.gatekeeper.exclusive():
            with self.database.connect() as connection:
                row = connection.execute("SELECT session_id FROM commit_proposals WHERE proposal_id = ?", (proposal_id,)).fetchone()
            if row is None:
                raise ValueError("Proposal is missing or already resolved")
            with self._guard(row[0], actor, reason):
                return self._resolve_proposal_exclusive(proposal_id, actor=actor, reason=reason, commit_sha=commit_sha)

    def _resolve_proposal_exclusive(self, proposal_id, *, actor, reason, commit_sha=None):
        """Resolve PREPARED only with saved evidence and a matching clean Git state."""
        if self.gatekeeper is None:
            raise RuntimeError("Recovery requires a configured gatekeeper")
        with self.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT * FROM commit_proposals WHERE proposal_id = ? AND status = 'PREPARED'",
                                     (proposal_id,)).fetchone()
            if row is None:
                raise ValueError("Proposal is missing or already resolved")
            self._authorize_recovery(row["session_id"], actor, reason)
            evidence = connection.execute("SELECT snapshot FROM proposal_evidence WHERE proposal_id = ?",
                                          (proposal_id,)).fetchone()
            if evidence is None:
                raise ValueError("Legacy proposal has no recovery evidence; manual investigation required")
            snapshot = json.loads(evidence[0])
            verification_id = snapshot.get("verification_id")
            if verification_id is not None:
                from core.proposal_verification import ProposalCheckoutClient
                linked = connection.execute("SELECT v.* FROM proposal_verification_links l "
                    "JOIN proposal_verifications v USING(verification_id) WHERE l.proposal_id = ?",
                    (proposal_id,)).fetchone()
                if linked is None or linked["verification_id"] != verification_id:
                    raise ValueError("Verified proposal linkage is missing or mismatched")
                accepted = json.loads(linked["evidence"])
                expected = {key: value for key, value in snapshot.items() if key != "verification_id"}
                if (ProposalCheckoutClient.digest(accepted) != linked["evidence_hash"]
                        or ProposalCheckoutClient.digest(expected) != linked["manifest_hash"]
                        or accepted["snapshot"] != expected or accepted["session_id"] != row["session_id"]
                        or accepted["decision"] != "ACCEPTED"):
                    raise ValueError("Verified proposal evidence does not match recovery")
            inspected_snapshot = dict(snapshot)
            mapping_id = None
            if snapshot["repository"] != str(self.gatekeeper.root):
                mapping = connection.execute("SELECT mapping_id FROM restore_mappings WHERE original_repository = ? "
                    "AND restored_repository = ?", (snapshot["repository"], str(self.gatekeeper.root))).fetchall()
                if len(mapping) != 1:
                    raise ValueError("Recovery requires an explicit audited restore mapping")
                mapping_id = mapping[0][0]
                inspected_snapshot["repository"] = str(self.gatekeeper.root)
            self.gatekeeper.verify_recovery(inspected_snapshot, commit_sha)
            status = "APPLIED" if commit_sha else "FAILED"
            connection.execute("UPDATE commit_proposals SET status = ?, commit_sha = ?, error = ? WHERE proposal_id = ?",
                               (status, commit_sha, None if commit_sha else reason, proposal_id))
            self._audit(connection, row["session_id"], actor, reason, "resolve_proposal",
                        proposal_id=proposal_id, status=status, commit_sha=commit_sha, restore_mapping_id=mapping_id)
            self._finalize_stop(connection, row["session_id"])

    def fail_session(self, session_id, *, actor, reason):
        """Release a stopped session, keeping its issue FAILED until explicitly retried."""
        with self._guard(session_id, actor, reason):
            return self._fail_session(session_id, actor=actor, reason=reason)

    def _fail_session(self, session_id, *, actor, reason):
        with self.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT s.status, r.issue_id FROM agent_sessions s JOIN issue_runs r USING(session_id) "
                "WHERE session_id = ?", (session_id,)).fetchone()
            if row is None or row["status"] != "RUNNING":
                raise ValueError("Session is missing or no longer running")
            self._authorize_recovery(session_id, actor, reason)
            if connection.execute("SELECT 1 FROM commit_proposals WHERE session_id = ? AND status = 'PREPARED'",
                                  (session_id,)).fetchone():
                raise ValueError("Resolve the session's Git proposals before releasing it")
            connection.execute("UPDATE agent_sessions SET status = 'FAILED', end_time = ?, success = 0, "
                               "execution_summary = ? WHERE session_id = ?", (time.time(), reason, session_id))
            connection.execute("UPDATE issues SET status = 'FAILED' WHERE issue_id = ?", (row["issue_id"],))
            self._audit(connection, session_id, actor, reason, "fail_session", issue_id=row["issue_id"])
            self._finalize_stop(connection, session_id)

    def retry_issue(self, issue_id, *, actor, reason):
        """Requeue a failed issue only when none of its attempts applied source changes."""
        with self.database.connect() as connection:
            sessions = [row[0] for row in connection.execute(
                "SELECT session_id FROM issue_runs WHERE issue_id = ? ORDER BY session_id", (issue_id,))]
        with ExitStack() as stack:
            for session_id in sessions:
                stack.enter_context(self._guard(session_id, actor, reason))
            return self._retry_issue(issue_id, actor=actor, reason=reason)

    def _retry_issue(self, issue_id, *, actor, reason):
        with self.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            issue = connection.execute("SELECT status FROM issues WHERE issue_id = ?", (issue_id,)).fetchone()
            if issue is None or issue["status"] != "FAILED":
                raise ValueError("Only failed issues can be retried")
            attempts = connection.execute("SELECT s.* FROM agent_sessions s JOIN issue_runs r USING(session_id) "
                                          "WHERE r.issue_id = ?", (issue_id,)).fetchall()
            if not attempts:
                raise ValueError("Issue has no execution history to verify")
            for attempt in attempts:
                self._authorize_recovery(attempt["session_id"], actor, reason)
                if attempt["status"] == "RUNNING":
                    raise ValueError("An attempt is still running")
            if connection.execute(
                    "SELECT 1 FROM commit_proposals p JOIN issue_runs r USING(session_id) "
                    "WHERE r.issue_id = ? AND p.status IN ('PREPARED', 'APPLIED')", (issue_id,)).fetchone():
                raise ValueError("Issue has applied or unresolved Git changes; create a follow-up issue")
            connection.execute("UPDATE issues SET status = 'WAITING' WHERE issue_id = ?", (issue_id,))
            self._audit(connection, attempts[-1]["session_id"], actor, reason, "retry_issue", issue_id=issue_id)
            for attempt in attempts:
                self._finalize_stop(connection, attempt["session_id"])
