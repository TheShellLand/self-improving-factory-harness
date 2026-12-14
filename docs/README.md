# SMELT documentation map

[PROJECT.md](../PROJECT.md) is the progress ledger. A written acceptance contract
specifies future behavior; it does not establish implementation or live verification.
Use each guide's evidence and limitations when assessing readiness.

## Existing setup and component guides

| Guide | Purpose |
| --- | --- |
| [Runtime](runtime_guide.md) | Environment, Docker helpers, verification commands, and Git boundaries |
| [Deployment](deployment.md) | API startup, persistent volumes, replacement, and current access restrictions |
| [Operator console](operator_console.md) | Native host worker, browser controls, immutable goal admission and live Chrome verification |
| [Automonisaur reuse](automonisaur.md) | Reuse decisions and config/client conventions |
| [Pi client](pi_client.md) | Implemented host RPC client, runner, event persistence, and live-check helper |
| [Recovery](recovery.md) | Audited recovery service/API with explicit authorization and supervised stop proof |
| [Strategy evaluation](strategy_evaluation.md) | Fixed suite, implemented collection/scoring, evidence verification, and adoption limits |
| [Reflection analysis](reflection_client.md) | Bounded pi analysis of exact-session evidence; inactive proposals |
| [Strategy activation](strategy_activation.md) | Opt-in evaluated activation, exact restoration, and captured task versions |

## Acceptance contracts and verified scope

| Phase | Contract | Current scope |
| --- | --- | --- |
| 8 | [Goal completion](goal_completion.md) | Durable text/source loops, immutable operator admission and live browser correction |
| 8 | [Event latency](event_latency.md) | Live source/host measurement with explicit uncertainty; no sub-50 ms guarantee |
| 9 | [Docker RPC](docker_rpc.md) | Real-container inference, bounded transport and supervised lifecycle evidence |
| 10 | [Proposal verification](proposal_verification.md) | Isolated checks and exact-evidence promotion enforcement verified |
| 11 | [Scheduling](scheduling.md) | Durable exclusive admission, controls and real-container recovery verified |
| 12 | [Strategy activation](strategy_activation.md) | Opt-in gate/restoration tests and live regression refusal; no autonomous authorization |
| 14 | [Operator authorization](operator_authorization.md) | Environment-owned identity, role checks and real TLS verification |
| 14 | [Execution stop](execution_stop.md) | Durable host/child identities and launch fencing; unknown state refuses recovery |
| 14 | [Backup and restore](backup_restore.md) | Consistent capture, unreachable commit retention and isolated restoration verified |

Follow PROJECT.md dependencies when implementing these contracts. In particular,
a scheduler or browser control must not bypass unresolved execution, authorization,
or proposal verification boundaries. Run the verification appropriate to the actual
change and record only the scope supported by retained results.
