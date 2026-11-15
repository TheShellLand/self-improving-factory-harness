# Multi-step goal completion contract

Status: bounded durable text/source loops and live correction are implemented.
PiRunner performs one structured invocation per iteration. The `/goal` operator
interface binds admission to immutable host policies and selects the runner from
that durable record. See [operator console setup](operator_console.md).

`core.goal.TextGoalRunner` provides an opt-in text-only building block around a
runner such as `PiRunner`. The host supplies requirement descriptions and pure,
synchronous summary verifiers. It repeats unsuccessful verification with prior
feedback, rechecks every requirement on the final summary, and records iteration
results and decisions through vault observations. `GoalConfig` bounds iterations,
elapsed time, repeated unchanged results, and each serialized result size.
Source proposals are rejected. Cancellation and storage errors propagate.
Use a PiRunner configured with the same vault to retain protocol events.

Pass `goal_store=GoalStore(vault)` to enable durable admission. Database
initialization creates the additive `goal_runs` table. Each session can start
only one goal, tied to its active issue claim. Progress updates use version checks
and commit atomically with observations carrying the goal ID and version.
`GoalStore.inspect(session_id)` reads persisted requirements, status, and latest
progress; earlier progress remains in the audit signals. Cancellation leaves the
goal and session RUNNING. Reopening the database does not authorize continuation:
duplicate starts are rejected, including after a goal finishes. Existing session
recovery and explicit retry create a new session; historical goals stay intact.
`tests/test_goal_store.py` verifies restart, stale updates, cancellation, and
rollback on audit failure using temporary SQLite.

The text building block accepts explicit `verifier_policy` metadata; production
admission must supply a host policy identity/version. A `/goal` interface and
automatic restart continuation are separate. Transport output bounds and
cleanup remain the wrapped runner's responsibility. Malformed results and agent
failures propagate without retries. Verifiers must not block the event loop.
Only expiration of the runner's own deadline becomes an incomplete deadline
outcome. Transport and storage timeouts propagate to the coordinator, preserving
their failure identity. Deadline cancellation waits for the wrapped runner's
cleanup; this does not independently prove child-process termination.
`tests/test_goal.py` covers the injected-runner scope. Run
`PYTHONPATH=. python -m scripts.check_live_pi --goal /path/to/new/evidence-directory`
with the configured interpreter for a live two-iteration check. The helper asks
for an intentionally incorrect draft followed by its correction; it rejects a
single correct answer as insufficient evidence of iteration. The 2026-11-09
check passed with retained evidence documented in PROJECT.md.

## Ownership and completion

The host must own a goal identifier, immutable acceptance requirements, and a
versioned record of progress linked to the claimed issue and session. Model text
may propose progress but cannot change requirements or set the terminal state.
Each requirement needs a host-selected verifier and retained evidence. Unsupported
requirements must block completion with an explicit reason.

An assistant response, `agent_end`, `agent_settled`, and an ExecutionOutcome with
`success=true` establish neither requirement satisfaction nor overall completion.
The host declares completion only after every requirement passes verification
against the final artifacts. Code requirements additionally depend on Phase 10's
isolated checks and exact-proposal promotion; model approval cannot replace them.

## Iteration and stopping

Within one exclusive issue claim, the runner repeatedly supplies the original
requirements, verified progress, and previous failure evidence to the agent.
After each settled response it validates the structured result, records the
attempt, and verifies progress before deciding whether another iteration is needed.
Because PiClient currently starts a fresh process per operation, continuation
must explicitly carry this context rather than assume persistent pi memory.

Host configuration must bound total elapsed time, iteration count, and retained
output. Exhausting a bound records an incomplete outcome with unsatisfied
requirements; it must never close the issue as successfully completed. Repeated
unchanged progress must stop with a recorded reason under a configured limit.
Malformed results, transport failures, and verifier failures retain their evidence
and follow an explicit bounded retry policy. No unbounded retry is permitted.

Cancellation preserves the existing unresolved RUNNING claim. Restart must not
automatically launch another invocation until recovery confirms execution has
stopped. Unknown cleanup status blocks subsequent work. Durable continuation and
automatic scheduling remain dependent on Phases 11 and 14.

## Evidence and acceptance checks

Persist the goal/version, requirement identifiers, iteration number, invocation
events, structured result or error, verifier identity and result, artifact hashes
where applicable, and host stopping decision. Distinguish intermediate iteration
results from the coordinator's final session RESULT. A storage failure must stop
execution through the client's cleanup path rather than silently lose evidence.

Implementation acceptance requires tests demonstrating:

- An early model success with unmet requirements triggers another iteration.
- Multiple iterations finish only when all host verifiers pass.
- Changed final artifacts invalidate earlier verification of those artifacts.
- Unknown requirements, malformed output, and verifier errors cannot yield success.
- Iteration, time, output, and no-progress limits stop with incomplete evidence.
- Cancellation, uncertain cleanup, and restart cannot create overlapping runs.
- Storage failure stops execution and preserves already committed observations.
- Proposed source changes remain subject to the gatekeeper and Phase 10 checks.

A live demonstration must retain at least two iterations and show the unmet
requirement after the first, the final verification evidence, and the resulting
session/issue states. Passing simulated tests alone cannot complete the Phase 8
live goal-loop milestone.

## Source goals

`SourceGoalRunner(runner, vault, verification, SourceGoalConfig(...))` reuses the
text loop's budgets and stopping rules. The host must set an immutable tuple of
canonical `source_files`; only those bounded regular-file contents enter model
context, and only their replacements can satisfy the goal. The acceptance
requirement is every host-selected isolated check against the exact proposal,
not arbitrary requirements inferred from the user's prose. Source checks use
the existing `ProposalVerificationClient`, including its exact base/content/image
binding and isolation rules. Bounded failure feedback drives the next iteration.

The goal stores immutable acceptance metadata and its digest, including verifier
identity, check policy, requirements, allowlist and limits. Policy drift refuses
further verification. Every Docker invocation has a separate durable history row;
one stopped invocation cannot erase an earlier uncertain child. Both launch and
cleanup must agree on the actual daemon identity before recording STOPPED.

A passing source candidate remains RUNNING. The coordinator independently verifies
and promotes it through CommitService, then `GoalStore.complete_source` requires
the APPLIED commit's verification manifest to match that candidate before storing
VERIFIED. Changed artifacts/messages cannot reuse earlier goal acceptance. A
commit that survives a later storage failure remains subject to normal recovery;
it is never silently undone or retried by the goal runner.

After building the API and agent images, run with environment credentials:

```sh
PYTHONPATH=. python -m scripts.check_source_goal /tmp/new-source-goal-evidence \
  --provider local-provider --model available-model \
  --base-url http://model-host:11434/v1 --credential-name MODEL_API_KEY
```

The helper deliberately requests a wrong first file and a corrected next file,
retaining actual model events, both check decisions, immutable acceptance policy,
all child invocations and the verified commit. It requires at least two iterations
and final VERIFIED state. The 2026-11-14 run retained session
`83c2b173-1fa6-4cb0-8e70-f1ab2e514f28` and disposable commit
`4b19d823af64caeab31b75754029260afccca7c8` under
`/tmp/sifh-live-source-goal-retry-20261114`. The prior malformed response remains
retained separately; strict result parsing was preserved.
