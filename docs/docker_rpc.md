# Docker RPC lifecycle acceptance contract

This contract defines the Phase 9 transport milestone. `DockerRpcClient` implements
the RPC transport and has real offline lifecycle evidence. Failure modes
are tested with injected Docker responses. Real-daemon fault injection, production
recovery integration, and container inference remain pending.
See [runtime setup](runtime_guide.md) for existing helpers and
[pi RPC semantics](pi_client.md) for the supported host protocol.

## Ownership and isolation

The host owns container creation, identity, deadlines, event persistence, and
termination. Persist a session-to-container identity before starting execution,
so a host restart can discover and stop the exact child. Use a unique container
name and host-selected labels; never accept identity from model output. Record
the resolved image ID as execution evidence.

The child runs as an unprivileged user by default. Both worker modes omit the
Docker socket, parent checkout mounts, and host pi configuration directories.
The host can enable Bash for dependency installation. Tools are disabled by default.
Extensions, skills,
templates, themes, and session persistence stay disabled. The host selects
network access required by the provider; offline checks retain networking disabled.

A config class retrieves explicitly selected provider credentials from the host
environment. Forward only those names, preserving values exactly. Missing required
credentials fail before execution. Do not inherit the entire environment or
record credential values in argv, manifests, observations, or diagnostics.

## Transport and budgets

Use an interactive, non-TTY transport with separate stdin, stdout, and stderr.
TTY allocation must not merge diagnostics with JSONL protocol records. Stream
stdin requests and stdout responses concurrently, and drain stderr concurrently
with bounded retention. Handle partial records and split UTF-8 sequences without
assuming each read is a complete event.

Reuse the host client's response matching, structured-result validation, and
settlement rules. A successful command acknowledgment or `agent_end` cannot
complete an issue. Require the final successful assistant message and
`agent_settled`, then validate the structured result before returning it.

Configuration must bound record bytes, total stdout bytes, retained stderr bytes,
event count, execution time, and cleanup time. Reject nonpositive or nonfinite
limits before creating a container. Specify whether each overflow aborts or
truncates: protocol and event overflows abort; retained diagnostics may truncate
with an explicit marker. Continue draining diagnostics without growing memory.
The execution deadline includes container creation and startup; cleanup has its
own bounded deadline. Image acquisition is a separate setup operation.

Persist events through the existing session-linked recorder. Host-assigned issue
and session IDs remain authoritative. Failed storage aborts execution and starts
cleanup; events already written remain available. Receipt intervals are not
measurements of source-to-host latency.

## Termination and recovery

Every path after container creation attempts cleanup, including startup failure,
protocol error, provider failure, timeout, callback failure, and cancellation.
Cancellation must allow bounded cleanup to run before propagating. Closing the
Docker CLI process or observing its exit does not prove the container stopped.

Inspect the exact container through the host Docker client, terminate it if
needed, and confirm it is stopped or absent before declaring termination proven.
Retain exit status and cleanup evidence, then remove the container. Bound retries.
An unreachable daemon, failed inspection, or exhausted cleanup deadline means
termination is uncertain, not successful.

Uncertain termination must retain a durable execution blocker across restarts.
Do not let an ordinary FAILED session release admission while its child may still
run. Integration must either preserve the unresolved RUNNING claim or introduce
an equivalent durable blocker checked by claims and recovery. This requires
coordinator integration; raising an ordinary runner exception alone is inadequate.
Only the production stop verifier may clear uncertainty through the existing
operator-authorized recovery workflow. Never infer termination from record age.

## Verification evidence

Transport tests must cover fragmented records, malformed JSON, mismatched reply
IDs, early disconnect, provider failure, output overflow, storage failure, and
settlement ordering. Lifecycle tests must cover cancellation during creation,
startup, inference, and cleanup, plus daemon unavailability and failed removal.
Verify both bounded completion and retained evidence, including claim blocking
when termination is uncertain.

Run the documented agent build and offline RPC helpers before a real-container
integration check. Verify mounts, user, environment names, and container identity
without printing secrets. Demonstrate successful RPC, timeout, and cancellation
against actual containers and confirm no child remains running afterward.
Finally run one submitted issue with retained events and a validated final result,
without code promotion. Record source revision, image ID, session ID, outcomes,
and cleanup verification. Mocked tests and offline get_state alone do not satisfy
this live milestone.

## Current implementation

