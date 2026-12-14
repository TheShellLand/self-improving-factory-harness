# Execution-stop verification acceptance contract

Status: implemented for host-supervised attempts; legacy attempts remain blocked.
The [recovery service](recovery.md) accepts only boolean True from its synchronous
host verifier. This contract defines evidence required to justify that result.

## Durable identity and prevention of restart

Before launch, persist the session's host identity, scheduler ownership version,
parent execution identity, and intended child identity. After creation, bind the
actual container ID and daemon identity to that record. A PID alone is insufficient
because it can be reused; include a host boot identifier and process start identity
or equivalent supervisor-issued identity. Container names alone are insufficient
when names can be reused.

Fence further launches for the session before inspection. Hold that fence through
recovery's state transition so a worker cannot start between verification and claim
release. A pause flag or expired heartbeat does not establish this property. An
unreachable host or supervisor cannot supply proof that its execution has stopped.

## Verification procedure

Resolve all execution identities belonging to the session, including failed startup
attempts. Confirm the parent task cannot resume or launch more work, and inspect
each child on its recorded daemon. Confirm children are stopped or conclusively
absent and cannot be restarted by the host or their configured restart policy.
A stopped container with an active restart policy does not establish permanent stop.

Unknown launch outcomes require investigation using the persisted intended identity
and host labels. An empty child list is proof only when durable lifecycle records
establish that no child was created and no launch can still complete. Legacy
sessions without adequate identities remain blocked until an operator establishes
an auditable equivalent through the host integration.

Do not infer termination from Docker CLI exit, closed pipes, age, missing heartbeat,
FAILED application state, or a container missing from the wrong daemon. Permission
denied, timeout, daemon unavailability, ambiguous identity, and incomplete inventory
all mean uncertain termination. Return a refusal rather than truthy status text.

`ExecutionSupervisor` holds a nonreentrant POSIX file lock across the coordinator's
entire protected operation and durably records host ID, boot time, PID and process
birth identity. Set a stable, unique `SMELT_HOST_ID` on the controlling host. Pi,
Docker RPC and proposal-check clients register launch intent before spawning and
bind actual child identities afterward. Unknown creation stays unresolved.
Managed sessions reject runner calls outside their active ownership scope.

Construct `ExecutionStopClient(supervisor)` and pass it as `execution_stopped`
to `RecoveryService`. Recovery takes its guard before beginning its state-change
transaction, permanently fences the attempt, and holds the OS lock through the
transition. The verifier checks exact host/boot/process identity, parent quiescence
or positive process absence, complete child registration, and each child's current
stop proof. Docker proof requires the recorded daemon and full container ID,
successful absence queries for ID, name and ownership label. Exited containers
are insufficient, including containers with restart policies. Legacy sessions
without ownership records remain blocked. Authentication is separately enforced
by the API. Default API startup still does not invent a supervisor adapter.

Successful recovery stores inspected identities and decisions in the same
transaction as the state transition; refused inspections also retain evidence.
Inspection never sends stop/kill requests. A fenced attempt cannot resume;
explicit retry creates a new session. Unmanaged host writers and launchers must
be excluded by deployment ownership.

Keep inspection bounded with host configuration. If termination is needed, perform
it through the lifecycle client and then inspect again; sending a kill request is
not confirmation. Prefer separating explicit stop actions from the verifier's
read-only assessment so recovery does not unexpectedly terminate unrelated work.

## Evidence and integration

Retain session ID, ownership version, inspected identities, inspection timestamps,
parent/supervisor result, each child result, and the final decision and reason.
Do not store credentials or complete process environments. Evidence must be current
under the launch fence, not a cached success from an earlier inspection.

Connect this verifier to the existing RecoveryService and require operator
authorization separately. Reconcile PREPARED proposals before failing an interrupted
session, following the existing recovery workflow. Unknown execution must preserve
the durable admission blocker even when cleanup itself raises an exception.

## Acceptance evidence

Test PID reuse, host reboot identity changes, reused container names, wrong daemon,
late launch completion, restart policies, partial child inventory, permission errors,
timeouts, and loss of the launch fence. Verify none can produce successful recovery.
Test simultaneous recovery and launch attempts against the shared ownership state.

With real containers, demonstrate verified termination and authorized recovery,
plus daemon unavailability leaving the session blocked. Retain inspection evidence
and prove no subsequent claim overlaps the interrupted attempt. Inspect automonisaur
for reusable process and Docker facilities before implementation; bounded lifecycle
and client/config conventions continue to apply.

Run the real offline cancellation/recovery check against a new evidence directory:

```sh
PYTHONPATH=. python -m scripts.check_execution_stop /tmp/smelt-stop-evidence
```

It requires the built `smelt_agent` image and development dependencies for ASGI
requests. It performs real Docker RPC, cancels the protected execution, proves
child removal, rejects unauthenticated recovery, and tests an unreachable daemon
without releasing admission. Environment-only ephemeral credentials then authorize
reconciliation and explicit retry. The isolated vault and JSON evidence retain
identities, stop decisions and audit history without credentials. HTTP transport
is ASGI in this helper; the separate TLS check and future browser demonstration
cover their respective boundaries.
