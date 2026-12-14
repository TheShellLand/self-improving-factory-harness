# Operator authorization acceptance contract

Status: environment-managed bearer authentication and explicit API permissions
are implemented and verified over local TLS. Production execution-stop/recovery
integration and the browser demonstration remain separate milestones. See the
[deployment guide](deployment.md) for configuration.

## Identity and permissions

The host authenticates requests before resolving permissions. Select and document
one deployment identity mechanism before implementation. Validate its credentials
using the mechanism's documented issuer, audience, expiration, and revocation
rules where applicable. Reject missing or invalid credentials; never derive an
operator identity from a request body, query parameter, or untrusted proxy header.
Only explicitly trusted proxies may supply identity headers, and direct backend
access must not permit impersonation through those headers.

Define separate permissions for reading audit data, submitting issues, voting,
selecting work, controlling scheduling, recovering sessions/proposals, retrying
issues, and activating/restoring strategies. Deny permissions not explicitly
granted. Authentication alone must not authorize recovery. Apply checks in backend
routes and shared service entry points used by other callers; browser button
visibility cannot enforce permissions.

Protect observations and artifacts as potentially sensitive model content.
Define authorization for inspection and downloads as well as mutations. A permitted
operator action still must satisfy state-transition and execution-stop checks.
Do not let an administrative role bypass uncertain termination or proposal evidence.

## Browser and deployment boundary

For cookie-based authentication, require appropriate secure cookie settings and
CSRF protection for mutations. Validate request origins under the selected policy;
CORS alone is not authorization. For bearer credentials, keep tokens out of URLs,
logs, audit payloads, and model context. Require encrypted transport outside the
explicitly local development boundary. Configuration classes retrieve credentials
from environment variables without trimming or changing their values.

Specify session expiry and revocation behavior, trusted proxy configuration, and
which health endpoints can be unauthenticated. API documentation and schema access
must follow an explicit policy. Identity-provider outages deny protected operations;
missing authentication configuration cannot silently enable public mutations.

## Audit and acceptance

Record stable authenticated actor identity, action, target, reason where required,
and outcome without credentials. Commit successful state changes with their audit
records. Denied attempts must not mutate the target; report audit delivery failures
without accidentally granting the action. Distinguish unauthenticated requests,
insufficient permission, unavailable adapters, and rejected state transitions.

Test every protected route directly, not just through the UI: anonymous access,
invalid/expired credentials, insufficient permission, forged actor fields, proxy
header spoofing, revoked access, and provider failure. Verify browser CSRF behavior
for the selected mechanism. Test that authorized recovery still fails when execution
state is unknown, and that audit insertion failure rolls back successful mutations.

Retain a deployment demonstration of authenticated inspection, allowed and denied
mutations, revocation, and recovery with a verified stopped worker. Inspect
reusable automonisaur clients before implementation. The selected mechanism and
verified scope are documented below; stopped-worker/browser recovery remains separate.

## Selected identity mechanism

`OperatorAuthConfig` reads `SMELT_OPERATOR_CREDENTIALS` from the environment as a
JSON array. Every object has these fields:

| Field | Meaning |
| --- | --- |
| `credential_id` | Stable, unique identifier for rotation and audit |
| `actor` | Stable authenticated operator identity |
| `token` | Secret bearer value of at least 32 characters, supplied by the host secret manager |
| `permissions` | Explicit list from the permission names below; wildcards are refused |
| `expires_at` | Finite positive Unix UTC expiry time |
| `revoked` | Optional boolean, default false |

Credentials are never trimmed, dequoted or coerced. The config retains only their
SHA-256 digests, and the client compares digests in constant time. Duplicate keys,
credential IDs, token digests, unknown fields/permissions, malformed expiry and
unavailable configuration deny protected operations. No fallback identity exists.
There are no JWT issuer/audience claims in this mechanism: the environment-owned
credential registry is the issuer and authority. Tokens are accepted only by the
configured service and are not forwarded to agents.

Permission names are `audit.read`, `issue.submit`, `issue.vote`, `issue.select`,
`scheduler.control`, `recovery.session`, `recovery.proposal`, `issue.retry`,
`strategy.activate`, and `strategy.restore`. API handlers and the shared
`OperatorAuthClient.require` boundary authenticate before checking permission.
Internal vault/coordinator APIs remain trusted host components, not operator
identity entry points. Recovery additionally requires a configured stop verifier
and retains every state/evidence check; administrative permission does not bypass it.

The config is read for every authorization decision. Replace/revoke records in
the service's secret environment and reload/restart the service to apply external
environment changes. Expiry is checked on every request using the host UTC clock.
Credentials do not create a cookie or server login session. Browser clients must
send Authorization headers; cookie-only and proxy-user assertions do not authorize.
Duplicate Authorization headers are refused. Tokens never enter URLs or audit data.

TLS is configured through `SMELT_TLS_CERT_FILE` and `SMELT_TLS_KEY_FILE`; both are
required together. Forwarded proxy headers and request access logs are disabled
by the supplied server. `SMELT_OPERATOR_ALLOW_HTTP=true` is only for an explicitly
local HTTP boundary; the default requires HTTPS. `SMELT_OPERATOR_ORIGINS` is a JSON
list of additional permitted origins; absent that list, browser requests must be
same-origin. This does not enable cross-origin CORS access. Bearer-only requests
have no ambient cookie authority, and cross-origin mutation attempts are refused.

`/healthz`, `/docs`, and `/openapi.json` are public availability/schema endpoints;
they expose no audit content. All `/api` data routes require permissions.
`/api/me` requires `audit.read` and returns identity, permissions and expiry, never
credentials. Missing/invalid/expired/revoked credentials return 401, missing
permission or invalid transport/origin returns 403, unavailable configuration or
adapters returns 503, and rejected recovery state returns 409. Audit delivery
failure cannot grant access. Issue/vote success and actor audit are atomic.

Legacy API tests explicitly select `ApiConfig(local_development=True)`; production
startup never enables that compatibility mode automatically. Legacy recovery actor
callbacks are used only in that explicit test mode. Production derives actors from
validated bearer credentials.

`scripts.check_operator_api` generates isolated synthetic credentials and a local
test CA, then verifies real encrypted inspection, allowed/denied mutation,
revocation after reload and missing-configuration refusal. It retains source
hashes and audit evidence and checks that logs/evidence contain no bearer values.
It does not establish production execution-stop verification or browser recovery.
