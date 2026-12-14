# SMELT (Self-improving Model Execution Loop with Tests): specification and phase progress

## Objective

Build SMELT (Self-improving Model Execution Loop with Tests), an orchestration harness for agent
and subagent management. The harness owns task claims, execution lifecycle,
isolated execution, evidence, verification, code promotion, and recovery. Agents
perform the work within those boundaries. Reflection uses execution outcomes to
propose strategy updates and improvements to the harness's source code. Human input,
issue prioritization, and observation should ultimately happen through a web UI.
The harness should process one model task at a time and preserve evidence for
every change. Terminal commands remain appropriate for development and setup.

## Architectural decisions

- **Reuse automonisaur first:** inspect its existing functions and classes before
  adding an implementation. Import suitable functionality directly. When an
  existing helper cannot preserve SMELT's behavior, document the reason for a local
  implementation. Prefer objects, separate configuration into `*Config` classes,
  and put connections to external systems in `*Client` classes.
- **Environment credentials:** tokens, keys, secrets, and passwords must come
  from environment variables, never source-code defaults. Config classes own
  retrieval. Preserve secret values exactly; use `os.getenv` for credentials
  rather than helpers that trim strings or coerce booleans. No credential-backed
  model client is implemented yet.
- **Distributed sandboxes:** a parent host manages sibling Docker containers.
  Only the parent needs Docker daemon access; child runners do not receive its
  socket or write access to the parent checkout.
- **Agent protocol:** the host agent adapter uses `pi --mode rpc`. The internal
  signal model is separate from that wire protocol. Container integration is verified in Phase 9.
- **Git gatekeeper:** agents submit structured file replacements and commit
  messages. The parent applies them through `GatekeeperVault` and GitPython.
  This role is required for autonomous source changes; it is not an optional
  logging utility. No agent-supplied shell command performs parent Git operations.
- **SQLite vault:** stores issues, sessions, signals, commit outcomes, and strategy
  updates. Git stores code history; SQLite links changes to execution context.
- **Perspective:** preserve browser viewport data; default sandbox viewport is
  1920 × 1080. Visual observations are optional and do not imply image analysis.
- **Learning:** current updates are JSON configuration/prompt values. They do not
  train or modify model parameters.

## How to read progress

`[x]` means implemented and verified at the scope described; `[ ]` means work or
verification remains. Check off tasks only when tool results support completion.
Tasks in earlier phases that point to later phases track the same remaining work;
update both when that work is verified. Passing injected-provider tests does not
establish live agent performance. All phases follow the automonisaur reuse,
config/client, and environment-credential rules above.

## Automonisaur refactor

The first refactor introduces `DatabaseConfig`, `DockerConfig`, `GitConfig`,
`ApiConfig`, and `HotLoaderConfig`, alongside the existing `SandboxConfig`.
`DatabaseClient` owns SQLite connections and migrations; all database services
use it. `DockerClient` owns container execution and cleanup. `GitClient` owns
the existing gatekeeper behavior. `ApiApplication`, `ApiServer`, and
`VaultInitializer` own application setup and lifecycle.

Environment defaults reuse automonisaur's `environ` helper. The dependency follows
upstream's default branch. The inspected and tested revision was
`1a300fd962f0dd9a81ac04f2f02b530e6cdc10bb`. That revision has no
SQLite, Docker, or Git client. Its subprocess `Run` helper calls `communicate()`
without a timeout, so the Docker client retains bounded subprocess handling.
See `docs/automonisaur.md` for the reuse decisions and development rules.

Existing names `GatekeeperVault` and `DockerOrchestrationEngine`, plus database
and application factory functions, remain compatibility entry points.
This refactor does not implement the unfinished live-agent features below.

## Phase tasks

### Phase 0 — Project setup and specification

- [x] Add dependency manifests and a runnable API entry point.
- [x] Build the API Docker image and verify its HTTP endpoint.
- [x] Make shell helpers and host paths portable across checkout locations.
- [x] Document local setup and verification commands in `README.md`.
- [x] Refactor settings into config classes and connections into client classes,
  reuse automonisaur's environment helper, and document reuse decisions.

Evidence: `tests/test_configuration.py`, successful `bash build.sh`, and the
container API smoke check. Keep setup instructions aligned with later changes.

### Phase 1 — Signals and component boundaries

- [x] Validate signal UUIDs, Unix timestamps, action types, JSON payloads,
  positive viewport dimensions, and optional visual state.
- [x] Validate and persist observer telemetry.
- [x] Delegate executor calls to real execution logic instead of fabricated IDs.
- [x] Map pi RPC events to session-linked signals (Phase 8; simulated transport verified).
- [x] Measure live event latency (Phase 8); the former sub-50 ms claim remains unsupported.

Evidence: `tests/test_signaling_contract.py`, `tests/test_vault.py`, and
`tests/test_executor.py`.

### Phase 2 — Vault and issue lifecycle

- [x] Close connections explicitly and initialize tables without resetting data.
- [x] Upgrade the original issue-status constraint through a versioned migration.
- [x] Record issue creation and its INPUT signal in one transaction.
- [x] Implement priority votes, exclusive issue claims, and terminal session/issue states.
- [x] Block new claims while a RUNNING session or PREPARED proposal remains unresolved.
- [x] Preserve interrupted attempts and require explicit recovery and retry.
- [x] Reject retries when an attempt has applied or unresolved Git work.
- [x] Connect a production execution-stop verifier (Phase 14).
- [x] Implement and exercise backup/restore procedures (Phase 14).

