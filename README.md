# SMELT (Self-improving Model Execution Loop with Tests)

An agent orchestration harness for managing tasks, agents, and isolated subagents,
retaining execution evidence, and controlling proposed code and strategy changes.

SMELT provides the execution lifecycle around agents: task claims, protocol events,
verification boundaries, Git promotion, reflection, and recovery. It processes one
model task at a time. The planned browser interface is an operator console for
the harness. Host and container agent execution, durable scheduling, checked
promotion, supervised recovery, measured strategy comparison and backup/restore
have separate verification. Browser controls remain in progress.
See [PROJECT.md](PROJECT.md) for the evidence and limits of each milestone.

## Setup

Use Python 3.12 or newer and Git. From the repository root:

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements-dev.txt
PYTHONPATH=. .venv/bin/python -m scripts.init_vault
PYTHONPATH=. .venv/bin/python -m scripts.main
```

The API listens on port 8000; interactive API documentation is at `/docs`.
Set `SMELT_DB_PATH` to choose a database location. The default is
`history_vault.db` in the repository root. Initialization creates missing tables
and upgrades the original issue-status constraint while preserving records.
Other incompatible schemas require an explicit migration. Environment
variables must be exported by your shell; `.env-example` is a reference only.

```sh
curl http://localhost:8000/api/issues
curl -X POST http://localhost:8000/api/report-bug \
  -H 'Content-Type: application/json' \
  -d '{"title":"Task failed","description":"Observed failure","client_viewport":{"width":1920,"height":1080}}'
```

## Docker

```sh
bash build.sh
bash run.sh
```

`build.sh` builds the factory and agent images. `run.sh` starts the local console
on port 8000 and the supervised task scheduler when a provider and model are
configured. Open the console and click **Resume** to enable task admission.
`bash test.sh` opens an interactive development shell. See the
[runtime guide](docs/runtime_guide.md) for model configuration.

Run `bash stop.sh` to stop the factory, its rebuild helper, SMELT workers,
checks and test shells. Run `bash delete.sh` to stop and remove those
containers and remove the configured factory and agent image tags.
Both commands keep the database volume. Use the same environment settings
as for startup. Session workers and test shells are identified across the
Docker daemon, so these commands also affect other SMELT sessions on it.

Project settings use the `SMELT_` prefix. When upgrading, rename your exported
settings and preserve their values, especially the database path. Reuse your
existing Docker data volume. See the [deployment migration](docs/deployment.md#configuration).

## Components

- Follow the [automonisaur reuse and Config/Client conventions](docs/automonisaur.md)
  when adding code. Automonisaur is a runtime dependency from its default branch; its standard
  installation includes a large collection of integration dependencies.
- `core/database.py` owns schema upgrades and connection lifetimes; `core/vault.py`
  owns transactional signals, issue claims, votes, and session outcomes.
- `ui_backend/bridge.py` exposes issue creation/listing, votes, sessions, and audit reads.
- `core/gatekeeper.py` applies file replacements through GitPython. Opening a
  repository is the default; creating one requires `create=True`. It requires a
  clean checkout, rejects paths outside the repository and Git metadata, and
  restores files/index after ordinary write or commit failures. Callers must
  serialize access; this is not a security sandbox or a crash-safe transaction.
- `core/orchestrator_manager.py` executes Docker commands synchronously and keeps
  their status and output, enforces timeouts, and retries failed cleanup. Docker
  CLI access is required on the host running it; `ExecutorCore` provides async access.
- `core/critic.py` reads session evidence. `EvolutionEngine` requires an injected
  reflection provider; `HotLoaderModule` applies its persisted JSON configuration.
- `core/reflection_client.py` supplies bounded asynchronous pi analysis with
  exact-session evidence. It requires opt-in accepted snapshot mode; proposals
  remain inactive until separately evaluated and authorized. See
  [reflection analysis](docs/reflection_client.md).
- `core/strategy_activation.py` retains verified evaluations and complete accepted
  snapshots, supports exact restoration, and captures the strategy at task claim.
- `core/docker_rpc.py` supplies session-bound Docker RPC, bounded output/deadlines,
  and durable blockers for uncertain termination. Real offline lifecycle checks pass.

- `core/commit_service.py` links Git proposals and commit hashes to SQLite sessions.
  Interrupted PREPARED records retain recovery evidence and block new work.
- `core/recovery.py` reconciles Git evidence, fails stopped sessions, and explicitly
  requeues eligible issues. See [recovery operations](docs/recovery.md).
- `core/coordinator.py` processes one issue through an injected runner, optional
  gatekeeper proposal, session-scoped reflection, and configuration reload.

The [browser operator console](docs/operator_console.md) supports task/goal
submission, live audit, source review, scheduling and verified recovery. Run
`PYTHONPATH=. python -m scripts.run_host` on the configured Docker host for the
combined API and worker. The image runs the API and includes Python dependencies and Git;
it does not include a `pi` agent or Docker CLI. `PROJECT.md` distinguishes verified
phase refactors from features that still need to be built or tested.

Use the [backup/restore guide](docs/backup_restore.md) for host-owned consistent
capture, required Git revision retention and isolated restoration. Restore does
not start services or resolve interrupted attempts automatically.

## Verification and contributions

```sh
PYTHONPATH=. .venv/bin/python -m unittest discover -s tests -v
PYTHONPATH=. .venv/bin/python -m scripts.test_vault_write
```

Tests use temporary databases/repositories and mock Docker subprocesses. Follow
`AGENTS.md`, add regression coverage for behavior changes, and keep generated
repositories and runtime data out of source control.
