# Runtime and verification guide

## Environment

Use the project root as the working directory and `PYTHONPATH=.` for local module
execution. Python 3.12+ and Git are required. Install runtime dependencies with
your configured interpreter's `-m pip install -r requirements.txt`; use
`requirements-dev.txt` for tests. Activate a virtual environment first. Agents
using PyCharm must follow the python-tools skill to select its configured SDK.

`SMELT_DB_PATH` selects the SQLite database; the default is the project-root
`history_vault.db`. The application does not automatically load `.env` files.
Configuration classes read defaults at construction. `SMELT_API_HOST` and
`SMELT_API_PORT` configure the server; `SMELT_TASK_TIMEOUT`, `SMELT_CLEANUP_TIMEOUT`,
and `SMELT_POLL_INTERVAL` configure execution, cleanup, and configuration polling
in seconds. See `.env-example` and [reuse conventions](automonisaur.md).
`python -m scripts.init_vault` creates missing tables without resetting records.
Initialization upgrades the original issue-status constraint and adds audit/link
tables without removing existing records. Other incompatible schemas require an
explicit migration.

## Docker lifecycle

See [deployment configuration](deployment.md) for persistence, environment
settings, replacement procedures, and startup configuration.

With Docker Engine 26+ running:

1. Run `bash build.sh` to build `smelt_factory` and `smelt_agent`.
2. Export `SMELT_PROVIDER`, `SMELT_MODEL`, and the
   [Docker worker provider settings](docker_rpc.md#current-implementation).
3. Run `bash run.sh` and open the console at `http://localhost:8000`. Click
   **Resume** to enable the scheduler. The factory launches agents on demand.

You can also run `bash test.sh` for an interactive verification shell.

For the API alone with persistent storage:

```sh
docker run --rm -p 8000:8000 -e SMELT_DB_PATH=/data/history_vault.db \
  -v smelt-data:/data smelt_factory
```

The image includes Python, Git, Bash, and the application dependencies. Its
default command starts the API. A host orchestrator needs Docker CLI access and
access to the Docker daemon; child containers do not receive the Docker socket.
The image does not bundle pi. A host RPC client is available; see
[pi client](pi_client.md). The separate [Docker RPC client](docker_rpc.md) has
offline lifecycle verification and a separate live inference helper. Supervised
recovery uses durable identities and a launch fence; see the respective guides.

## Verification

### Agent image

Build the agent image with `bash scripts/build_agent.sh`. The helper bypasses
Docker's build cache so the Dockerfile installs pi's current npm `latest` release
on every build. It applies the image tag after the offline RPC smoke test passes.
Pass `--no-cache` when building `Dockerfile.agent` directly with Docker.

`SMELT_AGENT_IMAGE` overrides the default tag, `smelt_agent`. The image contains
Node 24 and pi, runs as the unprivileged `node` user in `/workspace`, and defaults
to RPC mode with tools, extensions, skills, templates, themes, and session
persistence disabled. It contains no parent checkout or provider credentials.

Check the installed version without network access:

```sh
docker run --rm --network none smelt_agent --version
bash scripts/check_agent_rpc.sh
```

The RPC helper sends `get_state`, checks the matching successful response, and
terminates the child. It enforces a 15-second child deadline and a 1 MiB output
budget, runs with networking disabled, and returns nonzero on protocol failure.
The container is removed on exit. Docker image startup/pull time is outside the
child deadline. `SMELT_AGENT_IMAGE` selects the image for both helpers.

These checks do not establish model execution. Check the host Docker RPC transport
and its timeout/cancellation cleanup with
`PYTHONPATH=. python -m scripts.check_docker_rpc /path/to/new-evidence --lifecycle`.
This retains an isolated vault and JSON evidence and requires verified STOPPED
outcomes. See the Docker RPC guide for credential forwarding and output limits.
The factory launches the agent image for each admitted task.

Using the configured Python interpreter:

```sh
PYTHONPATH=. python -m unittest discover -s tests -v
PYTHONPATH=. python -m scripts.test_vault_write
```

Tests use disposable state and mock Docker execution. The coordinator integration
test uses a deterministic runner, real temporary Git, and real temporary SQLite.
It does not prove the live autonomous loop is operational. Live container issue
execution, supervised recovery and durable scheduling have separate real checks;
live strategy comparisons and browser operation have retained checks described
in PROJECT.md. Run `PYTHONPATH=. python -m scripts.run_host` for the combined
authorized API and fenced worker; see [operator console setup](operator_console.md)
for required environment settings and the real Chrome verification helper.
The [reflection client](reflection_client.md) and host
PiRunner adapter exist; see
[pi client verification](pi_client.md) for its separate live arithmetic check.

## Signal integration

The host PiClient uses `pi --mode rpc`. PiRunner can persist protocol events as
session-linked observations when supplied the coordinator vault. The internal `SignalPulse` envelope
validates identity, timestamps, action types, and viewport metadata. The executor
requires host-selected argv; it does not map the pi wire protocol itself. Runner
and pipeline outcomes are recorded as distinct RESULT signals.

## Git proposals

Use `GatekeeperVault` to apply file proposals. Open existing repositories by
default; pass `create=True` explicitly for new repositories. Use temporary
directories for tests. A clean checkout and service-owned repository are required.
Managed promotion and recovery share a bounded repository lock; exclude unrelated
host writers. Validation and rollback cover ordinary exceptions, not unmanaged writers,
process termination, or filesystem failure during recovery.

CommitService records PREPARED before applying a proposal and APPLIED/FAILED
afterward. It requires configured isolated proposal verification by default; see
[verified promotion](proposal_verification.md). A remaining PREPARED record must be reconciled against Git; do not
retry it blindly. Cancellation leaves a RUNNING session to prevent overlapping
work. The recovery service requires a host verifier that confirms both the parent
task and child execution have stopped. Mutating recovery routes additionally
require configured operator credentials; they are disabled in the default
API until the host supplies its recovery adapter. For supervised execution, use
`ExecutionSupervisor` with a stable `SMELT_HOST_ID`, pass it to `Coordinator`,
and construct `RecoveryService` with `ExecutionStopClient(supervisor)`.
See [execution-stop verification](execution_stop.md) for identity and fence rules.
No automatic recovery daemon is implemented. The authenticated recovery UI is
available through the [operator console](operator_console.md); the native host
entry point supplies the required stop verifier and recovery adapter.
See [recovery operations](recovery.md) for evidence checks and the recovery order.