Evidence: `tests/test_vault.py` and `tests/test_recovery.py`, including migration,
rollback, concurrent claims, recovery audit, and evidence-storage upgrades.
Migration supports the repository's original schema, not arbitrary external
variants. The checked-in DB changes only when initialization is explicitly run
or the API starts against it.

### Phase 3 — Docker orchestration

- [x] Construct explicit argv with viewport settings.
- [x] Capture output and exit codes, enforce execution timeouts, and retry cleanup.
- [x] Expose synchronous execution to async callers through a worker thread.
- [x] Verify the built API runtime separately from mocked Docker tests.
- [x] Package pi and its dependencies in an agent image (Phase 9).
- [x] Connect bidirectional RPC and bounded streaming output (Phase 9; offline real-container verification).
- [x] Confirm child termination on cancellation (Phase 9; offline real-container verification).

Evidence: `tests/test_orchestration.py`, `tests/test_executor.py`, and Docker/API
smoke checks. The current image contains Python, Git, Bash, and the API, but no
pi or Docker CLI.

### Phase 4 — Gatekeeper and code audit

- [x] Require explicit `create=True` when creating a Git repository.
- [x] Require a clean checkout and validate proposed paths, including symlink checks.
- [x] Restore files and index state after ordinary write or commit failures.
- [x] Record PREPARED intent before Git writes and APPLIED/FAILED outcomes with
  commit hashes and session IDs.
- [x] Block further proposals until interrupted PREPARED intent is reconciled.
- [x] Retain repository, branch, base revision, message, and content-hash evidence.
- [x] Verify applied commits or unchanged checkouts during read-only recovery;
  leave dirty, unrelated, ambiguous, or evidence-free proposals unresolved.
- [x] Preserve successful commits if subsequent reflection fails.
- [x] Verify proposed code in isolation before promotion (Phase 10).
- [x] Protect application and recovery against concurrent managed filesystem writers using a shared bounded repository lock.
- [x] Connect production operator authorization and execution-stop adapters (Phase 14).

Evidence: `tests/test_gatekeeper.py`, `tests/test_coordinator.py`, and
`tests/test_recovery.py`, including crash injection, content mismatch, and no-op
reconciliation. Git and SQLite are not one atomic transaction. The gatekeeper
is not an OS sandbox; deployment ownership must exclude unmanaged writers.
`CheckoutLockClient` serializes proposal capture, application (including PREPARED
and outcome storage), and recovery inspection/transitions through a reentrant
POSIX file lock in the common Git directory. Five lock tests cover competing
threads/processes, bounded refusal, nested operations, symlink refusal, and
recovery-versus-write races without changing parent files/index on refusal.

### Phase 5 — Human interface and audit API

- [x] Validate and persist bug reports, viewport data, and priority votes.
- [x] Expose issues, including terminal states, sessions, and audit records.
- [x] Expose pending recovery inspection and proposal/session recovery and retry routes.
- [x] Disable recovery mutations with 503 until host recovery and authorization
  callbacks are supplied; do not trust a user-supplied actor.
- [x] Expose interactive API documentation at `/docs`.
- [x] Build the browser dashboard, chat/report form, and task selection controls (Phase 13).
- [x] Build browser recovery controls (Phase 13).
- [x] Implement production authentication and deployment policy (Phase 14; execution-stop integration remains separate).

Evidence: `tests/test_ui_bridge.py`, console/API tests and the retained Phase 13
real Chrome workflow below.

### Phase 6 — Reflection and configuration loading

- [x] Provide an injectable reflection interface using issue and exact-session evidence.
- [x] Deduplicate session-scoped updates and version them transactionally with
  a REFLECTION signal.
- [x] Load configuration by insertion ID so equal timestamps do not skip updates.
- [x] Connect a real analysis client (Phase 12; live comparison verified below).
- [x] Evaluate drift and measure strategy quality (Phase 12).
- [x] Handle invalid legacy updates without silently losing later records (Phase 12).

Evidence: `tests/test_convergence.py` and `tests/test_coordinator.py`.
Invalid updates remain stored and receive rejection observations before the loader
continues to later rows. Restart rebuilds configuration and records rejections again.
Correct an invalid update by appending a replacement, not editing processed rows.
The legacy batch
API leaves deduplication to its caller; the coordinator uses session-scoped reflection.

### Phase 7 — Convergence and autonomy

- [x] Implement `Coordinator.run_once()`: claim an issue, load configuration,
  invoke an injected runner, record evidence, apply successful proposals through
  the gatekeeper, reflect, reload, and finish the session/issue.
- [x] Prevent failed executions from applying code proposals.
- [x] Mark ordinary exceptions FAILED and retain RUNNING claims on cancellation.
- [x] Test the flow using a deterministic runner, real temporary SQLite, and real
  temporary Git, including failure and missing-gatekeeper behavior.
- [x] Connect the pi runner and model configuration (Phase 8); live issue verification remains below.
- [x] Add durable scheduling and production recovery (Phases 11 and 14).
- [x] Connect human controls and demonstrate a live browser-operated workflow (Phase 13).

