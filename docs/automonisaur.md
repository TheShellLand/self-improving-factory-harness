# Automonisaur reuse and code conventions

SMELT uses [automonisaur](https://github.com/TheShellLand/automonisaur) as its first
source of reusable integrations and as the reference for object-oriented code.
The runtime requirement follows upstream's default branch. The revision inspected
and tested for this refactor was `1a300fd962f0dd9a81ac04f2f02b530e6cdc10bb`;
future installations may fetch newer code.

## Reuse decisions

For the pi client, the inspected automonisaur revision has no pi RPC transport.
Its `subprocessWrapper.Run` uses blocking `communicate()` without bidirectional
JSONL dispatch or a deadline. `PiClient` therefore uses asyncio subprocess pipes
while reusing the existing config/environment convention.

| Need | Upstream reviewed | Current choice |
| --- | --- | --- |
| Environment settings | `automon.helpers.osWrapper.environ` | Import directly in config classes |
| Pi CLI settings | The environment helper coerces booleans and trims quotes | Use `os.getenv` inside `PiAgentConfig` to preserve literal CLI values and reject invalid settings |
| Config/client separation | Integration `config.py` and `client.py` classes | Apply to SQLite, Git, Docker, and application setup |
| SQLite transactions and migrations | No SQLite client in the inspected revision | `DatabaseClient` retains SMELT's transaction and migration rules |
| Docker lifecycle | No Docker client; `subprocessWrapper.Run` has no communicate timeout | `DockerClient` retains argv execution, timeout cleanup, and status tracking |
| Docker bidirectional RPC | Re-inspected installed `subprocessWrapper/run.py`; blocking `communicate()` has no deadlines or streaming exchange | `DockerRpcClient` reuses `PiClient` settlement/result validation and config conventions, with bounded asyncio Docker pipes and durable vault blockers |
| Git proposals and recovery evidence | No Git client in the inspected revision | `GitClient` retains validation, rollback, and recovery checks |
| Repository writer exclusion | Recursive inspection of installed automonisaur found no lock client | `CheckoutLockClient` uses bounded POSIX flock and reentrant thread exclusion; Git config owns its timeout |
| Isolated proposal checkout | Installed subprocess `Run` has no isolated Git checkout API; no upstream Git client exists | Reuse `GitClient` path validation and GitPython to make independent clones, disabling global hooks/filters and preserving the parent index |
| Sandboxed proposal checks | Re-inspected `Run.communicate()`; no streaming/output budgets or container termination verification | `SandboxCheckClient` uses bounded asyncio Docker pipes, regular-file-only archives and durable vault blockers; host-selected `ProposalVerificationConfig` owns policy |
| Model and HTTP integrations | Existing clients include Ollama and Requests | Revisit when implementing a real provider; no unused clients added |
| Reflection analysis | Re-inspected `OllamaClient.chat`; it is provider-specific and does not retain pi RPC settlement or exact-session events | Reuse bounded `PiClient`, `PiEventRecorder`, and `StrategyProposal` in `PiReflectionClient` rather than add a second inference transport |
| Operator authentication | Inspected Flask auth helpers and credential store; they use cookie sessions, hardcoded credentials and header rewriting | Use environment-only hashed bearer records with explicit permissions, expiry/revocation and strict TLS/origin policy in `OperatorAuthConfig`/`OperatorAuthClient` |
| TLS API verification | Inspected `RequestsClient` response handling; non-200 responses raise and log content, unlike expected-denial checks | A bounded stdlib TLS check client verifies a fixture CA and hostname, retaining status/audit evidence without credential logs |
| Signal identifiers | `uuidWrapper.Uuid.hex` generates UUID1 | Retain random UUID4 identifiers |
| Signal serialization | `jsonWrapper.Json.dumps_dict` converts values to strings | Retain typed JSON with non-finite numbers rejected |
| Evaluation evidence verification | No upstream SQLite client; JSON helper loses types | `EvaluationEvidenceClient` uses read-only SQLite and reuses the scorer and strict JSON key checks |
| Evaluation provenance | The JSON helper does not validate metadata or hash source | Use a strict config model and SHA-256; capture only non-secret client settings |
| Evaluation collection | The JSON helper loses nested types and has no session lifecycle | Reuse `PiRunner`, `Vault`, and the scorer; standard JSON retains typed attempt evidence |
| Evaluation records | The JSON helper stringifies nested values | Reuse Pydantic and `ExecutionOutcome` for typed scoring inputs; keep suite policy in `EvaluationConfig` |
| Strategy proposal validation | The JSON helper stringifies values and does not validate proposals | Reuse Pydantic strict models and JSON value validation in `StrategyProposal` |
| Strategy activation and restoration | Installed integrations have no SQLite transaction/snapshot client; the JSON helper loses exact types | Reuse `DatabaseClient`, `StrategyProposal`, and `EvaluationEvidenceClient`; retain exact verified evidence and snapshots transactionally in `StrategySnapshotClient` |
| Legacy configuration validation | The same helper serializes strings without validating stored objects | Hotloader validates JSON objects and records rejected update IDs through `Vault` before advancing |
| Pi event persistence | The JSON helper loses nested types; no pi adapter exists | Reuse `SignalPulse` and `Vault.record` through `PiEventRecorder` |
| Structured pi results | The same JSON helper offers serialization, not typed validation | Reuse SMELT's `ExecutionOutcome` with a strict JSON parser and proposal checks |
| Coordinator prompt context | `Json.dumps_dict` stringifies nested values | `PiRunner` uses standard JSON to preserve issue and strategy types and reuses `PiClient.run_structured` |
| Audit timestamps | `Dates` returns local datetime/date values | Retain Unix timestamps |
| Event receipt intervals | `Dates` has no monotonic interval helper | Use standard-library `monotonic` in `PiEventRecorder` |
| Pi event budget | `subprocessWrapper.Run` captures output with `communicate()` and has no event callback budget | Enforce a per-operation event count in `PiClient` before callbacks |
| Text goal iterations | Installed integrations and `subprocessWrapper.Run` provide no host requirement verification loop | Reuse `ExecutionOutcome` and vault signals in `TextGoalRunner`, with bounded asyncio execution |
| Durable goal state | Installed integrations have no SQLite goal store; `Json.dumps_dict` stringifies nested values | Reuse `DatabaseClient` transactions and `Vault._record` for atomic versioned progress and audit writes |
| Proposal content evidence | `cryptography.hashing.Hashlib` provides MD5 | Retain SHA-256 content hashes |
| Verification evidence | Re-inspected `Json.dumps_dict`; it coerces typed values to strings, and upstream has no SQLite client | Reuse `DatabaseClient`, strict JSON, SHA-256 and append-only SQLite records to bind exact proposals, policy, results and sessions |

Before creating code, inspect the installed upstream revision for a matching
function or class. Reuse suitable implementations directly and add an entry here
when a needed behavior prevents reuse. Do not wrap an unrelated class simply to
increase the number of upstream imports.

## Configuration and clients

Use a `*Config` class for settings and a `*Client` class for connections.
Explicit non-secret options override environment defaults. Read environment
defaults when constructing config objects, so applications and tests can create
independent configurations. Retain compatibility wrappers only for existing
callers; new code should use the classes.

```python
from core.config import DatabaseConfig, DockerConfig
from core.database import DatabaseClient
from core.orchestrator_manager import DockerClient

database = DatabaseClient(config=DatabaseConfig(database_path="/tmp/smelt-example.db"))
database.initialize()
docker = DockerClient(config=DockerConfig(timeout=120, cleanup_timeout=10))
```

Tokens, keys, secrets, and passwords must be read from environment variables
inside the relevant config class. Do not put secrets in source defaults, example
files, repr output, or logs. Use `os.getenv` for exact credential strings:
automonisaur's `environ` helper strips quotes/whitespace and converts boolean
strings, which is useful for settings but can alter a credential. Current SMELT
clients connect to local Git/SQLite or inherit Docker's environment; there is no
model API credential consumer yet.

## Dependency behavior

The existing automonisaur integrations have no FastAPI operator admission,
host-owned goal registry or immutable goal-policy linkage. Goal admission reuses
SMELT's bounded runners, transactional issue creation and policy digest helpers.
Its SeleniumBrowser integration also includes cookie persistence and shared
performance logging; the operator verification uses a private Selenium client
with no persistent credential state and explicit bounded waits.

The inspected automonisaur tree contains no SQLite, Git or backup helper. Backup
exclusion extends SMELT's DatabaseClient boundary with shared connection/exclusive
capture locks, and reuses its repository and execution fences. SQLite's backup
API captures journals safely; GitPython retains explicit referenced objects.

Automonisaur's `OllamaClient.chat_forever` is an interactive input loop with
pickled chat state. It has no host-owned goal requirements, bounded iteration,
isolated verification or commit linkage. SourceGoalRunner reuses SMELT's existing
bounded text-goal loop, durable store and exact proposal verifier instead.

No statistics or monotonic clock correlation helper exists in the inspected
automonisaur helpers. Event latency analysis uses integer nanosecond observations
and the standard library, with explicit clock bounds and percentile conventions.

The inspected automonisaur OllamaClient calls Ollama directly and does not expose
pi's RPC protocol or container provider-file provisioning. SMELT retains pi and
adds a minimal custom-provider config containing only a base URL, text model
limits and an environment-variable reference. It copies no host auth/config tree.

No scheduler or locking integration exists in the inspected automonisaur tree.
The scheduler reuses SMELT's transaction-owned claims and execution fence client;
it does not introduce a second queue or infer termination from heartbeats.

Execution ownership inspected `automon.integrations.psutilWrapper`: its only
implementation samples CPU usage. It provides no process birth, boot identity,
launch fencing or Docker recovery proof. SMELT uses psutil directly for those
identities, POSIX file locks for the per-attempt fence, and bounded Docker
inspection in client classes. No process environment is captured.

Install with `python -m pip install -r requirements-dev.txt` using the configured
interpreter. Runtime installations use `requirements.txt`; Git is needed to fetch
the upstream source. The normal upstream package installs many integration
dependencies, even when SMELT only imports a helper. Its package initialization
also configures Python logging. These are upstream behaviors, not a claim that
SMELT uses every integration. The Docker build installs the same dependency.

## Verification

`tests/test_configuration.py` covers environment changes after import, explicit
overrides, invalid timing settings, API server settings, database rollback and
connection closure, and the Git/Docker config paths. Existing lifecycle,
recovery, API, and coordinator tests cover preserved behavior.
