# Strategy activation and rollback contract

Status: opt-in activation enforcement and restoration implemented and tested with
injected evaluation providers. Production provenance authorization and live
activation/restoration demonstration remain pending.
This contract extends the [evaluation contract](strategy_evaluation.md). Existing
reflection and hotloader APIs are not an adoption gate.

## Exact snapshots

Store complete baseline and candidate JSON snapshots with their hashes and version
identifiers. The candidate is evaluated without changing active configuration.
Only a complete, verified IMPROVEMENT comparison can make it eligible for activation;
NO_CHANGE, REGRESSION, and INCONCLUSIVE leave the active baseline unchanged.
Eligibility is not authorization: the host must also validate execution provenance,
policy, and that the retained evidence belongs to these exact snapshots.

A rollback restores the entire prior accepted snapshot. Appending its keys through
the current top-level merge semantics is insufficient: keys introduced by the
candidate would survive. Implement explicit snapshot replacement semantics and
preserve them during restart replay. Do not encode deletion using null, because
null is a valid JSON configuration value. Preserve exact JSON value types.

## Atomic activation

A host-owned activation service must use a database transaction to compare the
active version and hash with the evaluated baseline and then append the activation
record and advance the active pointer. Check both version and hash so an intervening
change followed by restoration cannot make stale evidence appear current.
Concurrent activation attempts cannot both succeed against one baseline.

Record the candidate snapshot, previous active version, evaluation identifier and
hash, policy version, host decision, and activation identity. Never accept a model's
success flag or caller-supplied score as authorization. A missing artifact, changed
policy, stale baseline, or failed evidence verification rejects activation without
changing the active pointer. Keep rejected attempts and reasons in the audit history.

Prevent time-of-check/time-of-use replacement of verified artifacts: bind activation
to immutable retained evidence or copy verified evidence into host-owned storage
before the transaction. File hashes alone do not authenticate a model run.

## Application and recovery

New task claims capture an accepted configuration version and use its exact snapshot
for the whole attempt. Activation must not silently alter an in-flight attempt.
The loader acknowledges which version it applied; startup reconstructs the active
snapshot from committed records. It must not replay rejected candidates as updates.
If a committed activation cannot be loaded, block new execution and retain a visible
failure until restoration or repair completes.

A restoration transaction compares the active version with the version being rolled
back, appends a new restoration record containing the prior accepted snapshot, and
advances the pointer. Keep history append-only; never delete the failed activation
or move a version counter backward. If another activation has intervened, reject
the stale restoration rather than overwriting newer accepted configuration.

Use stable operation identifiers so retries after a lost response return the
recorded outcome without creating duplicate activations or restorations. A crash
before commit leaves the old pointer; a crash after commit is resolved from durable
records. External evidence storage and SQLite are not one transaction: incomplete
staging cannot authorize activation and should remain inspectable.

## Acceptance evidence

Use temporary vaults to demonstrate:

- Rejected or incomplete evaluations leave the baseline active.
- A verified eligible candidate becomes active once with linked evidence.
- Concurrent activation, stale baseline versions, and altered evidence are rejected.
- Restoration removes candidate-only keys and preserves nested objects and nulls.
- Restart replay produces the exact restored snapshot and hash.
- Duplicate operation requests and crashes around commit do not duplicate changes.
- Loader failure blocks admission; an in-flight task retains its captured version.
- Stale restoration cannot replace a newer activation.

Inspect automonisaur for reusable transaction and configuration helpers before
implementation. Keep settings in config classes and connections in client classes.
A live demonstration must link a real comparison, activation, failed acceptance
condition where applicable, restoration decision, and subsequent loaded snapshot.
Do not mark implementation or live rollback complete based on this contract.

## Using snapshot mode

`StrategySnapshotClient(database_path, authorize_evidence=host_callback)` owns
activation and restoration transactions. Initialize explicitly while execution is
stopped using `initialize(snapshot, expected_legacy_update_id=...)`. The host selects
the initial accepted snapshot and acknowledges the latest legacy insertion ID;
the default expected ID is zero. Initialization is irreversible through this API.
It switches the hotloader to complete accepted snapshots. Later legacy reflection
updates remain proposals in the vault and cannot change accepted configuration.
Existing installations retain legacy merge behavior until explicitly initialized.

Call `activate(operation_id, expected_version, evaluation_directory)` with the
complete evaluation from `EvaluationRunner`. The service copies bounded regular
files without following symlinks, verifies the private copy using
`EvaluationEvidenceClient`, and requires an IMPROVEMENT under text-v1. The host
callback must independently authenticate the declared run provenance and approve
the policy; returning exactly True is required. Artifact hashes establish
consistency, not authenticity. There is no default permissive callback.

The exact verified manifest and artifact bytes are retained as a ZIP blob with a
SHA-256 digest in the same SQLite transaction as the snapshot and active pointer.
The evidence budget defaults to 64 MiB through `StrategyActivationConfig`. A
callback receives a copy of the verified manifest, and cannot mutate the retained
candidate. No external staging directory needs to survive a commit.

`restore(operation_id, expected_version, reason=...)` restores the complete
snapshot preceding that activation and increments the version. A stale version
cannot overwrite newer accepted state. Operation IDs are durable request
identities: identical retries return the first committed version, even after a
later restoration or loss of the original evaluation directory. Reusing an ID
with different request parameters is rejected. A retried activation reauthorizes
its retained manifest through the host callback.

Claims atomically record the accepted version in `session_strategies`; the
coordinator uses that captured snapshot even if activation happens before runner
startup. Corrupt accepted state prevents claims before session creation. The
hotloader exposes `accepted_version` as its applied-version acknowledgment and
reconstructs the exact current snapshot after restart. No browser/API activation
or restoration route is exposed; host authorization integration remains pending.

`tests/test_strategy_activation.py` collects real temporary evaluation vaults with
an injected provider, then exercises acceptance, rejection, concurrency, evidence
retention, rollback, stale requests, corrupted state, and captured task versions.
This does not establish live strategy improvement.