Evidence: `tests/test_coordinator.py`. The coordinator is a library, not an
automatically started daemon; local tests do not establish live autonomy.

### Phase 8 — Live agent client

- [x] Inspect automonisaur for reusable agent/protocol functionality and record the choice.
- [x] Add a config class for the pi executable, model/provider selection, timeouts,
  and environment-based credentials.
- [x] Build a client for the actual `pi --mode rpc` protocol.
- [x] Connect the client to the coordinator's runner interface.
- [x] Map protocol events to session-linked signals.
- [x] Validate structured results and file proposals before returning them to the coordinator.
- [x] Test malformed output, disconnects, and agent failure without inventing success.
- [x] Process one issue with a live agent and retain its events and final result.
- [x] Ensure agent loops continuously until `/goal` state requirements are met before declaring a multi-step goal
  completed.
- [x] Add bounded text and source goal runners with host-selected verifiers, durable state and retained iterations; the browser `/goal` operator interface is verified in Phase 13.
- [x] Distinguish goal deadline expiry from transport/storage timeouts, and verify cleanup, final-summary revalidation, verifier rejection, and no-progress stopping with injected runners.
- [x] Add opt-in durable text-goal admission and versioned progress tied to active claims, rejecting duplicate starts and stale updates with atomic audit writes.
- [x] Demonstrate live text-goal correction across two iterations with durable host verification and retained pi events using `scripts.check_live_pi --goal`.
- [x] Define host-owned goal completion, bounded iteration, and verification acceptance criteria
  in [the goal completion contract](docs/goal_completion.md).
- [x] Measure and record live event latency.
- [x] Define the [live event latency measurement protocol](docs/event_latency.md), distinguishing receipt intervals from source-to-host latency and specifying clock and evidence requirements.
- [x] Bound host pi event callbacks per operation with a configurable event limit and cleanup on overflow; Docker streaming is verified in Phase 9.
- [x] Record monotonic host receipt elapsed times and inter-event intervals; covered by `tests/test_pi_events.py`.
  These host-only measurements are separate from the instrumented transport results below.

Source-to-host measurement passed on 2026-11-14 with opt-in source instrumentation
in pi 1.4.0 and five monotonic clock calibrations before and after a live container
run. Session `f8b90030-44fc-48ee-b661-fb5a58157b27` returned `42` and retained
156 events: 70 usable, 86 ambiguous within clock uncertainty, zero missing and zero
negative. Clock uncertainty was ±26.356 ms; the usable population's median point
estimate was 28.790 ms, p95 34.681 ms and maximum 36.287 ms. Its corresponding
p95 upper bound was 61.037 ms, so this does not validate sub-50 ms transport.
Raw events/calibrations, source hashes, image identity and read-only analysis are
in `/tmp/sifh-live-latency-retry-20261114/{vault.db,evidence.json,latency.json}`.
The prior timed-out provider run remains separately retained and analyzed in
`/tmp/sifh-live-latency-20261114`: 36 events, 16 usable and 20 ambiguous.
The metric runs from the pi process's RPC emission interceptor to complete host
JSONL record availability; it includes instrumentation and host backpressure,
not provider inference latency. Seven measurement tests and all 226 tests pass.

Container execution follows in Phase 9; verified code promotion requires Phase 10.

Live check attempted 2026-11-01 through `scripts/check_live_pi.py`: pi 1.4.0
selected `ollama_gpu_1080ti_tailscale` / `local`, but the provider timed out on
all retries. The failed session and 36 protocol events were retained locally at
`/tmp/sif-live-check-20261101`.

After reconnecting Tailscale, the same check succeeded on 2026-11-01 using
`ollama_gpu_1080ti_tailscale` / `local` (Ollama reports `local:latest`, based on
`gemma4:12b`). Session `414c060a-05d4-4c9e-a026-5081c98d3fa2` completed with
summary `42`, a CLOSED issue, and 762 retained pi events in
`/tmp/sif-live-check-20261101-retry/{vault.db,evidence.json}`. Total run time was
45.265 seconds; this is not a measurement of individual event latency. The
coordinator used a no-op reflection provider and no code-promotion service.

Configuration evidence: `tests/test_pi_config.py` covers defaults, environment
settings, explicit overrides, invalid values, and exact credential inheritance.

Live text-goal check on 2026-11-09: session
`ca7b6ce8-5b75-4759-a380-8e45bb47c9bb` rejected the deliberately incorrect first
draft and verified the corrected summary `42`. It retained 901 pi events and
versioned host decisions in `/tmp/sifh-live-goal-20261109/{vault.db,evidence.json}`
and completed in 80.122 seconds. This demonstrates the text-only loop, not source
verification, a `/goal` operator interface, or event transport latency.

