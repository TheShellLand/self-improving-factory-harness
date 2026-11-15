"""SQLite client with explicit transaction and resource lifetimes."""
import sqlite3
from contextlib import contextmanager
from core.config import DatabaseConfig
from core.database_fence import DatabaseFenceClient


class DatabaseClient:
    def __init__(self, database_path=None, *, config=None):
        if database_path is not None and config is not None:
            raise ValueError("Pass a database path or config, not both")
        self.config = config if config is not None else DatabaseConfig(database_path)
        self.fence = DatabaseFenceClient(self.config.database_path)

    @contextmanager
    def connect(self):
        with self.fence.shared():
            with self._connect() as connection:
                yield connection

    @contextmanager
    def _connect(self):
        connection = sqlite3.connect(self.config.database_path)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("PRAGMA foreign_keys = ON")
            with connection:
                yield connection
        finally:
            connection.close()

    def frozen(self):
        """Synchronous exclusion of every managed connection during capture."""
        return self.fence.exclusive()

    def initialize(self):
        """Create missing tables without deleting existing records."""
        self.config.database_path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as connection:
            if connection.execute("PRAGMA user_version").fetchone()[0] > 2:
                raise ValueError("Database schema is newer than this application")
            connection.executescript(self.config.schema_path.read_text(encoding="utf-8"))
            connection.execute("BEGIN IMMEDIATE")
            # Upgrade the original issue status constraint while retaining every row.
            definition = connection.execute(
                "SELECT sql FROM sqlite_master WHERE name = 'issues'").fetchone()[0]
            if "'CLOSED'" not in definition:
                columns = {row[1] for row in connection.execute("PRAGMA table_info(issues)")}
                expected = {"issue_id", "title", "content", "status", "priority_score", "viewport_snapshot"}
                if columns != expected:
                    raise ValueError("Unsupported issues schema; explicit migration required")
                connection.execute("CREATE TABLE issues_v2 (issue_id TEXT PRIMARY KEY, title TEXT, "
                                   "content TEXT, status TEXT CHECK(status IN ('OPEN', 'WAITING', "
                                   "'IN PROGRESS', 'REJECTED', 'CLOSED', 'FAILED')), "
                                   "priority_score REAL DEFAULT 0.5, viewport_snapshot TEXT)")
                connection.execute("INSERT INTO issues_v2 SELECT issue_id, title, content, status, "
                                   "priority_score, viewport_snapshot FROM issues")
                connection.execute("DROP TABLE issues")
                connection.execute("ALTER TABLE issues_v2 RENAME TO issues")
            connection.execute("CREATE TABLE IF NOT EXISTS issue_runs ("
                               "session_id TEXT PRIMARY KEY REFERENCES agent_sessions(session_id), "
                               "issue_id TEXT NOT NULL REFERENCES issues(issue_id))")
            connection.execute("CREATE TABLE IF NOT EXISTS commit_proposals ("
                               "proposal_id TEXT PRIMARY KEY, session_id TEXT NOT NULL, "
                               "status TEXT NOT NULL, commit_sha TEXT, error TEXT)")
            connection.execute("CREATE TABLE IF NOT EXISTS reflection_sources ("
                               "source_id TEXT PRIMARY KEY, version_number INTEGER NOT NULL)")
            connection.execute("CREATE TABLE IF NOT EXISTS proposal_evidence ("
                               "proposal_id TEXT PRIMARY KEY REFERENCES commit_proposals(proposal_id), "
                               "snapshot TEXT NOT NULL)")
            connection.execute("PRAGMA user_version = 2")
            connection.execute("CREATE TABLE IF NOT EXISTS docker_rpc_runs ("
                               "session_id TEXT PRIMARY KEY REFERENCES agent_sessions(session_id), "
                               "container_name TEXT UNIQUE NOT NULL, phase TEXT NOT NULL)")
            connection.execute("CREATE TABLE IF NOT EXISTS docker_rpc_attempts ("
                               "operation_id TEXT PRIMARY KEY, session_id TEXT NOT NULL REFERENCES agent_sessions(session_id), "
                               "container_name TEXT UNIQUE NOT NULL, phase TEXT NOT NULL)")
            connection.execute("CREATE TABLE IF NOT EXISTS execution_owners ("
                               "session_id TEXT PRIMARY KEY REFERENCES agent_sessions(session_id), "
                               "owner_id TEXT UNIQUE NOT NULL, host_id TEXT NOT NULL, identity TEXT NOT NULL, "
                               "state TEXT NOT NULL, fenced INTEGER NOT NULL, version INTEGER NOT NULL)")
            connection.execute("CREATE TABLE IF NOT EXISTS execution_children ("
                               "child_id TEXT PRIMARY KEY, owner_id TEXT NOT NULL REFERENCES execution_owners(owner_id), "
                               "session_id TEXT NOT NULL REFERENCES agent_sessions(session_id), "
                               "kind TEXT NOT NULL, state TEXT NOT NULL, identity TEXT NOT NULL)")
            connection.execute("CREATE TABLE IF NOT EXISTS scheduler_state ("
                               "singleton INTEGER PRIMARY KEY CHECK(singleton = 1), owner_id TEXT, "
                               "ownership_version INTEGER NOT NULL, owner_active INTEGER NOT NULL, "
                               "mode TEXT NOT NULL, selected_issue TEXT REFERENCES issues(issue_id), "
                               "shutdown_requested INTEGER NOT NULL, revision INTEGER NOT NULL)")
            connection.execute("CREATE TABLE IF NOT EXISTS check_runs ("
                               "run_id TEXT PRIMARY KEY, session_id TEXT NOT NULL REFERENCES agent_sessions(session_id), "
                               "container_name TEXT UNIQUE NOT NULL, phase TEXT NOT NULL)")
            connection.execute("CREATE TABLE IF NOT EXISTS proposal_verifications ("
                               "verification_id TEXT PRIMARY KEY, session_id TEXT NOT NULL REFERENCES agent_sessions(session_id), "
                               "manifest_hash TEXT NOT NULL, evidence_hash TEXT NOT NULL, evidence TEXT NOT NULL)")
            connection.execute("CREATE TABLE IF NOT EXISTS proposal_sources ("
                               "verification_id TEXT PRIMARY KEY REFERENCES proposal_verifications(verification_id), "
                               "changes TEXT NOT NULL, changes_hash TEXT NOT NULL)")
            for operation in ("UPDATE", "DELETE"):
                connection.execute(f"CREATE TRIGGER IF NOT EXISTS immutable_proposal_sources_{operation.lower()} "
                                   f"BEFORE {operation} ON proposal_sources BEGIN "
                                   "SELECT RAISE(ABORT, 'Proposal sources are immutable'); END")
            for operation in ("UPDATE", "DELETE"):
                connection.execute(f"CREATE TRIGGER IF NOT EXISTS immutable_verification_{operation.lower()} "
                                   f"BEFORE {operation} ON proposal_verifications BEGIN "
                                   "SELECT RAISE(ABORT, 'Verification evidence is immutable'); END")
            connection.execute("CREATE TABLE IF NOT EXISTS proposal_verification_links ("
                               "proposal_id TEXT PRIMARY KEY REFERENCES commit_proposals(proposal_id), "
                               "verification_id TEXT UNIQUE NOT NULL REFERENCES proposal_verifications(verification_id))")
            for operation in ("UPDATE", "DELETE"):
                connection.execute(f"CREATE TRIGGER IF NOT EXISTS immutable_verification_link_{operation.lower()} "
                                   f"BEFORE {operation} ON proposal_verification_links BEGIN "
                                   "SELECT RAISE(ABORT, 'Verification linkage is immutable'); END")
            connection.execute("CREATE TABLE IF NOT EXISTS strategy_snapshots ("
                               "version INTEGER PRIMARY KEY, operation_id TEXT UNIQUE NOT NULL, "
                               "previous_version INTEGER REFERENCES strategy_snapshots(version), "
                               "kind TEXT NOT NULL, snapshot TEXT NOT NULL, snapshot_hash TEXT NOT NULL, "
                               "request_hash TEXT NOT NULL, evidence BLOB, evidence_hash TEXT)")
            connection.execute("CREATE TABLE IF NOT EXISTS strategy_pointer ("
                               "singleton INTEGER PRIMARY KEY CHECK(singleton = 1), "
                               "version INTEGER NOT NULL REFERENCES strategy_snapshots(version))")
            connection.execute("CREATE TABLE IF NOT EXISTS session_strategies ("
                               "session_id TEXT PRIMARY KEY REFERENCES agent_sessions(session_id), "
                               "version INTEGER NOT NULL REFERENCES strategy_snapshots(version))")
            connection.execute("CREATE TABLE IF NOT EXISTS goal_runs ("
                               "session_id TEXT PRIMARY KEY REFERENCES agent_sessions(session_id), "
                               "goal_id TEXT UNIQUE NOT NULL, issue_id TEXT NOT NULL REFERENCES issues(issue_id), "
                               "requirements TEXT NOT NULL, version INTEGER NOT NULL, "
                               "status TEXT NOT NULL CHECK(status IN ('RUNNING', 'VERIFIED', 'INCOMPLETE')), "
                               "progress TEXT NOT NULL)")
            connection.execute("CREATE TABLE IF NOT EXISTS goal_acceptance ("
                               "session_id TEXT PRIMARY KEY REFERENCES goal_runs(session_id), "
                               "policy TEXT NOT NULL, policy_hash TEXT NOT NULL)")
            for operation in ("UPDATE", "DELETE"):
                connection.execute(f"CREATE TRIGGER IF NOT EXISTS immutable_goal_acceptance_{operation.lower()} "
                                   f"BEFORE {operation} ON goal_acceptance BEGIN "
                                   "SELECT RAISE(ABORT, 'Goal acceptance is immutable'); END")
            connection.execute("CREATE TABLE IF NOT EXISTS restore_mappings ("
                               "mapping_id TEXT PRIMARY KEY, backup_id TEXT NOT NULL, manifest_sha256 TEXT NOT NULL, "
                               "original_repository TEXT NOT NULL, restored_repository TEXT NOT NULL, "
                               "actor TEXT NOT NULL, reason TEXT NOT NULL)")
            for operation in ("UPDATE", "DELETE"):
                connection.execute(f"CREATE TRIGGER IF NOT EXISTS immutable_restore_mapping_{operation.lower()} "
                                   f"BEFORE {operation} ON restore_mappings BEGIN "
                                   "SELECT RAISE(ABORT, 'Restore mapping is immutable'); END")
            connection.execute("CREATE TABLE IF NOT EXISTS issue_goal_policies ("
                               "issue_id TEXT PRIMARY KEY REFERENCES issues(issue_id), policy_id TEXT NOT NULL, "
                               "policy TEXT NOT NULL, policy_hash TEXT NOT NULL)")
            for operation in ("UPDATE", "DELETE"):
                connection.execute(f"CREATE TRIGGER IF NOT EXISTS immutable_issue_goal_{operation.lower()} "
                                   f"BEFORE {operation} ON issue_goal_policies BEGIN "
                                   "SELECT RAISE(ABORT, 'Admitted goal policy is immutable'); END")
            connection.execute("CREATE TABLE IF NOT EXISTS issue_messages ("
                               "message_id TEXT PRIMARY KEY, issue_id TEXT NOT NULL REFERENCES issues(issue_id), "
                               "actor TEXT NOT NULL, body TEXT NOT NULL, created_at REAL NOT NULL)")
            connection.execute("CREATE TABLE IF NOT EXISTS strategy_evaluations ("
                               "evaluation_id TEXT PRIMARY KEY, proposal_version INTEGER, report TEXT NOT NULL, "
                               "manifest TEXT NOT NULL, manifest_hash TEXT NOT NULL)")
            for operation in ("UPDATE", "DELETE"):
                connection.execute(f"CREATE TRIGGER IF NOT EXISTS immutable_strategy_evaluation_{operation.lower()} "
                                   f"BEFORE {operation} ON strategy_evaluations BEGIN "
                                   "SELECT RAISE(ABORT, 'Evaluation summary is immutable'); END")


def connect(database_path=None):
    """Compatibility entry point; new code should use DatabaseClient."""
    return DatabaseClient(database_path).connect()


def initialize_database(database_path=None):
    """Compatibility entry point for scripts and existing callers."""
    DatabaseClient(database_path).initialize()
