# Proposal verification and promotion acceptance contract

This contract specifies Phase 10. Independent checkouts, bounded container checks,
immutable evidence and enforced promotion are implemented with retained real
container/Git demonstrations in PROJECT.md. Follow the [runtime guide](runtime_guide.md) for setup and the
[Docker lifecycle contract](docker_rpc.md) for bounded execution and recovery.

## Host-owned inputs

The host captures the repository identity, target branch, full base commit ID,
issue ID, session ID, commit message, and exact proposed file replacements before
verification. Reuse gatekeeper path validation; reject traversal, symlinks, and
unsupported paths before materializing files. Treat agent summaries and success
flags as observations, never as check results.

The host selects check commands and their policy version. Proposed files cannot
change the commands, required checks, timeouts, or acceptance rules for their own
verification. Configuration classes own limits; client classes own Git and Docker
connections. Inspect automonisaur before implementing new helpers.

## Isolated execution

Create a disposable checkout at the recorded base revision and apply exactly the
captured replacements. Preserve the parent checkout and index. Never execute
proposed code on the host or give a check container the Docker socket, host Git
credentials, or a writable parent checkout. Use a separate repository copy when
Git worktree metadata would expose writable parent repository internals.

Run checks as an unprivileged user with host-selected resource, output, execution,
and cleanup limits. Network access is disabled unless the host policy explicitly
requires it. Dependency acquisition must be separately controlled and recorded.
A missing check, launch failure, nonzero exit, timeout, output overflow, or missing
termination proof cannot yield acceptance. Uncertain termination blocks further
execution durably under the Docker lifecycle contract.

## Evidence and acceptance

Persist immutable verification evidence linked to the issue and session:

- Repository, branch, base revision, proposal message, and replacement paths.
- Cryptographic hashes of each replacement's exact bytes and a canonical manifest
  binding the complete path set, contents, message, and base revision.
- Check policy version, exact argv, relevant nonsecret settings, resolved image ID,
  and tool/dependency versions needed to interpret the run.
- Each required check's start/end times, exit status, bounded output and truncation
  markers, plus timeout, cancellation, and cleanup outcomes.
- The aggregate decision and its reasons, including explicit missing evidence.

Do not store credentials. Store evidence before permitting promotion. Acceptance
requires every host-required check to pass and child termination to be proven.
An empty required-check policy is invalid. Passing checks establish only the
properties tested, not general correctness or production readiness.

## Promotion boundary

The parent gatekeeper remains the only source-promotion path. Under exclusive
checkout access, immediately before PREPARED intent and Git writes, verify the
repository and branch identity, clean checkout, unchanged base commit, and exact
proposal manifest against accepted evidence. Reject stale, missing, altered, or
rejected evidence without touching parent files or index. Changes to check policy
also require re-verification. Do not accept agent-supplied verification IDs without
resolving and validating their stored host-owned evidence.

Link the accepted verification record to PREPARED intent and the resulting commit
outcome. Preserve existing crash reconciliation: Git and SQLite are not atomic.
Recovery must validate that an applied commit matches the accepted proposal;
ambiguous evidence remains unresolved. A later reflection failure cannot erase a
successful commit or its verification history.

## Required demonstrations

Use temporary Git repositories and vaults to test successful verification and
promotion, failing checks, timeout, cancellation, missing checks, changed policy,
stale base revisions, altered content or messages, and forged evidence linkage.
Assert parent HEAD, files, and index remain unchanged on rejection. Test failures
between evidence storage, PREPARED intent, Git commit, and outcome storage.

Real-container checks must demonstrate that proposed code cannot write to the
parent checkout or access its Git credentials or Docker socket. Retain container
identity and termination evidence. Demonstrate one passing proposal producing a
commit with linked verification and session records. Mocked execution alone does
not complete Phase 10; update PROJECT.md only for the scope actually verified.

## Host-selected container checks

`ProposalVerificationConfig` requires a nonempty list of explicit argv checks and
owns their policy version, image, execution/cleanup timeouts, source/output budgets
and resource limits. `SandboxCheckClient(vault, config).run(session_id, checkout,
command)` accepts only commands in that host policy. The source archive excludes
Git metadata, rejects symbolic/special files, and bounds both file count and bytes.
It is copied into a new container without mounting any host path. Containers run
as UID/GID 65534 with networking disabled and without provider credentials.