Live source-goal correction passed on 2026-11-14: session
`83c2b173-1fa6-4cb0-8e70-f1ab2e514f28` rejected its first proposal through an
actual isolated check, verified the corrected second proposal, and promoted exact
commit `4b19d823af64caeab31b75754029260afccca7c8` in a disposable repository.
`SourceGoalRunner` reuses the bounded loop, restricts source context and replacements
to a host allowlist, stores immutable verifier policy identity/limits and preserves
every Docker invocation. Goal state remains RUNNING after candidate verification
until the coordinator confirms exact checked promotion, then becomes VERIFIED.
Evidence is retained in `/tmp/sifh-live-source-goal-retry-20261114`; the preceding
malformed fenced-JSON attempt remains FAILED in `/tmp/sifh-live-source-goal-20261114`.
Seven source-goal tests plus invocation-history and changed-daemon cleanup tests
pass with all 236 regressions. `/goal` admission and browser controls remain below.

Client evidence: `tests/test_pi_client.py` and a successful real pi 1.4.0
`get_state` check through `scripts/check_pi.py`. See `docs/pi_client.md` for the
supported operations and remaining integration limits.

Structured-result evidence: `tests/test_pi_result.py` verifies strict result
types, duplicate-key and non-finite-number rejection, proposal consistency, and
path checks through `PiClient.run_structured()`. `PiRunner` connects this result
to the coordinator; parsing does not verify code correctness or apply proposals.

Runner evidence: `tests/test_pi_runner.py` exercises `PiRunner` through the
coordinator with temporary SQLite and mocked inference, including invalid output,
provider failure, cancellation, and the gatekeeper requirement. The live arithmetic
check above verifies one model run. `tests/test_pi_events.py` verifies event persistence
through simulated RPC transport, host-owned session/issue linkage, ordering,
invalid-event rejection, and cleanup on storage failure. Protocol events remain
observations even when the final result is invalid.

### Phase 9 — Agent container and execution lifecycle

Depends on Phase 8.

- [x] Define the [Docker RPC lifecycle acceptance contract](docs/docker_rpc.md), including bounded transport, termination proof, and durable recovery blocking.

- [x] Build an agent image containing pi and its runtime dependencies.
- [x] Verify real container get_state RPC without inference using a bounded offline smoke helper.
- [x] Connect bidirectional RPC through the Docker client.
- [x] Pass only required credentials from environment variables.
- [x] Keep the Docker socket and parent checkout write access out of child containers.
- [x] Bound captured and streamed output and enforce execution timeouts.
- [x] Confirm child termination on cancellation.
- [x] Test success, failure, timeout, cancellation, and failed cleanup; block work
  for recovery when termination is uncertain (mocked failures plus real offline lifecycle checks).
- [x] Run one submitted issue in a real container with session-linked events and
  a final result, without code promotion.

Transport evidence (2026-11-09): `DockerRpcClient` reuses pi settlement and result
validation, records session-bound container/image identity before startup, and
registers durable PREPARED/UNCERTAIN admission blockers. `DockerRpcRunner` connects
it to the coordinator. Twenty-three tests in `tests/test_docker_rpc.py` cover configuration,
fragmented input, protocol/provider errors, failed storage, deadlines, repeated
cancellation, cleanup refusal, restart blocking, and coordinator claim preservation.
Agent build and `scripts/check_agent_rpc.sh` passed. Real offline success, timeout,
and cancellation passed through `scripts.check_docker_rpc --lifecycle`, retaining
`/tmp/sifh-docker-lifecycle-20261109/{vault.db,evidence.json}`. All three runs are
STOPPED; the image ID is
`sha256:e94aa12cf30f29cc998429af716f98dac6bf40faa278c70bfd8fd6f77c4c91ec`.
Stderr is drained without retention. Interrupted creation remains conservatively
UNCERTAIN even after an absence check; production stop/recovery adapters and
real-daemon fault injection remain pending. No container inference
was claimed: no provider credentials are present in the invoking environment,
and custom host pi model configuration is deliberately not mounted into children.

Live container inference passed on 2026-11-14 through
`scripts.check_live_container`: session `6dec51de-4b36-4c1c-adc2-22ce6488fda8`
returned summary `42` with 153 retained pi events in 9.599 seconds. It used
`ollama_gpu_1080ti_tailscale` / `gemma4:12b`, an environment-only placeholder key
for the unauthenticated local endpoint, and a minimal copied provider definition;
no host authentication directory or checkout was mounted. All child and RPC
records are STOPPED and no code proposal was created. Evidence is retained in
`/tmp/sifh-live-container-retry-20261114/{vault.db,evidence.json}`. The preceding
attempt using the former `local` alias failed with model-not-found; its events and
cleanup remain in `/tmp/sifh-live-container-20261114`. Three provider tests verify
exact environment values, strict settings and the bounded reference-only archive;
all 219 regression tests pass. This duration is not event transport latency.

### Phase 10 — Verify proposed code before applying it

- [x] Define the [proposal verification acceptance contract](docs/proposal_verification.md), including isolation, evidence binding, and stale-proposal rejection.

Depends on Phases 8–9.

- [x] Apply proposals to isolated checkouts of their recorded base revisions.
- [x] Run host-selected checks in a sandbox.
- [x] Store content hashes, base revision, check results, and session linkage.
- [x] Allow only the exact verified proposal through the gatekeeper; reverify
  when the base revision or proposal changes.
- [x] Demonstrate a passing proposal producing a commit with linked evidence.
- [x] Verify that failing checks, timeouts, and stale or altered proposals leave
  the parent checkout unchanged.
- [x] Verify that check execution cannot write to the parent checkout or bypass
  the gatekeeper.

