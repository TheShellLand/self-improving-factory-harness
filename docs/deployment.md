# API deployment configuration

This guide covers the Self Improving Factory Harness (SIFH) operator API.
The API image serves the browser dashboard. To start its model worker and
scheduler, use the native Docker-host entry point described in
[operator console setup](operator_console.md). See [runtime verification](runtime_guide.md) and
[recovery operations](recovery.md) for component contracts.

## Startup configuration

Rebuild from this checkout before deploying. Protected API routes now require
configured expiring bearer credentials and explicit permissions. Without
`SIFH_OPERATOR_CREDENTIALS`, protected operations return 503; they do not become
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

Migration from SIF: rename every project `SIF_*` setting to `SIFH_*`, retaining
its value. Legacy names are no longer read. Rebuild as `sifh_runtime` and replace
the old container using the new settings. Keep the existing database path and
Docker volume: for example, an existing `sif-data` volume must still be mounted
as `sif-data`, rather than using the new-installation `sifh-data` example below.
Container names are operator-selected; stop the actual old container before
starting its replacement. Provider credential names are unchanged.

| Setting | Purpose | Default or requirement |
| --- | --- | --- |
| `SIFH_DB_PATH` | SQLite file location | Repository-root `history_vault.db`; use `/data/history_vault.db` with the volume below |
| `SIFH_IMAGE` | Image tag used by build/run helpers | `sifh_runtime`; does not select the image in a literal `docker run` command |
| `SIFH_API_HOST` | Intended API listen address | `.env-example` specifies `0.0.0.0`; configured by `ApiConfig` |
| `SIFH_API_PORT` | Intended API listen port | `.env-example` specifies `8000`; configured by `ApiConfig` |
| `SIFH_TASK_TIMEOUT` | Docker execution timeout, seconds | `600`; finite and positive |
| `SIFH_CLEANUP_TIMEOUT` | Docker cleanup timeout, seconds | `10`; finite and positive |
| `SIFH_POLL_INTERVAL` | Configuration loader interval, seconds | `5`; finite and positive |
| `DOCKER_HOST` | Docker client endpoint | Inherited environment unless an explicit socket is supplied |
| `SIFH_OPERATOR_CREDENTIALS` | Secret JSON credential registry | Required for protected operations; no default credentials |
| `SIFH_OPERATOR_ORIGINS` | Additional allowed browser origins | JSON list, default `[]`; same-origin requests are permitted |
| `SIFH_OPERATOR_ALLOW_HTTP` | Explicit local HTTP boundary | Default `false`; production transport uses TLS |
| `SIFH_TLS_CERT_FILE` | TLS certificate path | Configure with the key path for HTTPS |
| `SIFH_TLS_KEY_FILE` | TLS private-key path | Retrieved through config from environment; keep secret material out of the image |

The execution and polling settings do not start workers. The API container needs
neither the Docker socket nor a writable mount of this repository. Model-client
configuration is under development and is not part of this API procedure.

## Deployment procedure

Run from the repository root with Docker running. Use the documented build helper:

```sh
bash build.sh
docker run -d --name sifh-api --restart unless-stopped -p 127.0.0.1:8000:8000 -e SIFH_DB_PATH=/data/history_vault.db -e SIFH_API_HOST=0.0.0.0 -e SIFH_API_PORT=8000 -e SIFH_OPERATOR_CREDENTIALS -e SIFH_TLS_CERT_FILE=/run/tls/certificate.pem -e SIFH_TLS_KEY_FILE=/run/tls/key.pem -v /path/to/certificate.pem:/run/tls/certificate.pem:ro -v /path/to/key.pem:/run/tls/key.pem:ro -v sifh-data:/data sifh_runtime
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
docker logs --tail 100 sifh-api
curl --fail --cacert /path/to/certificate.pem https://localhost:8000/healthz
curl --fail --cacert /path/to/certificate.pem https://localhost:8000/openapi.json
```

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
docker stop sifh-api
docker rm sifh-api
```

Rebuild and repeat the run command with the same data volume. Do not remove the
volume to update the application. Use [backup/restore](backup_restore.md) before
schema changes. Restore validates schema v2 without migrations; select compatible
application code before starting services against the restored database.

The dependency manifest follows automonisaur's default branch. Rebuilding may
fetch different upstream code; record the source commit and resulting image ID
for each verified deployment. Reverting an image does not revert its database.
