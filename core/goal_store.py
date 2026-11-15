"""Durable admission and versioned observations for host-owned goals."""
import json
from uuid import uuid4

from core.signals import SignalPulse


class GoalStore:
    def __init__(self, vault):
        self.vault = vault

    def begin(self, session_id, issue_id, requirements, *, policy=None):
        encoded = json.dumps(requirements, allow_nan=False)
        goal_id = str(uuid4())
        with self.vault.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if not connection.execute(
                "SELECT 1 FROM issue_runs r JOIN agent_sessions s USING(session_id) "
                "WHERE r.session_id = ? AND r.issue_id = ? AND s.status = 'RUNNING'",
                (session_id, issue_id)).fetchone():
                raise ValueError("Goal requires its active issue claim")
            if connection.execute("SELECT 1 FROM goal_runs WHERE session_id = ?",
                                  (session_id,)).fetchone():
                raise ValueError("Goal already started; automatic continuation is forbidden")
            connection.execute("INSERT INTO goal_runs VALUES (?, ?, ?, ?, 1, 'RUNNING', '{}')",
                               (session_id, goal_id, issue_id, encoded))
            if policy is not None:
                from core.proposal_verification import ProposalCheckoutClient
                connection.execute("INSERT INTO goal_acceptance VALUES (?, ?, ?)",
                    (session_id, json.dumps(policy, sort_keys=True, allow_nan=False), ProposalCheckoutClient.digest(policy)))
            self.vault._record(connection, SignalPulse(source_agent="goal", action_type="OBSERVATION",
                payload={"session_id": session_id, "issue_id": issue_id, "goal_id": goal_id,
                         "goal_version": 1, "requirements": requirements, "verifier_policy": policy}))
        return goal_id, 1

    def append(self, session_id, goal_id, version, payload):
        encoded = json.dumps(payload, allow_nan=False)
        status = ("VERIFIED" if payload.get("goal_stop") == "verified" else
                  "INCOMPLETE" if "goal_stop" in payload else "RUNNING")
        with self.vault.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT issue_id FROM goal_runs WHERE session_id = ? "
                                     "AND goal_id = ? AND version = ? AND status = 'RUNNING'",
                                     (session_id, goal_id, version)).fetchone()
            if row is None:
                raise ValueError("Stale or terminal goal state")
            if not connection.execute("SELECT 1 FROM agent_sessions WHERE session_id = ? "
                                      "AND status = 'RUNNING'", (session_id,)).fetchone():
                raise ValueError("Goal session is no longer running")
            connection.execute("UPDATE goal_runs SET version = ?, status = ?, progress = ? "
                               "WHERE session_id = ?", (version + 1, status, encoded, session_id))
            self.vault._record(connection, SignalPulse(source_agent="goal", action_type="OBSERVATION",
                payload={**payload, "session_id": session_id, "issue_id": row["issue_id"],
                         "goal_id": goal_id, "goal_version": version + 1}))
        return version + 1

    def inspect(self, session_id):
        with self.vault.database.connect() as connection:
            row = connection.execute("SELECT * FROM goal_runs WHERE session_id = ?",
                                     (session_id,)).fetchone()
        if row is None:
            return None
        result = dict(row)
        for key in ("requirements", "progress"):
            result[key] = json.loads(result[key])
        return result

    def complete_source(self, session_id, verification_id, commit_sha):
        """Only the coordinator can finalize a candidate after exact promotion."""
        with self.vault.database.connect() as connection:
            row = connection.execute("SELECT * FROM goal_runs WHERE session_id = ? AND status = 'RUNNING'",
                                     (session_id,)).fetchone()
            if row is None:
                return
            progress = json.loads(row["progress"])
            candidate = progress.get("source_candidate")
            if candidate is None:
                return
            final = connection.execute("SELECT v.manifest_hash FROM proposal_verifications v "
                "JOIN proposal_verification_links l USING(verification_id) JOIN commit_proposals p USING(proposal_id) "
                "WHERE v.verification_id = ? AND v.session_id = ? AND p.session_id = ? "
                "AND p.status = 'APPLIED' AND p.commit_sha = ?", (verification_id, session_id, session_id, commit_sha)).fetchone()
            first = connection.execute("SELECT manifest_hash FROM proposal_verifications WHERE verification_id = ? AND session_id = ?",
                                       (candidate["verification_id"], session_id)).fetchone()
            if final is None or first is None or final[0] != first[0] or final[0] != candidate["manifest_hash"]:
                raise ValueError("Final source artifacts differ from the verified goal candidate")
        self.append(session_id, row["goal_id"], row["version"],
                    {"goal_stop": "verified", "commit_sha": commit_sha, "verification_id": verification_id,
                     "source_candidate": candidate, "iteration": progress.get("iteration")})
