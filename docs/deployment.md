# API deployment configuration

This guide covers the SMELT (Self-improving Model Execution Loop with Tests) operator API.
The API image serves the browser dashboard. To start its model worker and
scheduler, use the native Docker-host entry point described in
[operator console setup](operator_console.md). See [runtime verification](runtime_guide.md) and
[recovery operations](recovery.md) for component contracts.

## Startup configuration

Rebuild from this checkout before deploying. Protected API routes now require
configured expiring bearer credentials and explicit permissions. Without
`SMELT_OPERATOR_CREDENTIALS`, protected operations return 503; they do not become
public. See [operator authorization](operator_authorization.md) for its JSON
credential-record schema and permission names. Health and schema endpoints are public.

Historical startup verification on 2026-11-01 used `bash build.sh` and a new container with an isolated
data volume and a randomly assigned localhost port. Startup completed;
`GET /api/issues` returned HTTP 200 with `[]`, and `GET /openapi.json` returned
HTTP 200. The temporary container and its anonymous data volume were removed.

Verified image ID:
`sha256:7144c65f5af04785fce78a4ee0a6c1511484c310d734f65a9a348dd0550d3f6f`.
The source checkout was based on `a52e9ed0a1db2a7ccad31e5dc3ec8aa144d50d48`
with the pending hotloader rejection-handling changes included. Automonisaur
resolved to `1a300fd962f0dd9a81ac04f2f02b530e6cdc10bb`. This verifies API startup
against an empty database, not production authentication, existing-data migration,
backup/restore, or live agent execution.

## Configuration

The application does not automatically load `.env` files. Export variables for
host execution or pass them explicitly with Docker `-e`. `.env-example` is a
reference, not a file that is loaded automatically.

When upgrading from SIFH or SIF, replace each project setting's `SIFH_` or
`SIF_` prefix with `SMELT_` and preserve its value. Keep provider credentials
and standard environment variables under their existing names.

Before switching versions, stop admitting work, let active runs finish or stop
them through the existing deployment, and resolve uncertain executions while
that version can still identify its Docker resources. Stop the old API and
workers before starting SMELT because checkout locks and Docker ownership
labels use the new prefix. Rebuild the runtime and agent images as
`smelt_factory` and `smelt_agent`. Mount your existing database path and Docker
data volume by their current names to retain deployment data. The
`smelt-data` volume below is for new installations.

| Setting | Purpose | Default or requirement |
| --- | --- | --- |
| `SMELT_DB_PATH` | SQLite file location | Repository-root `history_vault.db`; use `/data/history_vault.db` with the volume below |
| `SMELT_IMAGE` | Image tag used by build/run helpers | `smelt_factory`; does not select the image in a literal `docker run` command |
| `SMELT_API_HOST` | Intended API listen address | `.env-example` specifies `0.0.0.0`; configured by `ApiConfig` |
| `SMELT_API_PORT` | Intended API listen port | `.env-example` specifies `8000`; configured by `ApiConfig` |
| `SMELT_TASK_TIMEOUT` | Docker execution timeout, seconds | `600`; finite and positive |
| `SMELT_CLEANUP_TIMEOUT` | Docker cleanup timeout, seconds | `10`; finite and positive |
| `SMELT_POLL_INTERVAL` | Configuration loader interval, seconds | `5`; finite and positive |
| `DOCKER_HOST` | Docker client endpoint | Inherited environment unless an explicit socket is supplied |
| `SMELT_OPERATOR_CREDENTIALS` | Secret JSON credential registry | Required for protected operations; no default credentials |
| `SMELT_OPERATOR_ORIGINS` | Additional allowed browser origins | JSON list, default `[]`; same-origin requests are permitted |
| `SMELT_OPERATOR_ALLOW_HTTP` | Explicit local HTTP boundary | Default `false`; production transport uses TLS |
| `SMELT_TLS_CERT_FILE` | TLS certificate path | Configure with the key path for HTTPS |
| `SMELT_TLS_KEY_FILE` | TLS private-key path | Retrieved through config from environment; keep secret material out of the image |

The execution and polling settings do not start workers. The API container needs
neither the Docker socket nor a writable mount of this repository. Model-client
configuration is under development and is not part of this API procedure.

## Deployment procedure

For a loopback-only development factory that can rebuild and relaunch itself,
run these commands from the checkout:

```sh
bash build.sh
bash run.sh
docker exec smelt-api bash /workspace/smelt/factory.sh rebuild
```

The last command starts a detached maintenance container. It builds both images,
checks the agent image through RPC, then relaunches the factory on the same port
with the same data volume. If the replacement cannot serve the API, the helper
restarts the previous factory container. Follow the rebuild while it runs with
`docker logs --follow smelt-api-rebuild`.

This launcher enables direct local access and mounts the Docker daemon socket
into the factory and its maintenance container. Access to that socket grants
control over the Docker host. Use the launcher on a trusted development machine.
Agent containers launched by the Docker RPC runner have no socket mount.

For a local console, publish the API on loopback and pass
`-e SMELT_OPERATOR_ALLOW_HTTP=true -e SMELT_PRINT_STARTUP_TOKEN=true` to
`docker run`. When the credential registry is unset, the API generates a
24-hour token at process startup and prints it once to container stdout.
Run `bash token.sh` to see the startup token for `smelt-api`. If the same
container has restarted, use the last token shown. Docker retains these
credentials in its logs, so use this option only for local development.

Run from the repository root with Docker running. Use the documented build helper:

```sh
bash build.sh
docker run -d --name smelt-api --restart unless-stopped -p 127.0.0.1:8000:8000 -e SMELT_DB_PATH=/data/history_vault.db -e SMELT_API_HOST=0.0.0.0 -e SMELT_API_PORT=8000 -e SMELT_OPERATOR_CREDENTIALS -e SMELT_TLS_CERT_FILE=/run/tls/certificate.pem -e SMELT_TLS_KEY_FILE=/run/tls/key.pem -v /path/to/certificate.pem:/run/tls/certificate.pem:ro -v /path/to/key.pem:/run/tls/key.pem:ro -v smelt-data:/data smelt_factory
```

The API binds inside the container; the published port binds only to the host's
loopback interface. Supply the certificate/key paths and load the credential JSON
from the host secret manager before this command. Credential values are passed
by environment name, never embedded in command arguments or the image. TLS is
required by default, proxy headers and access logs are disabled, and origin and
permission checks apply to direct API requests as well as browser requests.
Recovery additionally needs a configured host execution-stop service; credentials
alone cannot enable recovery or override unknown worker state.

On startup, the API initializes missing tables and supported schema upgrades.
The named volume retains the database when the container is replaced. Reuse the
existing volume name for an existing deployment; a different name creates a
different database. A persistent volume is not a backup.

Check startup and API access:

```sh
docker logs --tail 100 smelt-api
curl --fail --cacert /path/to/certificate.pem https://localhost:8000/health
curl --fail --cacert /path/to/certificate.pem https://localhost:8000/openapi.json
```

`/health` returns HTTP 200 when the worker is running and the scheduler is
enabled without blockers. An API-only deployment, paused scheduler, or
unavailable worker returns HTTP 503. Use `/openapi.json` to check API reachability.

These public endpoints establish availability/schema access. An API client must
send an Authorization Bearer header for protected routes; for example `/api/issues`
requires `audit.read`. Missing/expired/revoked credentials return 401, insufficient
permission or invalid transport/origin returns 403, and unavailable configuration
returns 503. Reload/restart the service after changing its secret environment to
rotate/revoke credentials. Do not pass tokens in URLs, commit them, or add them to
agent context. The browser interface uses the same backend checks.

For a self-contained TLS verification using synthetic credentials and isolated
state, run `PYTHONPATH=. python -m scripts.check_operator_api /path/to/new-evidence`.
Add `--docker` after `bash build.sh` to test the actual image. The helper generates
a fixture CA, verifies hostname/certificate trust, tests allowed/denied mutations,
revocation after reload, and missing-config refusal. It never exports bearer values,
and verifies container cleanup when using Docker. It does not start a model worker.

## Stop and replace

```sh
docker stop smelt-api
docker rm smelt-api
```

Rebuild and repeat the run command with the same data volume. Do not remove the
volume to update the application. Use [backup/restore](backup_restore.md) before
schema changes. Restore validates schema v2 without migrations; select compatible
application code before starting services against the restored database.

The dependency manifest follows automonisaur's default branch. Rebuilding may
fetch different upstream code; record the source commit and resulting image ID
for each verified deployment. Reverting an image does not revert its database.
