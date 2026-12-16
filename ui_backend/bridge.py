"""HTTP access to the audit trail and issue queue."""
from contextlib import asynccontextmanager
from collections import deque
import logging
from typing import Literal
from pathlib import Path
import sqlite3
from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.security import HTTPBearer
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, ConfigDict
from core.config import ApiConfig
from core.database import DatabaseClient
from core.signals import Viewport
from core.vault import Vault
from core.recovery import RecoveryService
from core.operator_auth import OperatorAuthClient, OperatorAuthError, PERMISSIONS
from core.signals import SignalPulse
from core.operator_views import OperatorViewClient


class BugReport(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str = Field(min_length=1, max_length=200)
    description: str = Field(max_length=65536)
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


class GoalRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str = Field(min_length=1, max_length=200)
    description: str = Field(min_length=1, max_length=65536)
    policy_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    priority: float = Field(default=10, allow_inf_nan=False)


class SchedulerControl(RecoveryRequest):
    operation: Literal["pause", "resume", "shutdown"]
    ownership_version: int = Field(strict=True, ge=0)


class TaskSelection(RecoveryRequest):
    ownership_version: int = Field(strict=True, ge=0)


class ChatMessage(BaseModel):
    model_config = ConfigDict(extra="forbid")
    body: str = Field(min_length=1, max_length=65536)


class ServerLogBuffer(logging.Handler):
    def __init__(self):
        super().__init__(logging.INFO)
        self.lines = deque(maxlen=500)
        self.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))

    def emit(self, record):
        self.lines.append(self.format(record)[:4096])

    def recent(self, limit):
        with self.lock:
            return list(self.lines)[-limit:]


