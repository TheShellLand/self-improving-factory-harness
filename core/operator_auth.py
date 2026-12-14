"""Environment-owned, expiring bearer identities and explicit operator permissions."""
from dataclasses import dataclass
import hashlib
import hmac
import json
import math
import os
import secrets
import time
from urllib.parse import urlsplit

from core.strategy import StrategyProposal


PERMISSIONS = frozenset({"audit.read", "issue.submit", "issue.vote", "issue.select", "scheduler.control",
    "recovery.session", "recovery.proposal", "issue.retry", "strategy.activate", "strategy.restore"})


class OperatorAuthError(RuntimeError):
    def __init__(self, status_code, reason, *, actor="anonymous"):
        super().__init__(reason)
        self.status_code, self.actor = status_code, actor


@dataclass(frozen=True)
class OperatorPrincipal:
    actor: str
    credential_id: str
    permissions: frozenset[str]
    expires_at: float


class OperatorAuthConfig:
    @staticmethod
    def bootstrap_local_token():
        if "SMELT_OPERATOR_CREDENTIALS" in os.environ:
            return None
        if os.getenv("SMELT_OPERATOR_ALLOW_HTTP") != "true":
            raise ValueError("Startup tokens require SMELT_OPERATOR_ALLOW_HTTP=true")
        token = secrets.token_urlsafe(32)
        os.environ["SMELT_OPERATOR_CREDENTIALS"] = json.dumps([{
            "credential_id": "local-operator",
            "actor": "local-operator",
            "token": token,
            "permissions": ["audit.read", "issue.submit", "issue.vote"],
            "expires_at": int(time.time()) + 86400,
        }])
        return token

    def __init__(self, *, allow_http=None, allowed_origins=None):
        try:
            raw = os.getenv("SMELT_OPERATOR_CREDENTIALS")
            if raw is None or len(raw.encode()) > 65536:
                raise ValueError
            records = json.loads(raw, object_pairs_hook=StrategyProposal.unique_object)
            if not isinstance(records, list) or not records:
                raise ValueError
            entries, identities, hashes = [], set(), set()
            required = {"credential_id", "actor", "token", "permissions", "expires_at"}
            for record in records:
                if not isinstance(record, dict) or not required <= set(record) or set(record) - required - {"revoked"}:
                    raise ValueError
                if any(not isinstance(record[key], str) or not record[key].strip()
                       for key in ("credential_id", "actor", "token")):
                    raise ValueError
                # Validation never trims, dequotes or coerces the credential value.
                token = record["token"]
                if len(token) < 32 or len(token.encode()) > 4096:
                    raise ValueError
                permissions = record["permissions"]
                if (not isinstance(permissions, list) or any(not isinstance(p, str) or p not in PERMISSIONS for p in permissions)
                        or len(set(permissions)) != len(permissions)):
                    raise ValueError
                expiry = record["expires_at"]
                if type(expiry) not in (int, float) or not math.isfinite(expiry) or expiry <= 0:
                    raise ValueError
                revoked = record.get("revoked", False)
                if type(revoked) is not bool:
                    raise ValueError
                digest = hashlib.sha256(token.encode()).digest()
                if record["credential_id"] in identities or digest in hashes:
                    raise ValueError
                identities.add(record["credential_id"])
                hashes.add(digest)
                entries.append((digest, OperatorPrincipal(record["actor"], record["credential_id"],
                    frozenset(permissions), float(expiry)), revoked))
            self._entries = tuple(entries)
            http_setting = os.getenv("SMELT_OPERATOR_ALLOW_HTTP", "false") if allow_http is None else allow_http
            if type(http_setting) not in (bool, str) or http_setting not in (True, False, "true", "false"):
                raise ValueError
            self.allow_http = http_setting in (True, "true")
            origins = (json.loads(os.getenv("SMELT_OPERATOR_ORIGINS", "[]"))
                       if allowed_origins is None else allowed_origins)
            if not isinstance(origins, (tuple, list)):
                raise ValueError
            for origin in origins:
                if not isinstance(origin, str):
                    raise ValueError
                url = urlsplit(origin)
                if (url.scheme not in ("http", "https") or not url.netloc or url.username is not None
                        or url.password is not None or url.path or url.query or url.fragment):
                    raise ValueError
            self.allowed_origins = frozenset(origins)
        except (ValueError, TypeError, KeyError, UnicodeError, OverflowError):
            # Avoid validation exception details that could echo raw environment credentials.
            raise OperatorAuthError(503, "Operator authentication configuration is unavailable") from None


class OperatorAuthClient:
    def __init__(self, config_factory=OperatorAuthConfig, *, clock=time.time):
        self.config_factory, self.clock = config_factory, clock

    def configuration(self):
        try:
            return self.config_factory()
        except OperatorAuthError:
            raise
        except Exception:
            raise OperatorAuthError(503, "Operator authentication configuration is unavailable") from None

    def authenticate(self, token, *, config=None):
        config = config if config is not None else self.configuration()
        if not isinstance(token, str) or not token:
            raise OperatorAuthError(401, "Bearer credentials are required")
        try:
            encoded = token.encode()
        except UnicodeError:
            raise OperatorAuthError(401, "Credentials are invalid") from None
        if len(encoded) > 4096:
            raise OperatorAuthError(401, "Credentials are invalid")
        digest = hashlib.sha256(encoded).digest()
        principal = None
        revoked = False
        for expected, candidate, is_revoked in config._entries:
            if hmac.compare_digest(expected, digest):
                principal, revoked = candidate, is_revoked
        if principal is None or revoked or principal.expires_at <= self.clock():
            raise OperatorAuthError(401, "Credentials are invalid, expired or revoked")
        return principal

    def require(self, token, permission, *, scheme="https", origin=None, request_origin=None):
        if permission not in PERMISSIONS:
            raise OperatorAuthError(503, "Operator permission policy is unavailable")
        config = self.configuration()
        if scheme not in ("https", "http") or (scheme != "https" and not config.allow_http):
            raise OperatorAuthError(403, "Encrypted transport is required")
        if origin is not None and origin != request_origin and origin not in config.allowed_origins:
            raise OperatorAuthError(403, "Request origin is not permitted")
        principal = self.authenticate(token, config=config)
        if permission not in principal.permissions:
            raise OperatorAuthError(403, "Operator permission is required", actor=principal.actor)
        return principal