The host inspects actual daemon-reported isolation before starting proposed code:
no mounts, the required UID/GID, no network, no privileged mode, all capabilities
dropped, and no-new-privileges. Missing/unsafe inspection rejects execution, and
the retained observations are required for aggregate acceptance. The isolation
contract is included in the policy hash, so older evidence must be reverified
under this policy. Real checks also attempt a parent-path write and prove it has
no effect on host files; parent metadata and the Docker socket are unavailable.

Each run persists identity before launch, records the resolved image ID, and
records its exit status, bounded output, failure reason and termination proof.
Protocol-independent output overflows abort rather than truncate and continue.
No-create failures can be proven stopped; interrupted creation and uncertain
cleanup retain an admission blocker. A successful Docker CLI exit alone is never
accepted as termination proof.

After `bash build.sh`, run the real offline demonstration:

```sh
PYTHONPATH=. python -m scripts.check_proposal_sandbox /path/to/new-evidence
```

It verifies unprivileged execution, absent parent Git credentials/socket, and
unchanged parent files/HEAD/index; also exercises nonzero checks, deadlines and
output overflow. The isolated vault and evidence survive failures. Passing this
helper establishes sandbox behavior, not enforced source promotion.

## Immutable verification records

`ProposalVerificationClient(vault, gatekeeper, config).verify(session_id, message,
changes)` materializes a captured proposal and runs all required host checks.
It persists an immutable record and an audit signal in one SQLite transaction,
including failed and cancelled attempts. A missing result, nonzero exit, malformed
timing/image identity, repeated run ID, missing stopped-run linkage, output
overflow, changed policy or changed base cannot yield acceptance. All checks
must use the same resolved image. Image IDs identify the exact dependency image;
acquisition remains a separate host setup step.

`inspect(verification_id)` verifies record integrity without changing it.
`require_accepted(verification_id, session_id, message, changes)` also checks the
current clean base and complete proposal/policy hashes against the saved evidence.
SQLite triggers reject evidence updates and deletions. These hashes establish
integrity within the host-owned vault, not authority to replace that vault.

Use `scripts.check_proposal_sandbox /path/to/new-evidence --evidence` to repeat the
real isolation demonstration and persist one accepted verification using a
fresh passing check.

## Enforced promotion

Construct `CommitService(database_path, gatekeeper, verification=verification_client)`
with the same gatekeeper instance and vault as the verification client. The
coordinator awaits verification and passes the resulting host-owned ID to
`apply(..., verification_id=...)`. The service refuses missing configuration or
evidence by default. `allow_unverified=True` exists only for explicit legacy test
fixtures; it is never enabled by environment or model configuration.

While holding the repository lock, promotion revalidates the clean base, complete
replacement manifest/message, session, policy and current resolved image ID. A
retargeted image tag requires new verification. PREPARED intent, snapshot and
immutable verification linkage are committed together before writes. Parent Git
commit hooks are disabled so they cannot add unverified changes. The resulting
commit is checked against captured source evidence before recording APPLIED; a
mismatch leaves PREPARED unresolved for inspection. Recovery validates accepted
verification linkage and the actual commit without reapplying source changes.

Tests with injected checks demonstrate enforcement and crash handling. Add
`--promote` to the offline helper to run a fresh passing container check and
produce a commit in its disposable parent repository. The helper verifies exact
APPLIED linkage, a new commit hash and the proposed file bytes. It first proves
that checks alone leave the parent files, HEAD and index unchanged. The real
successful demonstration and retained identities are recorded in PROJECT.md.

Use `--negative` to also exercise missing/altered/policy-changed evidence and real
failed/timed-out check containers. Every refused promotion records before/after
parent HEAD, index and file fingerprints and must leave them unchanged. The flag
implies `--promote`: one valid proposal is promoted only after the pre-promotion
refusals, then reuse against the advanced base must be refused without another
commit. This distinguishes approved promotion from rejection-side effects.
