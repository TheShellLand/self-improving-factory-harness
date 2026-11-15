import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from core.database import DatabaseClient
from core.goal_admission import GoalAdmissionClient, GoalPolicyConfig
from core.scheduler import SchedulerClient
from core.vault import Vault
from tests.test_operator_auth import ADMIN, VIEWER, credentials
from ui_backend.bridge import create_app


class ConsoleApiTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "vault.db"
        DatabaseClient(self.path).initialize()
        self.vault = Vault(self.path)
        self.scheduler = SchedulerClient(self.path)
        self.goals = GoalAdmissionClient(self.vault, GoalPolicyConfig({"answer": {"kind": "text", "expected": "42"}}))
        self.enterContext(patch.dict(os.environ, {"SIFH_OPERATOR_CREDENTIALS": json.dumps(credentials()),
            "SIFH_OPERATOR_ALLOW_HTTP": "false", "SIFH_OPERATOR_ORIGINS": "[]"}))
        self.client = self.enterContext(TestClient(create_app(self.path, scheduler_client=self.scheduler,
            goal_service=self.goals), base_url="https://testserver"))

    @staticmethod
    def headers(token=ADMIN):
        return {"Authorization": "Bearer " + token}

    def test_every_console_route_checks_backend_authority(self):
        for route in ("/api/state", "/api/goal-policies", "/api/issues/missing", "/api/issues/missing/events", "/api/verifications/missing"):
            self.assertEqual(self.client.get(route).status_code, 401)
        mutations = [("/api/goals", {"title": "goal", "description": "work", "policy_id": "answer"}),
            ("/api/scheduler/control", {"operation": "resume", "ownership_version": 0, "reason": "test"}),
            ("/api/issues/missing/select", {"ownership_version": 0, "reason": "test"}),
            ("/api/issues/missing/messages", {"body": "input"})]
        for route, body in mutations:
            self.assertEqual(self.client.post(route, json=body).status_code, 401)
            self.assertEqual(self.client.post(route, json=body, headers=self.headers(VIEWER)).status_code, 403)
        self.assertEqual(self.vault.list_issues(), [])

    def test_goal_message_selection_and_stale_controls_are_audited(self):
        response = self.client.post("/api/goals", json={"title": "goal", "description": "work", "policy_id": "answer"}, headers=self.headers())
        self.assertEqual(response.status_code, 200, response.text)
        issue = response.json()["issue_id"]
        self.assertEqual(self.client.post(f"/api/issues/{issue}/messages", json={"body": "context"}, headers=self.headers()).status_code, 200)
        status = self.client.get("/api/state", headers=self.headers(VIEWER))
        self.assertEqual(status.status_code, 200, status.text)
        version = status.json()["scheduler"]["ownership_version"]
        selection = self.client.post(f"/api/issues/{issue}/select", json={"ownership_version": version, "reason": "explicit choice"}, headers=self.headers())
        self.assertEqual(selection.status_code, 200, selection.text)
        stale = self.client.post("/api/scheduler/control", json={"operation": "resume", "ownership_version": version + 100, "reason": "stale"}, headers=self.headers())
        self.assertEqual(stale.status_code, 409)
        detail = self.client.get(f"/api/issues/{issue}", headers=self.headers(VIEWER)).json()
        self.assertEqual(detail["messages"][0]["actor"], "admin")
        self.assertEqual(detail["messages"][0]["body"], "context")
        with self.vault.database.connect() as connection:
            signals = " ".join(row[0] for row in connection.execute("SELECT payload FROM trace_signals"))
        self.assertNotIn(ADMIN, signals)
        self.assertIn("admin", signals)

    def test_unconfigured_adapters_refuse_and_static_shell_has_security_headers(self):
        with TestClient(create_app(self.path), base_url="https://testserver") as client:
            response = client.post("/api/goals", headers=self.headers(), json={"title": "goal", "description": "work", "policy_id": "answer"})
            self.assertEqual(response.status_code, 503)
            shell = client.get("/")
            self.assertEqual(shell.status_code, 200)
            self.assertIn("script-src 'self'", shell.headers["content-security-policy"])
            self.assertEqual(client.get("/assets/app.js").status_code, 200)