An agent's success flag alone does not establish that its source changes work.

`ProposalCheckoutClient` captures the gatekeeper's validated proposal and creates
an independent clone at that exact base, with no hardlinks or shared Git metadata.
Host Git hooks, global configuration, and system attributes are disabled during
materialization. Four tests in `tests/test_proposal_verification.py` verify exact
replacement bytes, stale/altered rejection, unsafe paths, required check policy,
cleanup, and unchanged parent files, HEAD and index. Gatekeeper dirty inspection
uses read-only status rather than Git diff's index-stat refresh. Container checks
and enforced promotion remain below as separate tasks.

`SandboxCheckClient` copies bounded regular-file archives into fresh containers,
with UID/GID 65534, no network or host mounts, no forwarded credentials, and
CPU/memory/PID/output/deadline limits. Five sandbox tests verify policy enforcement,
source isolation, rejection, cancellation and durable uncertain-termination blockers.
`scripts.check_proposal_sandbox` passed four real-container checks on 2026-11-14:
isolation/pass, nonzero exit, timeout and output overflow. Session
`f8ebdf15-7f0d-460a-8576-27cec4325e87` and evidence are retained in
`/tmp/sifh-sandbox-20261114/{vault.db,evidence.json}`. Parent HEAD, file bytes and
index remained unchanged; all containers were proven absent. Gatekeeper
enforcement remains pending.

`ProposalVerificationClient` now binds immutable evidence to the exact proposal,
session, issue, required check policy, resolved image and proven-stopped check
runs. SQLite triggers prevent updates/deletions; evidence and its audit signal are
written atomically. Five evidence tests cover exact binding, rejected/missing
results, stale bases/policies, cancellation, immutable records and audit rollback.
The real-container helper with `--evidence` accepted verification
`03f44376-614c-480c-a5c3-d4637ca46e4a` for session
`9c35b910-d77d-4d90-bc4f-6a3e49f99e2a`, retained under
`/tmp/sifh-verification-evidence-20261114`.

`CommitService` now requires isolated verification by default. The coordinator
obtains it before promotion; the service rechecks exact source, base, session,
policy and current image identity while holding the repository lock, before
PREPARED intent or file writes. Immutable links connect accepted verification to
proposals and commit outcomes. Parent commit hooks are disabled, and the actual
commit must match captured evidence before APPLIED is recorded. Recovery validates
verified linkage before reconciliation. Seven promotion tests cover default
refusal, exact commits, altered/missing/stale evidence, competing promotion,
crash recovery, forged linkage and coordinator integration. Legacy crash/lifecycle
fixtures explicitly opt into `allow_unverified=True`; deployment must not use it.
Real-container passing promotion succeeded on 2026-11-14 through
`scripts.check_proposal_sandbox --promote`: session
`f8608378-bb22-4d8c-98f8-8debc2c2f913`, verification
`60ae4ebd-0e5f-4a9c-acf0-f70f449f56a2`, proposal
`87bdc7ad-a7ce-444c-bc57-5af375feecdf`, and commit
`ba5c4bdeb68e07b3587df1f51069fc6f5da517e0`. The disposable parent remained
unchanged during checks, then received only the exact verified replacement via
the gatekeeper. SQLite links the APPLIED commit to its accepted evidence and
session. Artifacts remain under `/tmp/sifh-verified-promotion-20261114`.

The real `--negative` demonstration verified seven refusals: missing evidence,
altered message, altered content, changed policy, nonzero check, timed-out check
and stale base. Parent HEAD, complete file hashes and index hash were identical
before/after every refusal. The one separately authorized passing proposal was
promoted once. Session `0b1b14a2-210f-4e9b-8ed2-333dfc1057b6` and full before/after
evidence are retained in `/tmp/sifh-rejected-proposals-20261114`.

Final isolation verification inspects daemon-reported mounts, UID/GID, network,
privileged mode, dropped capabilities and no-new-privileges before code starts.
These observations are required in accepted evidence under the versioned isolation
policy. Unsafe or missing inspection is rejected before execution. The real
`/tmp/sifh-parent-write-refusal-20261114` demonstration attempted a direct parent
path write from the child, proved unchanged parent state during checks, exercised
all seven promotion refusals, and allowed one exact verified commit. Session
`a8e396a9-d4e3-4f4f-81ab-c5de50a9ef5b` and verification
`d5be8473-d19b-4964-9cf6-a78af25d2939` retain that evidence. All 190 regression tests
pass. This establishes the sandbox/gatekeeper boundary, not general code correctness
or the unfinished live browser/scheduler milestones.

### Phase 11 — Continuous task processing

Depends on Phases 8–10 and Phase 14's execution-stop/recovery support.

- [x] Define the [durable scheduling acceptance contract](docs/scheduling.md), including exclusive admission, persisted controls, and restart blockers.
- [x] Add a durable scheduler around the coordinator.
- [x] Process queued issues sequentially and prevent competing schedulers from
  overlapping model execution.
- [x] Support pause/resume and orderly shutdown.
- [x] Preserve attempts across restarts and block unresolved sessions/proposals.
- [x] Route explicit retries through existing recovery rules.
- [x] Test restart during execution and Git proposal handling without silently
  duplicating work.
- [x] Verify pause, shutdown, reconciliation, and retry with retained audit history.