class ApiApplication:
    """Own the API's clients, lifecycle, and route handlers."""

    def __init__(self, database_path=None, *, recovery_service=None, recovery_actor=None,
                 api_config=None, auth_client=None, scheduler_client=None, goal_service=None,
                 gatekeeper=None, worker_notify=None, worker_status=None, lifecycle=None):
        self.config = api_config if api_config is not None else ApiConfig()
        self.server_logs = ServerLogBuffer()
        self.auth = auth_client if auth_client is not None else OperatorAuthClient()
        self.database = DatabaseClient(database_path)
        database_path = self.database.config.database_path
        self.vault = Vault(database_path)
        self.scheduler = scheduler_client
        self.goals = goal_service
        self.worker_notify, self.worker_status = worker_notify, worker_status
        self.lifecycle = lifecycle
        self.views = OperatorViewClient(database_path, gatekeeper=gatekeeper)
        for client in (scheduler_client, goal_service.vault if goal_service else None):
            if client is not None and client.database.config.database_path.resolve() != database_path.resolve():
                raise ValueError("Operator adapters must use the application's vault")
        self.recovery = recovery_service or RecoveryService(database_path)
        self.recovery_actor = recovery_actor
        self.recovery_enabled = (recovery_service is not None and
            (recovery_actor is not None if self.config.local_development else
             recovery_service.execution_stopped is not None))
        if Path(self.recovery.db_path).resolve() != database_path.resolve():
            raise ValueError("Recovery service must use the application's database")
        self.app = FastAPI(lifespan=self.lifespan, dependencies=[Depends(HTTPBearer(auto_error=False))])
        @self.app.middleware("http")
        async def operator_headers(request, call_next):
            response = await call_next(request)
            response.headers["X-Content-Type-Options"] = "nosniff"
            response.headers["Referrer-Policy"] = "no-referrer"
            if request.url.path.startswith("/api/"):
                response.headers["Cache-Control"] = "no-store"
            if request.url.path == "/" or request.url.path.startswith("/assets/"):
                response.headers["Content-Security-Policy"] = "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self' data:; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
            return response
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
            origin = request.headers.get("origin")
            if origin is not None and origin != f"{request.url.scheme}://{request.url.netloc}":
                raise HTTPException(403, "Cross-origin operator requests are not allowed")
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
        loggers = [logging.getLogger()]
        uvicorn_logger = logging.getLogger("uvicorn")
        if not uvicorn_logger.propagate:
            loggers.append(uvicorn_logger)
        for logger in loggers:
            logger.addHandler(self.server_logs)
        try:
            self.database.initialize()
            if self.lifecycle is not None:
                await self.lifecycle.start()
            try:
                yield
            finally:
                if self.lifecycle is not None:
                    await self.lifecycle.close()
        finally:
            for logger in loggers:
                logger.removeHandler(self.server_logs)

    def access_mode(self) -> dict[str, bool]:
        return {"token_required": not self.config.local_development}

    def get_server_logs(self, request: Request, limit: int = Query(100, ge=1, le=500)):
        self.authorize(request, "audit.read", "server-logs", inspection=True)
        return {"lines": self.server_logs.recent(limit)}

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

    def dashboard(self, request: Request):
        self.authorize(request, "audit.read", "dashboard", inspection=True)
        result = self.views.summary()
        result["scheduler"] = (self.scheduler.status() if self.scheduler is not None else
            {"mode": "UNAVAILABLE", "ownership_version": None, "blockers": ["Scheduler adapter is not configured"]})
        result["worker"] = self.worker_status() if self.worker_status else {"configured": False}
        result["recovery"] = self.recovery.pending()
        result["goal_policies"] = self.goals.catalog() if self.goals is not None else []
        return result

    def health(self, response: Response) -> dict[str, str]:
        response.headers["Cache-Control"] = "no-store"
        if self.scheduler is not None and self.worker_status is not None:
            worker = self.worker_status()
            if worker.get("configured") and worker.get("running"):
                scheduler = self.scheduler.status()
                if scheduler.get("mode") == "ENABLED" and not scheduler.get("blockers"):
                    return {"status": "ok"}
        response.status_code = 503
        return {"status": "unavailable"}

    def goal_policies(self, request: Request):
        self.authorize(request, "audit.read", "goal-policies", inspection=True)
        return self.goals.catalog() if self.goals is not None else []

    def submit_goal(self, data: GoalRequest, request: Request):
        actor = self.authorize(request, "issue.submit", "new-goal")
        if self.goals is None:
            self.audit_operator(actor, "issue.submit", "new-goal", "UNAVAILABLE", "Goal policies are not configured")
            raise HTTPException(503, "Goal policies are not configured")
        try:
            report = {key: value for key, value in data.model_dump().items() if key != "policy_id"}
            identifier = self.goals.submit(report, data.policy_id, actor=actor)
        except ValueError as error:
            self.audit_operator(actor, "issue.submit", "new-goal", "REJECTED", type(error).__name__)
            raise HTTPException(409, str(error)) from error
        except sqlite3.Error:
            raise HTTPException(503, "Goal and audit transaction is unavailable") from None
        return {"status": "recorded", "issue_id": identifier}

    def control_scheduler(self, data: SchedulerControl, request: Request):
        actor = self.authorize(request, "scheduler.control", "scheduler")
        if self.scheduler is None:
            raise HTTPException(503, "Scheduler adapter is not configured")
        try:
            state = self.scheduler.control(data.operation, actor=actor, reason=data.reason,
                                           ownership_version=data.ownership_version)
            if self.worker_notify:
                self.worker_notify(data.operation)
        except (ValueError, RuntimeError) as error:
            self.audit_operator(actor, "scheduler.control", "scheduler", "REJECTED", type(error).__name__)
            raise HTTPException(409, str(error)) from error
        return state

    def select_issue(self, issue_id: str, data: TaskSelection, request: Request):
        actor = self.authorize(request, "issue.select", issue_id)
        if self.scheduler is None:
            raise HTTPException(503, "Scheduler adapter is not configured")
        try:
            return self.scheduler.control("select", actor=actor, reason=data.reason,
                ownership_version=data.ownership_version, issue_id=issue_id)
        except (ValueError, RuntimeError) as error:
            self.audit_operator(actor, "issue.select", issue_id, "REJECTED", type(error).__name__)
            raise HTTPException(409, str(error)) from error

    def issue_detail(self, issue_id: str, request: Request):
        self.authorize(request, "audit.read", issue_id, inspection=True)
        result = self.views.issue(issue_id)
        if result is None:
            raise HTTPException(404, "Task not found")
        return result

    def issue_events(self, issue_id: str, request: Request, before: int | None = None):
        self.authorize(request, "audit.read", issue_id, inspection=True)
        if before is not None and before <= 0:
            raise HTTPException(422, "Event cursor must be positive")
        return self.views.events(issue_id, before=before)

    def verification_detail(self, verification_id: str, request: Request):
        self.authorize(request, "audit.read", verification_id, inspection=True)
        result = self.views.verification(verification_id)
        if result is None:
            raise HTTPException(404, "Verification not found")
        return result

    def append_message(self, issue_id: str, data: ChatMessage, request: Request):
        actor = self.authorize(request, "issue.submit", issue_id)
        try:
            identifier = self.vault.append_message(issue_id, data.body, actor=actor)
        except ValueError as error:
            self.audit_operator(actor, "issue.message", issue_id, "REJECTED", type(error).__name__)
            raise HTTPException(409, str(error)) from error
        except sqlite3.Error:
            raise HTTPException(503, "Message and audit transaction is unavailable") from None
        return {"message_id": identifier, "status": "recorded"}

    def _register_routes(self):
        site = Path(__file__).resolve().parents[1] / "ui_frontend" / "site"
        self.app.mount("/assets", StaticFiles(directory=site), name="operator-assets")
        self.app.add_api_route("/", lambda: FileResponse(site / "index.html"), methods=["GET"], include_in_schema=False)
        self.app.add_api_route("/health", self.health, methods=["GET"], responses={
            503: {"description": "Task processing is unavailable"},
        })
        self.app.add_api_route("/api/me", self.identity, methods=["GET"])
        self.app.add_api_route("/api/access", self.access_mode, methods=["GET"])
        self.app.add_api_route("/api/logs", self.get_server_logs, methods=["GET"])
        self.app.add_api_route("/api/audit-trail", self.get_audit_trail, methods=["GET"])
        self.app.add_api_route("/api/report-bug", self.report_bug, methods=["POST"])
        self.app.add_api_route("/api/issues", self.list_priority_issues, methods=["GET"])
        self.app.add_api_route("/api/issues/{issue_id}/vote", self.vote, methods=["POST"])
        self.app.add_api_route("/api/sessions", self.sessions, methods=["GET"])
        self.app.add_api_route("/api/recovery", self.pending_recovery, methods=["GET"])
        self.app.add_api_route("/api/state", self.dashboard, methods=["GET"])
        self.app.add_api_route("/api/goal-policies", self.goal_policies, methods=["GET"])
        self.app.add_api_route("/api/goals", self.submit_goal, methods=["POST"])
        self.app.add_api_route("/api/scheduler/control", self.control_scheduler, methods=["POST"])
        self.app.add_api_route("/api/issues/{issue_id}/select", self.select_issue, methods=["POST"])
        self.app.add_api_route("/api/issues/{issue_id}/messages", self.append_message, methods=["POST"])
        self.app.add_api_route("/api/issues/{issue_id}", self.issue_detail, methods=["GET"])
        self.app.add_api_route("/api/issues/{issue_id}/events", self.issue_events, methods=["GET"])
        self.app.add_api_route("/api/verifications/{verification_id}", self.verification_detail, methods=["GET"])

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


def create_app(database_path=None, *, recovery_service=None, recovery_actor=None, api_config=None, auth_client=None, **adapters):
    """Compatibility factory for ASGI hosts and tests."""
    return ApiApplication(database_path, recovery_service=recovery_service,
                          recovery_actor=recovery_actor, api_config=api_config, auth_client=auth_client, **adapters).app


app = create_app()
