# Pi reflection analysis

`PiReflectionClient(vault, client=PiClient(...))` is an asynchronous reflection
provider for `EvolutionEngine`. It reuses pi's bounded transport, deadlines,
settlement rules and environment credentials. It does not train a model or
establish that a strategy improves outcomes.

Initialize accepted snapshot mode through `StrategySnapshotClient` before using
this provider. Analysis without that gate is rejected before invoking pi, so a
proposal cannot bypass evaluation through the legacy hotloader's merge behavior.
See [activation and restoration](strategy_activation.md).

The client requires evidence for one session belonging to the supplied issue.
`EvolutionEngine.reflect_session_async(issue, session_id)` obtains exact-session
observations and results through `CriticModule`, invokes analysis, validates the
result and deduplicates its persisted proposal by session. The coordinator awaits
asynchronous reflection while retaining compatibility with synchronous adapters.
Standalone callers of `reflect_session` must await its result when the configured
provider is asynchronous; use `reflect_session_async` for a uniform async API.

The prompt includes the complete selected evidence without truncation. Exceeding
`ReflectionConfig.max_evidence_bytes` (default 1 MiB) fails before inference. Model
events are retained with host-owned session/issue identities and the source
`pi-reflection`. The result must be JSON null or a strict `StrategyProposal`;
duplicate keys, unknown fields, invalid configuration and nonfinite values fail.
Null means no proposal. Provider errors and cancellation propagate, preserving
earlier observations and creating no configuration update. Cancellation through
the coordinator retains the RUNNING claim for explicit recovery.

Connect the provider explicitly:

```python
analysis = PiReflectionClient(vault, PiClient(pi_config))
evolution = EvolutionEngine(database_path, analysis)
```

To verify real analysis separately from real execution, run:

```sh
PYTHONPATH=. python -m scripts.check_reflection /path/to/new-evidence
```

The helper creates a clearly labeled synthetic failed attempt, invokes the real
configured pi provider, and requires a validated proposal while the accepted
snapshot remains empty. It retains a separate vault and JSON export on failure
as well as success. Select the provider/model using the existing `SIFH_PROVIDER`
and `SIFH_MODEL` settings. This smoke check does not demonstrate a live execution
failure, paired strategy comparison, improvement, or production activation.

Live check on 2026-11-09 with pi 1.4.0 and the existing
`ollama_gpu_1080ti_tailscale` / `local` provider succeeded under a 600-second
deadline. Session `961626e1-674f-4e50-9414-24f9b109d089` retained 890 analysis
events, persisted proposal version 1 and left accepted version 0 unchanged.
Evidence is retained in `/tmp/sifh-live-reflection-20261109-retry`. An earlier
180-second attempt timed out with 1,597 retained events and no update. These
results establish live transport and proposal persistence for the synthetic
fixture, with no claim about strategy quality.