`Scheduler` holds an exclusive host fence and supplies its durable ownership
version to the coordinator's atomic claim. Fresh state defaults to PAUSED;
resume cannot clear lifecycle blockers. Controls and selection are transactionally
audited, and shutdown preserves interrupted attempts after bounded cancellation.
Nine scheduler tests cover competing owners/admissions, selection, pause,
stale control versions, audit rollback, interrupted restart with explicit
recovery/retry, PREPARED and post-commit crash reconciliation, uncertain-child
blocking and graceful/deadline shutdown. A real-container
demonstration through `scripts.check_scheduler` passed on 2026-11-14, retaining
four attempts in `/tmp/sifh-real-scheduler-20261114/{vault.db,evidence.json}`.
It verified sequential real RPC, pause/resume, grace-expiry shutdown, interrupted
session `01fb8d1a-5614-4667-9297-3a0a737d659c`, authenticated stop reconciliation,
explicit retry and retained PAUSED state. One host-authored source fixture passed
isolated checks and produced linked commit
`72eb5ba851b807e04da6f6cc43a83554a2034560`. All child IDs were proven absent on
their recorded daemon; protected execution intervals did not overlap. This is
offline lifecycle verification, not model inference or browser operation.

### Phase 12 — Reflection with measurable results

Depends on Phases 8–10.

- [x] Connect a real analysis client using exact-session evidence.
- [x] Validate strategy proposals and version configuration updates.
- [x] Handle invalid updates without silently losing later records.
- [x] Define an evaluation task set, baseline, success metric, and regression
  threshold before automatically adopting changes.
- [x] Evaluate strategy quality and drift using recorded outcomes.
- [x] Implement deterministic text-suite scoring with incomplete-evidence and regression checks.
- [x] Collect paired evaluation attempts in isolated vaults with retained results and cancellation evidence.
- [x] Record declared execution provenance and reject changes to captured client settings during evaluation.
- [x] Capture the pi event budget in evaluation provenance and reject budget drift during comparison.
- [x] Reject execution-setting drift after provider failures, including the final evaluation attempt.
- [x] Validate captured execution settings before creating evaluation artifacts or invoking the agent.
- [x] Reject saved evaluations with missing or malformed execution provenance.
- [x] Validate evaluation command arguments against the supported text-only pi RPC contract.
- [x] Validate saved strategy snapshots and require exactly baseline/candidate strategy maps.
- [x] Reject unknown completed-manifest fields and report value-type substitutions.
- [x] Provide a read-only evaluation verification command with JSON output and explicit exit statuses.
- [x] Verify saved evaluation artifact hashes, report consistency, and database session/result linkage read-only.
- [x] Define the [strategy activation and rollback contract](docs/strategy_activation.md), including exact snapshot restoration, atomic version checks, and restart behavior.
- [x] Preserve the accepted baseline for failed evaluations and provide exact snapshot restoration after a failed host acceptance check (opt-in snapshot mode; injected-provider verification).
- [x] Demonstrate a live, traceable analysis update and repeatable comparison
  reporting improvement, regression, or no change.
- [x] Test rejection and rollback of harmful or invalid updates (opt-in snapshot mode; live regression refusal verified, exact restoration covered by injected-provider tests).

Persisting a configuration update alone does not establish improvement.
`PiReflectionClient` connects the bounded pi transport to asynchronous session
reflection, checks session/issue ownership, rejects oversized or mixed-session
evidence, validates strict proposals, and retains `pi-reflection` events. It
requires accepted snapshot mode so analysis proposals cannot activate through
legacy merging. Five tests in `tests/test_reflection_client.py` cover the
integration, rejection, failure, cancellation, and inactive-candidate boundary.
The optional `scripts.check_reflection` helper uses explicitly synthetic failed
execution evidence for a real analysis call; it does not measure model improvement.
Live analysis attempted on 2026-11-09 with the existing host Ollama provider:
session `c05bb4f9-38fe-46da-b698-61322f40dd1c` retained 1,597 analysis events but
reached its 180-second deadline without a settled proposal. Zero updates were
persisted; evidence remains in `/tmp/sifh-live-reflection-20261109`.
The retry with a 600-second bound succeeded: session
`961626e1-674f-4e50-9414-24f9b109d089` retained 890 analysis events and persisted
proposal version 1 while accepted version 0 remained unchanged. Evidence is in
`/tmp/sifh-live-reflection-20261109-retry/{vault.db,evidence.json}`; the analysis
source matches `d9bba91`. This verifies live analysis of a synthetic execution
fixture, not a paired comparison, automatic activation, or measured improvement.
`StrategyProposal` requires a nonblank explanation and finite JSON configuration
with string keys. Unknown proposal fields and duplicate keys in JSON text are
rejected before writes. `tests/test_convergence.py` verifies rejection without
version/audit changes, exact value types, and session-deduplicated versioning.
Strategy usefulness and regression evaluation remain separate tasks.
The [text-suite evaluation contract](docs/strategy_evaluation.md) defines six
fixed cases, paired baseline/candidate runs, exact scoring, and zero per-case
regression tolerance. `StrategyEvaluator` implements scoring, covered by
`tests/test_evaluation.py`. `EvaluationRunner` collects isolated attempts and
scores them; `tests/test_evaluation_runner.py` verifies the collection flow with
an injected client. Live scores and read-only comparison-manifest verification
are retained below. Opt-in `StrategySnapshotClient`
activation requires a verified IMPROVEMENT plus a host execution-provenance
authorization callback; the default legacy reflection loader remains ungated until
explicit snapshot-mode initialization. Eleven tests in
`tests/test_strategy_activation.py` verify exact restoration, nested/null/type
preservation, retained evidence, harmful/invalid/stale rejection, concurrent
activation, idempotency, transaction rollback, restart loading, admission refusal
for corrupt accepted state, and per-claim configuration capture. These injected
evaluations establish state handling, not model quality or production authorization.

