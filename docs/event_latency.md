# Live event latency measurement protocol

Status: implemented and live-measured with explicit clock uncertainty. These
measurements do not validate the former sub-50 ms claim.

## Define the measurement

Report separate quantities with explicit units:

- Operation duration: host monotonic time from request dispatch to validated final
  result or failure, including provider retries within the operation.
- Time to first event: host monotonic time from dispatch to the first received
  protocol event, identifying that event's type.
- Inter-event interval: difference between consecutive host receipt timestamps.
- Source-to-host latency: time between production of an identified event at the
  source and receipt of that same event at the host.

The first three quantities do not establish source-to-host latency. Provider
inference time, batching, and idle periods affect receipt intervals. Do not label
those intervals network latency or use them to substantiate a sub-50 ms claim.
Specify the receipt boundary: complete JSONL record available, decoded record, or
callback invocation. Do not mix boundaries in one distribution.

## Clock and correlation requirements

Use a monotonic host clock for local durations. Never subtract monotonic values
from different processes or machines without a demonstrated common clock domain.
A source-to-host result requires source instrumentation, unique event correlation,
and a documented clock relationship. If synchronized wall clocks are used, retain
clock offset and uncertainty estimates before and after the run. Include that
uncertainty in reported bounds. Negative or ambiguous samples are invalid and
must be counted and explained rather than clipped to zero.

Without source timestamps and a validated clock relationship, mark transport
latency unavailable and report only the supported host measurements. An RPC
request/response round trip is a separate metric; halving it does not establish
one-way event latency.

## Reproducible collection

Use the documented live-check workflow in the runtime and pi client guides.
Retain source revision, pi version, provider/model identifiers, host and transport
kind, nonsecret execution settings, event limits, and the session and issue IDs.
Record whether execution is host-based or container-based. Do not mix warmup,
reconnect, retry, or different transport runs without explicit grouping.

Choose the sample count and run count before collection. Record every attempted
run, including failures, timeout, cancellation, and output-budget exhaustion.
Keep ordered event identifiers and receipt timestamps linked to retained session
evidence. Source instrumentation, when available, must preserve event ordering
and identify any added overhead. Never persist credentials or provider secrets.

## Analysis and acceptance

Report sample counts, missing or invalid samples, event-type groups, minimum,
median, p95, p99, and maximum. State the percentile calculation convention and
avoid strong tail claims from small samples. Keep failed runs visible separately;
do not silently remove slow observations or retries from a claimed distribution.

A claimed threshold must name the metric, event population, percentile or maximum,
clock uncertainty, and tested environment. Evidence from one environment does not
establish a universal guarantee. Publish a machine-readable summary alongside
raw retained timing evidence and a reproducible analysis command.

Before implementing analysis, inspect automonisaur for reusable statistics and
clock helpers. Test empty and singleton input, ordering errors, duplicate event
identifiers, nonfinite values, missing source timing, clock uncertainty, and
percentile calculation. Verify analysis cannot mutate the retained vault.

Complete the live measurement task only after an actual run and reproducible
analysis support the reported metric. If only receipt intervals are available,
leave source-to-host latency unchecked in PROJECT.md and state the instrumentation
needed to finish it. This protocol alone completes only measurement design.

## Instrumented collection and read-only analysis

Build the agent image and add `--latency` to the documented
`scripts.check_live_container` invocation. The helper predeclares one run, all
nonresponse RPC events and five calibration samples at each endpoint. A Node
preload stamps each complete RPC record at pi's source emission boundary with
a process UUID, increasing sequence and monotonic nanoseconds. The host records
complete JSONL record availability before JSON decoding. Source JSON parse/encode,
added metadata and backpressure are included; provider inference before event
production is outside this transport metric.

Each calibration executes Node in that same container and brackets its monotonic
sample with host monotonic readings. The offset must lie inside that interval.
Analysis intersects all before/after intervals and explicitly assumes a constant
offset within those bounds during the operation. Disjoint intervals reject the
measurement. No assumption of symmetric network delay or half-RTT latency is used.
Every event retains a point estimate and lower/upper bounds; negative or ambiguous
samples are counted and excluded from the usable distribution without clipping.
Groups and R7 percentile interpolation are reported. The host also records actual
request dispatch, first event and settlement times separately from calibration.

```sh
PYTHONPATH=. python -m scripts.analyze_event_latency /tmp/live-evidence/evidence.json
```

This command opens no vault connection and writes nothing. Its JSON includes the
evidence SHA-256, operation and first-event durations, inter-event intervals,
calibration uncertainty, per-event bounds and grouped usable distributions.
Redirect output to a separate `latency.json` to retain it. Seven tests cover
clock drift, malformed/duplicate/unordered samples, empty/singleton inputs,
missing/negative/ambiguous timing, percentiles, reproducibility and a real Node
preload. Read-only analysis preserves both evidence and vault bytes.

## Retained live results

The 2026-11-14 successful run used pi 1.4.0,
`ollama_gpu_1080ti_tailscale` / `gemma4:12b`, and source base `340ca84` plus
the exact measured file hashes retained in evidence. Session
`f8b90030-44fc-48ee-b661-fb5a58157b27` is under
`/tmp/sifh-live-latency-retry-20261114`. It completed in 10.157 seconds including
startup/calibration, or 8.479 seconds from request dispatch to RPC settlement;
time to first event was 2.747 ms. Of 156 events, 70 had nonnegative lower bounds,
86 were ambiguous, and none were missing or definitively negative.

Clock uncertainty was ±26.356 ms. For the usable subset, point estimates had
minimum 26.406 ms, median 28.790 ms, p95 34.681 ms, p99 36.065 ms and maximum
36.287 ms. The corresponding p95 interval was 8.325–61.037 ms; the maximum
upper bound was 62.643 ms. Small populations and broad clock bounds limit tail
claims, and these subset statistics are not a guarantee for all events.

The preceding attempt timed out when the local Tailscale connection was stopped.
It is retained and analyzed separately in `/tmp/sifh-live-latency-20261114`:
36 RPC events, 16 usable and 20 ambiguous, with ±26.581 ms uncertainty and FAILED
application outcome. It is not pooled with the successful inference run.
