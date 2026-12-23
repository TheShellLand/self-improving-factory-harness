import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from core.database import DatabaseClient
from core.operator_auth import OperatorAuthClient, OperatorAuthConfig, OperatorAuthError, PERMISSIONS
from core.recovery import RecoveryService
from core.vault import Vault
from ui_backend.bridge import create_app


# Synthetic credentials are supplied through environment fixtures, never defaults.
ADMIN = "synthetic-admin-" + "a" * 48
VIEWER = "synthetic-viewer-" + "b" * 48
EXPIRED = "synthetic-expired-" + "c" * 48
REVOKED = "synthetic-revoked-" + "d" * 48


def credentials():
    return [{"credential_id": name, "actor": name, "token": token, "permissions": permissions,
             "expires_at": time.time() + expiry, "revoked": revoked}
            for name, token, permissions, expiry, revoked in (
                ("admin", ADMIN, sorted(PERMISSIONS), 3600, False),
                ("viewer", VIEWER, ["audit.read"], 3600, False),
                ("expired", EXPIRED, sorted(PERMISSIONS), -1, False),
                ("revoked", REVOKED, sorted(PERMISSIONS), 3600, True))]


class OperatorAuthTests(unittest.TestCase):
    def setUp(self):
        self.records = credentials()
        self.enterContext(patch.dict(os.environ, {"SMELT_OPERATOR_CREDENTIALS": json.dumps(self.records),
            "SMELT_OPERATOR_ALLOW_HTTP": "false", "SMELT_OPERATOR_ORIGINS": "[]"}))

    def test_exact_credentials_permissions_expiry_and_revocation(self):
        client = OperatorAuthClient()
        self.assertEqual(client.require(ADMIN, "recovery.session").actor, "admin")
        for token in (None, "invalid", EXPIRED, REVOKED):
            with self.subTest(token=token), self.assertRaises(OperatorAuthError) as error:
                client.authenticate(token)
            self.assertEqual(error.exception.status_code, 401)
        with self.assertRaises(OperatorAuthError) as error:
            client.require(VIEWER, "issue.submit")
        self.assertEqual(error.exception.status_code, 403)
        self.assertEqual(error.exception.actor, "viewer")
        self.records[0]["token"] = "  '" + ADMIN + "'  "
        os.environ["SMELT_OPERATOR_CREDENTIALS"] = json.dumps(self.records)
        self.assertEqual(client.authenticate(self.records[0]["token"]).actor, "admin")
        with self.assertRaises(OperatorAuthError):
            client.authenticate(self.records[0]["token"].strip())

    def test_configuration_failures_are_closed_and_do_not_echo_secrets(self):
        for invalid in ("", "{}", "[]", "not json", json.dumps([{**self.records[0], "permissions": ["*"]}]),
                        json.dumps([{**self.records[0], "expires_at": True}]),
                        json.dumps([self.records[0], self.records[0]])):
            os.environ["SMELT_OPERATOR_CREDENTIALS"] = invalid
            with self.assertRaises(OperatorAuthError) as error:
                OperatorAuthClient().authenticate(ADMIN)
            self.assertEqual(error.exception.status_code, 503)
            self.assertNotIn(ADMIN, str(error.exception))

    def test_transport_origins_and_provider_outages_deny(self):
        client = OperatorAuthClient()
        for options in ({"scheme": "http"}, {"origin": "https://attacker.test", "request_origin": "https://service.test"}):
            with self.assertRaises(OperatorAuthError) as error:
                client.require(ADMIN, "audit.read", **options)
            self.assertEqual(error.exception.status_code, 403)
        def outage():
            raise RuntimeError("provider failure")
        with self.assertRaises(OperatorAuthError) as error:
            OperatorAuthClient(outage).require(ADMIN, "audit.read")
        self.assertEqual(error.exception.status_code, 503)


class OperatorApiTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = Path(self.temp.name) / "vault.db"
        self.records = credentials()
        self.enterContext(patch.dict(os.environ, {"SMELT_OPERATOR_CREDENTIALS": json.dumps(self.records),
            "SMELT_OPERATOR_ALLOW_HTTP": "false", "SMELT_OPERATOR_ORIGINS": "[]"}))
        self.client = self.enterContext(TestClient(create_app(self.db), base_url="https://testserver",
                                                 raise_server_exceptions=False))

    @staticmethod
    def headers(token=ADMIN):
        return {"Authorization": "Bearer " + token}

    def count(self):
        with DatabaseClient(self.db).connect() as connection:
            return connection.execute("SELECT COUNT(*) FROM issues").fetchone()[0]

    def test_all_protected_read_routes_require_identity_and_permission(self):
        for route in ("/api/issues", "/api/sessions", "/api/audit-trail", "/api/recovery", "/api/me"):
            with self.subTest(route=route):
                self.assertEqual(self.client.get(route).status_code, 401)
                self.assertEqual(self.client.get(route, headers={"X-Forwarded-User": "admin"}).status_code, 401)
                self.assertEqual(self.client.get(route, headers=self.headers(EXPIRED)).status_code, 401)
                self.assertEqual(self.client.get(route, headers=self.headers(REVOKED)).status_code, 401)
                self.assertEqual(self.client.get(route, headers=self.headers(VIEWER)).status_code, 200)
        for route in ("/docs", "/openapi.json"):
            self.assertEqual(self.client.get(route).status_code, 200)
        # Health is public readiness: without a running worker it reports 503, never 401/403.
        health = self.client.get("/health")
        self.assertEqual((health.status_code, health.json()), (503, {"status": "unavailable"}))
        self.assertEqual(self.client.get("/api/issues", headers=[("Authorization", "Bearer " + ADMIN),
            ("Authorization", "Bearer " + VIEWER)]).status_code, 401)

    def test_every_existing_mutation_denies_anonymous_and_read_only_operators(self):
        routes = [("/api/report-bug", {"title": "test", "description": "test"}),
            ("/api/issues/missing/vote", {"delta": 1}),
            ("/api/sessions/missing/recover", {"reason": "test"}),
            ("/api/issues/missing/retry", {"reason": "test"}),
            ("/api/proposals/missing/recover", {"reason": "test"})]
        for route, body in routes:
            with self.subTest(route=route):
                self.assertEqual(self.client.post(route, json=body).status_code, 401)
                self.assertEqual(self.client.post(route, json=body, headers=self.headers(VIEWER)).status_code, 403)
        self.assertEqual(self.count(), 0)

        os.environ.pop("SMELT_OPERATOR_CREDENTIALS")
        self.assertEqual(self.client.get("/api/issues").status_code, 503)

    def test_mutations_have_authenticated_atomic_audit_and_reject_forged_actor(self):
        body = {"title": "Authorized", "description": "test"}
        self.assertEqual(self.client.post("/api/report-bug", json={**body, "actor": "forged"},
                                         headers=self.headers()).status_code, 422)
        response = self.client.post("/api/report-bug", json=body, headers=self.headers())
        self.assertEqual(response.status_code, 200)
        issue = response.json()["issue_id"]
        self.assertEqual(self.client.post(f"/api/issues/{issue}/vote", json={"delta": 1},
                                         headers=self.headers()).status_code, 200)
        with DatabaseClient(self.db).connect() as connection:
            signals = [json.loads(row[0]) for row in connection.execute(
                "SELECT payload FROM trace_signals WHERE source_agent = 'bridge'")]
        self.assertEqual({row["operation"] for row in signals}, {"issue.submit", "issue.vote"})
        self.assertTrue(all(row["actor"] == "admin" and row["outcome"] == "ALLOWED" for row in signals))
        self.assertNotIn(ADMIN, json.dumps(signals))

    def test_origins_http_and_forwarded_scheme_cannot_bypass_policy(self):
        body = {"title": "Denied", "description": "test"}
        self.assertEqual(self.client.post("/api/report-bug", json=body,
            headers={**self.headers(), "Origin": "https://attacker.test"}).status_code, 403)
        self.assertEqual(self.client.post("http://testserver/api/report-bug", json=body,
            headers={**self.headers(), "X-Forwarded-Proto": "https"}).status_code, 403)
        self.assertEqual(self.count(), 0)

    def test_revocation_and_configuration_failure_take_effect_without_public_fallback(self):
        self.assertEqual(self.client.get("/api/issues", headers=self.headers()).status_code, 200)
        self.records[0]["revoked"] = True
        os.environ["SMELT_OPERATOR_CREDENTIALS"] = json.dumps(self.records)
        self.assertEqual(self.client.get("/api/issues", headers=self.headers()).status_code, 401)
        os.environ["SMELT_OPERATOR_CREDENTIALS"] = "{}"
        self.assertEqual(self.client.post("/api/report-bug", json={"title": "test", "description": "test"},
                                         headers=self.headers()).status_code, 503)
        self.assertEqual(self.count(), 0)

    def test_audit_failure_rolls_back_mutation_and_denies_inspection(self):
        with DatabaseClient(self.db).connect() as connection:
            connection.execute("CREATE TRIGGER reject_issue_audit BEFORE INSERT ON trace_signals "
                "WHEN NEW.source_agent = 'bridge' BEGIN SELECT RAISE(ABORT, 'injected'); END")
        self.assertEqual(self.client.post("/api/report-bug", json={"title": "test", "description": "test"},
                                         headers=self.headers()).status_code, 503)
        self.assertEqual(self.count(), 0)
        with DatabaseClient(self.db).connect() as connection:
            connection.execute("CREATE TRIGGER reject_operator_audit BEFORE INSERT ON trace_signals "
                "WHEN NEW.source_agent = 'operator' BEGIN SELECT RAISE(ABORT, 'injected'); END")
        self.assertEqual(self.client.get("/api/issues", headers=self.headers()).status_code, 503)
        self.assertEqual(self.client.post("/api/report-bug", json={"title": "test", "description": "test"}).status_code, 503)
        self.assertEqual(self.count(), 0)

    def test_authorized_operator_cannot_recover_unknown_worker_state(self):
        vault = Vault(self.db)
        vault.create_issue({"title": "Interrupted"})
        _, session = vault.claim_next()
        recovery = RecoveryService(self.db, execution_stopped=lambda _: False)
        with TestClient(create_app(self.db, recovery_service=recovery, recovery_actor=lambda _: "forged"),
                        base_url="https://testserver") as api:
            self.assertEqual(api.post(f"/api/sessions/{session}/recover", json={"reason": "test"},
                                     headers=self.headers()).status_code, 409)
        with DatabaseClient(self.db).connect() as connection:
            self.assertEqual(connection.execute("SELECT status FROM agent_sessions WHERE session_id = ?",
                                                (session,)).fetchone()[0], "RUNNING")