Live paired evaluation completed on 2026-11-14 through `scripts.check_live_strategy`.
Real pi 1.5.0 analysis of failed source-goal session
`5f4cd910-36e4-4d55-80ac-a421cbcf392b` proposed `schema_adherence=1.5` and
`json_format=1.5` as version 1; these are prompt-context values, not trained weights.
The fixed six-case, five-repetition suite retained all 60 attempts using the same
host pi client and `ollama_gpu_1080ti_tailscale` / `gemma4:12b`, with a fresh private
config directory per invocation and client/definition drift checks. Baseline
passed 25/30 (83.33%); candidate passed 24/30 (80.00%), a −3.33 percentage-point
REGRESSION. Both missed all five Unicode cases; the candidate additionally missed
one missing-context case, violating the critical-case rule. Baseline version 0
remained exactly `{}`. The actual activation service refused this verified
regression and retained its rejection audit. Artifacts and reproducible checks
are in `/tmp/sifh-live-strategy-20261114`, including copied original evidence,
analysis, 60 isolated vault/result pairs, manifest, report and activation refusal.
`scripts.check_evaluation` verified the saved comparison read-only. The provider
model ID is mutable; the result is diagnostic and confers no activation authority.

### Phase 13 — Web interface and human controls

Uses Phases 11–12 and Phase 14's authentication support.

- [x] Build task submission, chat/report forms, priority, and explicit task selection.
- [x] Display live progress, audit history, and reasons work is blocked.
- [x] Display proposed changes, verification results, and resulting commits.
- [x] Connect pause/resume, recovery, and retry controls to the backend.
- [x] Display strategy updates and their evaluation results.
- [x] Enforce backend authorization for browser actions and direct API requests.
- [x] Demonstrate an authorized user submitting/selecting a task, observing a live
  run, inspecting its result, and recovering an interrupted attempt through the
  browser without terminal commands after setup.

Real Chrome verification passed on 2026-11-14 through `scripts.check_browser`
against `scripts.run_host` over HTTPS. All submissions and lifecycle actions after
setup used browser controls. A host-admitted `/goal` retained two iterations,
corrected `41` to `42`, and closed only after host verification. A second task
submitted a source replacement, passed isolated Docker checks, and displayed its
diff, accepted evidence and applied commit
`4e6cd2e6bc5394fc36a709cd821e911d479f0490`. The operator then stopped an active
container attempt, recovered it with actual stop proof, explicitly retried it,
and observed the new completed attempt while retaining the failed one. Chat,
priority voting, task selection, pause/resume, live events, and the diagnostic
REGRESSION comparison were inspected in the browser. Literal HTML input did not
execute; viewer mutation controls were disabled; persistent token storage was
empty. All six child IDs and names were independently proven absent on their
recorded daemon. Screenshots, SQLite, source hashes and evidence remain in
`/tmp/sifh-browser-retry-20261114`; the earlier invalid fixture-prompt failure is
preserved separately in `/tmp/sifh-browser-20261114`. The fixture explicitly
disabled reflection; live analysis and paired evaluation are verified separately
in Phase 12. Native worker setup and browser operation are documented in
[the operator console guide](docs/operator_console.md).
Final verification passed all 267 regression tests, the temporary-vault persistence
check, JavaScript syntax validation and `bash build.sh`. The fresh API image also
passed seven real HTTPS authorization checks with verified container cleanup in
`/tmp/sifh-browser-final-image-tls-20261114`.

### Phase 14 — Authentication, recovery, and backup/restore

Build required pieces alongside Phases 9–13, before unattended deployment.

- [x] Define the [operator authorization acceptance contract](docs/operator_authorization.md), covering permissions, browser requests, and audit requirements.
- [x] Define the [execution-stop verification acceptance contract](docs/execution_stop.md), covering durable identities, launch fencing, and termination evidence.
- [x] Implement production operator authentication and authorization.
- [x] Implement a host verifier confirming both parent execution and child
  containers have stopped.
- [x] Connect the verifier and authorization to the existing recovery service.
- [x] Reject unauthorized mutations and prevent recovery when worker state is uncertain.
- [x] Demonstrate authorized reconciliation of an interrupted attempt with an audit trail.
- [x] Document current API deployment configuration and startup blockers in
  `docs/deployment.md`.
- [x] Resolve the documented API startup blocker and verify deployment from a fresh image.
- [x] Define the [backup and restore acceptance contract](docs/backup_restore.md), including consistent capture, revision retention, and isolated restore checks.
- [x] Implement backup/restore for SQLite and Git revisions referenced by audit records.
- [x] Restore into a separate environment and verify issues, sessions, strategy
  versions, and referenced commits.