Use `DockerRpcRunner(vault, DockerRpcConfig(...))` as the coordinator runner.
It constructs a single-use client for each claimed session and persists pi events
through `PiRunner`. No repository or Docker socket is mounted. The configured
image must already exist. Network defaults to `none`; select an appropriate
network explicitly for inference. `credential_names=("PROVIDER_API_KEY",)` forwards
only those variables to the child, with exact values retrieved inside the config.
Host pi configuration and stored authentication are not forwarded.

To let a worker install dependencies during a run, set
`SMELT_AGENT_ALLOW_SHELL=true` on the orchestrator or pass `allow_shell=True`
to `DockerRpcConfig`. This enables pi's Bash tool inside the worker. Set
`SMELT_AGENT_NETWORK` or pass `network=` to select a Docker network with access
to the package registries and model provider you use. For example:

```sh
export SMELT_AGENT_ALLOW_SHELL=true
export SMELT_AGENT_NETWORK=bridge
```

The worker can use `pip install` in its virtual environment or
`npm install -g` in its user-owned prefix. Installed commands are on the
worker's PATH and disappear when the container is removed. Shell commands and
package code can access credentials forwarded to that worker. Keep only the
credentials it needs in the container.

For Debian system packages, set `SMELT_AGENT_ALLOW_APT=true` on the
orchestrator or pass `allow_apt=True` to `DockerRpcConfig`. This enables
Bash and runs the worker as root inside its disposable container so it can
run `apt-get update && apt-get install -y <package>`. Select a network
that reaches your Debian mirrors, such as `SMELT_AGENT_NETWORK=bridge`.
Package availability depends on the image's Debian repositories and
architecture. Installations are discarded when the worker is removed.

The inherited record/event/time limits apply; `max_output_bytes` defaults to
16 MiB of stdout per operation. All protocol overflows abort. Stderr is drained
with zero retention. Cleanup records the observed running/exit state when inspect
succeeds, removes the child, and requires successful absence inspection. A confirmed
create plus proven absence permits STOPPED. Failed/interrupted creation or uncertain
cleanup records UNCERTAIN and raises `ExecutionUncertain`, preserving the
coordinator's RUNNING claim. Claims also inspect the durable Docker table so an
incorrectly finalized session cannot release admission. There is no automatic
uncertainty-clearing shortcut; supervised attempts use the separate authenticated
[execution-stop recovery](execution_stop.md) path.

After building the agent, run:

```sh
PYTHONPATH=. python -m scripts.check_docker_rpc /path/to/new-evidence --lifecycle
```

This performs real offline RPC, then exercises timeout and cancellation by
deliberately stalling the host after successful RPC, and verifies STOPPED for each
child. It saves a separate vault and evidence export. It never invokes a model.

To use an existing pi `models.json` with Docker workers, set the following on
the process running `DockerRpcRunner`, using your provider and model IDs:

```sh
export SMELT_PI_MODELS_PATH="$HOME/.pi/agent/models.json"
export SMELT_PROVIDER=my-provider
export SMELT_MODEL=my-model
export SMELT_AGENT_CREDENTIAL_NAMES=MODEL_API_KEY
export SMELT_AGENT_NETWORK=bridge
```

Export the referenced credential separately. For multiple credentials, supply a
comma-separated list of names. The worker receives only the selected file and
credential variables. Pi reads the original provider and model settings from
that file. If the orchestrator runs in a container, the file path must be
readable inside that container. These settings apply to the Docker RPC
orchestrator. The API and web console do not launch workers by themselves.

For a generated OpenAI-compatible definition, use `DockerProviderConfig` and pass it
as `provider_config` to `DockerRpcConfig` with the matching provider/model.
It requires a base URL without embedded credentials and an environment credential
name. Config classes retrieve the exact environment value; only the name is
passed in Docker argv and referenced in the copied `models.json`. The file
contains one text model and bounded token limits, with thinking disabled. It
copies no host configuration or stored authentication and is removed with the
child. Credentials remain required from the environment even for a local server
that accepts a harmless placeholder value.

After building the agent, run one live issue in a new evidence directory:

```sh
PYTHONPATH=. python -m scripts.check_live_container /tmp/new-live-evidence \
  --provider local-provider --model available-model \
  --base-url http://model-host:11434/v1 --credential-name MODEL_API_KEY
```

Set `MODEL_API_KEY` in the invoking environment. The helper retains failed and
successful attempt evidence, source hashes, the declared provider definition,
child identity and session-linked events. It requires summary `42`, no proposal
and verified cleanup. It does not promote code or measure one-way event latency.
