"""Audit the intent and outcome of a gatekeeper operation.

Git and SQLite do not share a transaction. A PREPARED record left by a crash
must be reconciled against Git before retrying the operation.
"""
from uuid import uuid4
from copy import deepcopy
import json
from core.database import DatabaseClient
from core.signals import SignalPulse
from core.vault import Vault


class CommitService:
    def __init__(self, database_path, gatekeeper, *, verification=None, allow_unverified=False):
        self.database = DatabaseClient(database_path)
        self.db_path = self.database.config.database_path
        self.gatekeeper = gatekeeper
        self.verification = verification
        if type(allow_unverified) is not bool or (allow_unverified and verification is not None):
            raise ValueError("Choose verified promotion or explicit legacy test mode")
        self.allow_unverified = allow_unverified
        if verification is not None:
            if (verification.checkout.gatekeeper is not gatekeeper or
                    verification.vault.database.config.database_path.resolve() != self.db_path.resolve()):
                raise ValueError("Verification must use the same gatekeeper instance and vault")

    async def verify(self, session_id, message, file_changes):
        if self.verification is None:
            if self.allow_unverified:
                return None
            raise RuntimeError("Code proposals require configured isolated verification")
        return await self.verification.verify(session_id, message, file_changes)

    def apply(self, session_id, message, file_changes, *, verification_id=None):
        file_changes = deepcopy(file_changes)
        with self.gatekeeper.exclusive():
            return self._apply_exclusive(session_id, message, file_changes, verification_id)

    def _apply_exclusive(self, session_id, message, file_changes, verification_id):
        if self.verification is not None:
            if verification_id is None:
                raise ValueError("Code promotion requires accepted verification")
            self.verification.require_accepted(verification_id, session_id, message, file_changes)
        elif not self.allow_unverified or verification_id is not None:
            raise RuntimeError("Code proposals require configured isolated verification")
        proposal_id = str(uuid4())
        with self.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if not connection.execute(
                    "SELECT 1 FROM agent_sessions WHERE session_id = ? AND status = 'RUNNING'",
                    (session_id,)).fetchone():
                raise ValueError("A running session is required for a code proposal")
            if connection.execute("SELECT 1 FROM commit_proposals WHERE status = 'PREPARED'").fetchone():
                raise RuntimeError("An unresolved Git proposal requires reconciliation")
            connection.execute("INSERT INTO commit_proposals VALUES (?, ?, 'PREPARED', NULL, NULL)",
                               (proposal_id, session_id))
            snapshot = self.gatekeeper.proposal_snapshot(message, file_changes)
            if verification_id is not None:
                snapshot["verification_id"] = verification_id
                connection.execute("INSERT INTO proposal_verification_links VALUES (?, ?)",
                                   (proposal_id, verification_id))
            connection.execute("INSERT INTO proposal_evidence VALUES (?, ?)",
                               (proposal_id, json.dumps(snapshot, allow_nan=False)))
            Vault._record(connection, SignalPulse(source_agent="gatekeeper", action_type="ACTION_START",
                         payload={"proposal_id": proposal_id, "session_id": session_id,
                                  "message": message, "files": [item["filename"] for item in file_changes],
                                  "verification_id": verification_id}))
        try:
            applied = self.gatekeeper.execute_proposed_commit(message, file_changes)
        except Exception as error:
            # Recovery itself may have failed; preserve PREPARED for inspection.
            raise RuntimeError(f"Inspect unresolved proposal {proposal_id}") from error
        sha = self.gatekeeper.get_last_commit() if applied else None
        if applied:
            # Keep PREPARED unresolved if the actual commit differs from its captured intent.
            self.gatekeeper.verify_recovery(snapshot, sha)
        with self.database.connect() as connection:
            connection.execute("UPDATE commit_proposals SET status = ?, commit_sha = ?, error = ? "
                               "WHERE proposal_id = ?",
                               ("APPLIED" if applied else "FAILED", sha,
                                None if applied else "Gatekeeper rejected or rolled back the proposal", proposal_id))
            Vault._record(connection, SignalPulse(source_agent="gatekeeper", action_type="RESULT",
                         payload={"proposal_id": proposal_id, "session_id": session_id,
                                  "success": applied, "commit_sha": sha}))
        if not applied:
            raise ValueError("Gatekeeper rejected or rolled back the proposal")
        return sha