Operator authentication uses environment-owned bearer credential records with
explicit permissions, finite expiry and revocation. Protected API operations
fail closed by default; actor/proxy headers and request-body actors cannot grant
identity. TLS is required unless explicitly permitted for a local boundary.
Cookies are not authentication, origins are checked, access logs are disabled,
and tokens are not included in audit/model context. Successful issue/vote writes
include their authenticated actor in the same transaction as their audit signal;
denied/inspection audit failures do not grant access. Ten authentication/API tests
cover all existing protected routes and failure boundaries; all 200 tests pass.
`scripts.check_operator_api` verified seven real local TLS checks, including
allowed/denied mutations, revocation on configuration reload, and missing-config
refusal, retaining source hashes and evidence in
`/tmp/sifh-operator-tls-final-20261114`. Production execution-stop/recovery
integration and browser operation remain separate tasks.
The `--docker` demonstration repeated all seven checks against the fresh API
image, verified the container's API source hashes, and retained state across
credential revocation/configuration reload. All three API containers were proven
removed; evidence is in `/tmp/sifh-operator-container-tls-20261114`.

`ExecutionSupervisor` now records host/boot/process ownership and child launch
intent under a per-session OS fence. `ExecutionStopClient` permanently fences
recovery, rejects changed or missing identities and incomplete inventories, and
requires current same-daemon absence of Docker IDs, names and ownership labels.
It never kills work during inspection. Recovery retains proof atomically with
its transitions; legacy evidence-free attempts remain blocked. Seven new tests
cover active ownership, uncertain launches, boot/PID/permission mismatch,
incomplete inventories, daemon/name reuse and explicit retry. All 207 tests pass.

The real Docker cancellation check retained session
`495cc584-91c7-4bbb-83b3-d437d01824d5` under
`/tmp/sifh-execution-stop-cancellation-20261114`: authenticated ASGI requests
rejected anonymous recovery (401) and an unreachable daemon (409), then recorded
verified reconciliation and explicit retry (200 each). This verifies real child
termination and the API authorization boundary; browser operation is still pending.

Backup/restore is implemented through `scripts.backup_vault` and host-owned
clients. Shared database connection locks exclude all managed mutations during
capture; repository locks precede exclusive database capture and per-session
read-only stop inspection. SQLite backup API capture and private Git bundles
retain exact audit state and required commits, including objects unreachable from
ordinary refs. Versioned size/hash manifests publish only after verification.
Restore validates in a new directory without migrations or execution startup,
checks entity counts, linkage, strategy history and actual commit objects, and
adds explicit immutable original-to-restored repository mappings with audit.
Original evidence and unresolved states are preserved. Eight backup tests and
four writer-fence tests pass with all 252 regression tests.
The final real-container demonstration in `/tmp/sifh-backup-restore-final-20261114`
captured backup `c1667132-3af6-45cd-a244-cb03d40fe06e`, retained unreachable applied
commit `cf7a13baa5a94e805a4dd46dd42fa0881426c1c6`, and restored interrupted
session `af25ff48-1892-405a-9eee-680ae3cad046` with its PREPARED proposal intact.
Source database, HEAD, index and file fingerprints were unchanged. The capture
and restore administration CLI also passed independently using
`/tmp/sifh-backup-cli-20261114` and `/tmp/sifh-restore-cli-20261114`.

## Verification and next work

### API startup regression

- [x] Restore modules still imported after cleanup commit `fcae16d`.
  The API and vault write check failed with `ModuleNotFoundError` for
  `core.database_fence`. Restoring the 11 modules needed by the surviving code
  and tests resolved the missing imports. On 2026-12-14, all 124 current tests
  and the temporary-vault write check passed in a fresh Python 3.13 environment.
  The API returned HTTP 200 at `/`, `/docs`, and the health endpoint on localhost.
  The checkout's existing `.venv` points to an unavailable interpreter and
  needs to be recreated for local use.

Run the complete regression suite with the configured interpreter:

```sh
PYTHONPATH=. python -m unittest discover -s tests -v
PYTHONPATH=. python -m scripts.test_vault_write
bash build.sh
```

Tests use temporary state and mock Docker execution. Build, HTTP, real-container
and live browser checks are separate. Live model results are limited to the
retained runs and fixed evaluation suite described above.

All listed phase tasks have checked-in implementations at their documented scope.
The [task-by-task audit](docs/task_audit.md) maps all 142 entries to source and
coverage. Its 2026-11-24 recheck passed 267 tests but identified 20 entries whose
historical live/build evidence cannot currently be reconfirmed: the cited
temporary artifacts and built Docker images are absent. Checked boxes retain
the historical results above; they are not a fresh deployment certification.
Operate the native worker through the authenticated console, preserve unresolved
execution blockers, and require verified evidence before promoting source or
activating strategy proposals.
Preserve the gatekeeper boundary throughout. Detailed contracts and setup live in
`docs/signaling_schema.md`, `docs/signaling_flow_map.md`, and `docs/runtime_guide.md`.
See `docs/recovery.md` for the recovery service contract and API workflow.

The [documentation map](docs/README.md) separates existing component guides from
acceptance contracts whose implementation or live evidence remains pending.
