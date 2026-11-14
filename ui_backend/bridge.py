"""HTTP access to the audit trail and issue queue."""
from contextlib import asynccontextmanager
from typing import Literal
from pathlib import Path
import sqlite3
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.security import HTTPBearer
from pydantic import BaseModel, Field, ConfigDict
from core.config import ApiConfig
from core.database import DatabaseClient
from core.signals import Viewport
from core.vault import Vault
from core.recovery import RecoveryService
from core.operator_auth import OperatorAuthClient, OperatorAuthError, PERMISSIONS
from core.signals import SignalPulse


class BugReport(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str = Field(min_length=1)
    description: str
    path_depth: int = Field(default=0, ge=0)
    client_viewport: Viewport = Field(default_factory=Viewport)
    context_blob: dict = Field(default_factory=dict)
    priority: float = Field(default=10.0, allow_inf_nan=False)


class Vote(BaseModel):
    model_config = ConfigDict(extra="forbid")
    delta: Literal[-1, 1]


class RecoveryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str = Field(min_length=1)


class ProposalRecovery(RecoveryRequest):
    commit_sha: str | None = Field(default=None, pattern=r"^[0-9a-f]{40}$")


class ApiApplication:
    """Own the API's clients, lifecycle, and route handlers."""

    def __init__(self, database_path=None, *, recovery_service=None, recovery_actor=None,
                 api_config=None, auth_client=None):
        self.config = api_config if api_config is not None else ApiConfig()
        self.auth = auth_client if auth_client is not None else OperatorAuthClient()
        self.database = DatabaseClient(database_path)
        database_path = self.database.config.database_path
        self.vault = Vault(database_path)
        self.recovery = recovery_service or RecoveryService(database_path)
        self.recovery_actor = recovery_actor
        self.recovery_enabled = (recovery_service is not None and
            (recovery_actor is not None if self.config.local_development else
             recovery_service.execution_stopped is not None))
        if Path(self.recovery.db_path).resolve() != database_path.resolve():
            raise ValueError("Recovery service must use the application's database")
        self.app = FastAPI(lifespan=self.lifespan, dependencies=[Depends(HTTPBearer(auto_error=False))])
        self._register_routes()

    def audit_operator(self, actor, operation, target, outcome, reason=None):
        try:
            self.vault.record(SignalPulse(source_agent="operator", action_type="OBSERVATION",
                payload={"actor": actor, "operation": operation, "target": target,
                         "outcome": outcome, "reason": reason}))
        except Exception as error:
            raise HTTPException(503, "Operator audit delivery is unavailable") from error

    def authorize(self, request, permission, target, *, inspection=False):
        if self.config.local_development:
            return "local-development"
        authorization = request.headers.getlist("authorization")
        header = authorization[0] if len(authorization) == 1 else ""
        token = header[7:] if header[:7].lower() == "bearer " else None
        try:
            principal = self.auth.require(token, permission, scheme=request.url.scheme,
                origin=request.headers.get("origin"), request_origin=f"{request.url.scheme}://{request.url.netloc}")
        except OperatorAuthError as error:
            self.audit_operator(error.actor, permission, target, "DENIED", str(error))
            raise HTTPException(error.status_code, str(error),
                                headers={"WWW-Authenticate": "Bearer"} if error.status_code == 401 else None) from None
        request.state.operator = principal
        if inspection:
            self.audit_operator(principal.actor, permission, target, "ALLOWED")
        return principal.actor

    @asynccontextmanager
    async def lifespan(self, app):
        self.database.initialize()
        yield

    def operator(self, request: Request):
        if not self.config.local_development:
            permission = ("issue.retry" if request.url.path.endswith("/retry") else
                          "recovery.proposal" if "/proposals/" in request.url.path else "recovery.session")
            actor = self.authorize(request, permission, request.url.path)
            if not self.recovery_enabled:
                self.audit_operator(actor, permission, request.url.path, "UNAVAILABLE", "Recovery adapters are not configured")
                raise HTTPException(503, "Recovery mutations are not configured")
            return actor
        if not self.recovery_enabled:
            raise HTTPException(status_code=503, detail="Recovery mutations are not configured")
        actor = self.recovery_actor(request)
        if not isinstance(actor, str) or not actor.strip():
            raise HTTPException(status_code=403, detail="Recovery operator authorization required")
        return actor

    def recover(self, operation, *args, **kwargs):
        try:
            operation(*args, **kwargs)
        except (ValueError, RuntimeError) as error:
            if not self.config.local_development:
                self.audit_operator(kwargs["actor"], operation.__name__, args[0], "REJECTED", type(error).__name__)
            raise HTTPException(status_code=409, detail=str(error)) from error
        return {"status": "recorded"}

    def get_audit_trail(self, request: Request):
        self.authorize(request, "audit.read", "audit-trail", inspection=True)
        with self.database.connect() as connection:
            return [dict(row) for row in connection.execute(
                "SELECT * FROM trace_signals ORDER BY timestamp DESC LIMIT 100")]

    def report_bug(self, data: BugReport, request: Request):
        actor = self.authorize(request, "issue.submit", "new-issue")
        try:
            issue_id = self.vault.create_issue(data.model_dump(), actor=None if self.config.local_development else actor)
        except sqlite3.Error:
            raise HTTPException(503, "Issue and audit transaction is unavailable") from None
        return {"status": "recorded", "issue_id": issue_id}

    def list_priority_issues(self, request: Request):
        self.authorize(request, "audit.read", "issues", inspection=True)
        return self.vault.list_issues()

    def vote(self, issue_id: str, data: Vote, request: Request):
        actor = self.authorize(request, "issue.vote", issue_id)
        try:
            self.vault.vote(issue_id, data.delta, actor=None if self.config.local_development else actor)
        except ValueError as error:
            if not self.config.local_development:
                self.audit_operator(actor, "issue.vote", issue_id, "REJECTED", type(error).__name__)
            raise HTTPException(status_code=409, detail=str(error)) from error
        except sqlite3.Error:
            raise HTTPException(503, "Vote and audit transaction is unavailable") from None
        return {"status": "recorded"}

    def sessions(self, request: Request):
        self.authorize(request, "audit.read", "sessions", inspection=True)
        with self.database.connect() as connection:
            return [dict(row) for row in connection.execute(
                "SELECT * FROM agent_sessions ORDER BY start_time DESC LIMIT 100")]

    def pending_recovery(self, request: Request):
        self.authorize(request, "audit.read", "recovery", inspection=True)
        return self.recovery.pending()

    def identity(self, request: Request):
        actor = self.authorize(request, "audit.read", "identity", inspection=True)
        if self.config.local_development:
            return {"actor": actor, "permissions": sorted(PERMISSIONS), "expires_at": None}
        principal = request.state.operator
        return {"actor": actor, "permissions": sorted(principal.permissions), "expires_at": principal.expires_at}

    def _register_routes(self):
        self.app.add_api_route("/healthz", lambda: {"status": "ok"}, methods=["GET"])
        self.app.add_api_route("/api/me", self.identity, methods=["GET"])
        self.app.add_api_route("/api/audit-trail", self.get_audit_trail, methods=["GET"])
        self.app.add_api_route("/api/report-bug", self.report_bug, methods=["POST"])
        self.app.add_api_route("/api/issues", self.list_priority_issues, methods=["GET"])
        self.app.add_api_route("/api/issues/{issue_id}/vote", self.vote, methods=["POST"])
        self.app.add_api_route("/api/sessions", self.sessions, methods=["GET"])
        self.app.add_api_route("/api/recovery", self.pending_recovery, methods=["GET"])

        # FastAPI dependencies bind to this application's authorization callback.
        @self.app.post("/api/sessions/{session_id}/recover")
        def recover_session(session_id: str, data: RecoveryRequest, actor: str = Depends(self.operator)):
            return self.recover(self.recovery.fail_session, session_id, actor=actor, reason=data.reason)

        @self.app.post("/api/issues/{issue_id}/retry")
        def retry_issue(issue_id: str, data: RecoveryRequest, actor: str = Depends(self.operator)):
            return self.recover(self.recovery.retry_issue, issue_id, actor=actor, reason=data.reason)

        @self.app.post("/api/proposals/{proposal_id}/recover")
        def recover_proposal(proposal_id: str, data: ProposalRecovery, actor: str = Depends(self.operator)):
            return self.recover(self.recovery.resolve_proposal, proposal_id, actor=actor,
                                reason=data.reason, commit_sha=data.commit_sha)


def create_app(database_path=None, *, recovery_service=None, recovery_actor=None, api_config=None, auth_client=None):
    """Compatibility factory for ASGI hosts and tests."""
    return ApiApplication(database_path, recovery_service=recovery_service,
                          recovery_actor=recovery_actor, api_config=api_config, auth_client=auth_client).app


app = create_app()
