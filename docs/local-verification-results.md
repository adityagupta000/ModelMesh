# Local Verification Results

This document summarizes the recorded verification campaigns for ModelMesh. It describes tests and observations, not a production-readiness guarantee. The run reports and raw files are the evidence of record; this summary is not a substitute for them.

## Phase 11 current evidence

The corrected CPU campaign ran on December 30, 2026, from base/head
`47cfed4c9f7e377451c99dbc14eeacdab30efa2a` plus the uncommitted harness. This is
distinct from the historical campaigns below. Exact input/image/weight hashes,
packages, resource settings, clocks and recorded dirty state are in
[environment.json](evidence/environment.json). The recorder's later cutoff guard
excludes a terminal response first observed at/after the fixed deadline; all
published successes were well inside their 120-second cutoff. The final summarizer
also uses deterministic wall-time summation. Source hashes distinguish recording
and final tooling; no future commit identity was invented for the run.

[requests.jsonl](evidence/requests.jsonl) contains 72 measured scaling rows,
72 warmups and one separate page stress row.
[summary.json](evidence/summary.json) includes per-run and pooled distributions,
counts, reconciliation, consumer participation, resource observations and transport
attempts. [Testing](testing.md#current-phase-11-procedure) gives reproduction
commands. Independent CLI regeneration matches `submission_measurements` exactly.

| Real tiny-fixture workload                     |                 1 consumer |                3 consumers | Speedup | Improvement | Efficiency relative to 3 |
| ---------------------------------------------- | -------------------------: | -------------------------: | ------: | ----------: | -----------------------: |
| OCR successful jobs / measured seconds         | 18 / 12.407 = 1.451 jobs/s | 18 / 10.594 = 1.699 jobs/s |  1.171× |     17.113% |                  39.038% |
| Silence ASR successful jobs / measured seconds | 18 / 13.547 = 1.329 jobs/s |  18 / 8.797 = 2.046 jobs/s |  1.540× |     53.996% |                  51.332% |

These use all three alternating repetitions per arm, six jobs/run, three
closed-loop client slots, six real warmup jobs/arm, 100 ms nominal polling, and
120-second cutoff. All 72 measured jobs succeeded; no refusals, unknown
submissions, poll errors or unresolved accepted IDs occurred. Each of the three
consumers processed two measured jobs in every three-consumer repetition. All
active/reserved/payload/pending/live-entry counters reconciled to zero. Retained
`starts=1` observations showed no repeat reservation; DLQ membership was not
independently queried for this campaign, and inference calls/final effects were
not independently instrumented. This does not establish exactly-once execution.

Throughput = distinct successes / summed measured wall seconds including drain;
speedup = three-consumer / one-consumer rate; improvement = `(speedup−1)×100`;
efficiency = `speedup/3×100`. JSON retains unrounded inputs/results; this table
rounds to three decimals. The first OCR three-consumer repetition was slower
(4.922 s versus 3.485 s) and remains included. These small CPU measurements neither
establish production capacity nor robust p99, accuracy or linear scaling.

A consumer-only OCR profile measured a 1,137,618,944-byte kernel peak for the tiny
fixture (seven validated jobs), justifying a separate 2 GiB/container comparison
ceiling with headroom. This is not production sizing. The separate 1240×1754 page
request succeeded in 7.062 observed seconds under a 3 GiB ceiling; its kernel
peak was 3,037,650,944 bytes. Sampling was nominally 50 ms; the page kernel peak
includes prior initialization. Neither peak is an upper bound. Initial extras
OOM-killed at 768 MiB; those invalid scaling attempts remain private and are
excluded. No host-wide Docker/WSL memory change, image rebuild or weight download
was needed. Normal workers' effective unlimited memory/swap policy was restored.

WebSocket transport used two disposable v1 rows per model, one warmup and six
measured attempts per matching unary arm. All 24 measured unary attempts passed;
ASR's separate six measured one-chunk gRPC attempts also passed. All 35 attempts
including warmups passed and scratch rows were removed. Whole-file messages and
small samples support no general protocol superiority or incremental-inference
claim. Raw attempts and all timing boundaries are in the summary.

The corrected Artillery validator failed intentionally on a missing-file 422
(exit 1), then authenticated CLI preflight and the safe 30-second 1 arrival/s
schedule passed. The schedule produced 30 HTTP 200 responses: OCR 8, ASR 9,
listing 13; 401/413/422/429/500/503 counts were zero. All 17 unique accepted jobs
reconciled to successful terminals. Artillery timings cover submission/listing;
no per-job end-to-end timestamps were retained for that schedule. Its 0.031-second
final drain is not inference latency. The default 2,250-arrival schedule was not
run. The historical root report below has zero accepted inference requests.

The Phase 11 final gate collected/passed **472 tests**; the separate benchmark suite passed
**38**, with zero failures/skips/warnings. The preceding unchanged baseline passed 434. Two complete real-worker smokes passed (21.85 and 20.71 s), plus interrupted
cleanup (14.11 s); their eight sequential latency samples validated both models.
Earlier new-test loop-scope and zero-clock failures are retained, followed by
successful corrected gates. Existing tests were not weakened or skipped.

Historical raw artifacts were independently reopened: P04 before accepted 12,000,
retained 10,024, missing **1,976**; after accepted 10,000 and explicitly refused
2,000, with exact terminal sets and zero missing/unexpected IDs using stubbed
inference. P05 healthy-job waiting changed 14.054 to 0.037 s in its controlled
stub experiment; retry delays, six crash cases and capacity states were checked.
P06's keyed 20-call experiment changed 20 IDs to one; setup/auth differences
prevent a general workload reduction claim. P09's eight exhaustive boundary
cohorts were deterministic routing decisions. P10's four seven-ID persistence
cases retained exact semantic outcomes; AOF everysec is not zero-loss durability,
a recovery-time guarantee, host-failure coverage or HA. These remain historical
source revisions, not P11 performance. A small current backlog-export check
separately reconciled 3 accepted + 2 refused synthetic jobs.

The retained local cluster's stale private credential paths were repaired using
its verified existing key. Safe restart preserved node/PVC identities and retained
Redis keys; real OCR and ASR succeeded. It was gracefully stopped again. Existing
containers, images, volumes, networks and caches were preserved. Completed
experiments were stopped to release memory; temporary P11 extras were removed.

## Reproduce calculations and interpret observations

Run `python scripts/benchmark_inference.py summarize --requests docs/evidence/requests.jsonl --output <new-private-file>`. The output refuses overwrite and must structurally equal `summary.json.submission_measurements`. Public rows retain sanitized job/consumer references, exact fixture digests, monotonic offsets, attempts/acceptance/outcomes and timer boundaries. `environment.json` distinguishes recording and final harness hashes; the measurement tree was dirty and must not be relabeled as a later clean commit. Regeneration verifies arithmetic, not model accuracy or provenance by itself.

Linear percentile: sort x, rank r=(n−1)p, interpolate x[floor(r)] and x[ceil(r)]. For x=[1,2,3,4] seconds, p50 is 2.5 and p95 is 3.85. Empty populations are unavailable; n=1 yields that observation, not a tail distribution. Report failures/refusals/unknowns separately and never average run percentiles to obtain a pooled percentile. Pool raw observations for the stated cohort.

Worked OCR speedup: (18/10.594)/(18/12.407)=1.171134604492412; efficiency is 100×1.171134604492412/3=39.03782014974707%. ASR: (18/8.797)/(18/13.547)=1.5399568034562525; efficiency 51.331893448541756%. Improvement is (ratio−1)×100, not a percentage-point allocation deviation. Acceptance percentage uses accepted responses/offered requests, whereas successful-job percentage uses distinct successful/unique accepted jobs. Replay responses are not new jobs. Wall-time throughput includes drain and excludes separately labeled warmups. No worker-start timestamp is established by polling's first processing observation.

The contained summary additionally records enqueue and first-observed-terminal distributions, socket ready/final boundaries, sampled Redis/CPU/memory and consumer participation. Resource peaks are sampled or kernel lifetime peaks as labeled, not continuous bounds. The page request is n=1 and separate from scaling. Pooled tiny-fixture rates do not predict large-page throughput.

## Historical reconciliation boundaries

### Test-count progression

| Checkpoint            | Cases passed | Evidence and interpretation                                                                                                  |
| --------------------- | -----------: | ---------------------------------------------------------------------------------------------------------------------------- |
| Original baseline     |          102 | Six retained historical stdout runs record 102 passes and eight warnings; these are not current-suite results.               |
| P01 isolated tests    |          141 | Reported checkpoint; raw local stdout was not recovered in the documentation verification record. Treat as reported history. |
| P04 lifecycle         |          220 | Historical collected/passed gate; zero failures/skips, two warnings.                                                         |
| P05 recovery          |          236 | Historical collected/passed gate; zero failures/skips, two warnings.                                                         |
| P06 replay            |          266 | Historical collected/passed gate; zero failures/skips, two warnings.                                                         |
| P07 accounts          |          292 | Historical collected/passed gate; zero failures/skips, two warnings.                                                         |
| P08 direct transports |          371 | Historical collected/passed gate; zero failures/skips/warnings.                                                              |
| P09 registry          |          434 | Historical collected/passed gate; zero failures/skips/warnings.                                                              |
| P10 persistence       |          434 | Unchanged historical suite count; separate persistence experiments are not extra pytest cases.                               |
| P11 measurements      |          472 | Historical collected/passed gate; 38 benchmark cases are a subset, not 38 additional cases.                                  |
| Final correction      |          494 | 472 + 22 fault-lifecycle safety cases; current collected suite. See [test catalog](testing.md#collected-regression-catalog). |

These counts describe executions, including parameter cases, rather than line or
behavior coverage. No intermediate count is inferred for an unlisted phase.
Historical raw logs are not tracked reproduction inputs; a new developer can
collect and run the current suite from the tracked tests, while independently
replaying each old revision also requires its historical environment and inputs.

### Worked historical calculations

For the original controlled trim trial, missing IDs are the set difference
`accepted − retained`: 12,000 − 10,024 = **1,976**. The corrected trial offered
12,000, accepted 10,000 and explicitly refused 2,000: acceptance is
`10,000/12,000 × 100 = 83.333%`; refusal is `16.667%`. Exact accepted, retained and
successful terminal sets matched, so missing accepted IDs were zero. The workload
used stub inference after admission, not 10,000 real OCR jobs. The current
[guarded backlog command](operations.md#isolated-backlog-verification) can repeat
the supported correctness experiment on its own isolated Redis.

In the two-job stub retry experiment, healthy B's observed wait decreased from
14.054 seconds to 0.037 seconds: absolute reduction `14.054 − 0.037 = 14.017 s`,
relative reduction `(14.054 − 0.037)/14.054 × 100 = 99.737%` after rounding.
The execution order changed from A,A,A,A,B to A,B,A,A,A. This demonstrates removal
of blocking retry sleep in that controlled case, not a model throughput gain.

The keyed submission trial produced one distinct job ID from 20 matching calls,
versus 20 IDs without replay protection: `(20 − 1)/20 × 100 = 95%` fewer IDs in
that setup. Authentication/setup differences prevent a general workload claim;
it measures submission deduplication, not inference exactly-once execution.
The [idempotency tests](../tests/test_idempotency.py) additionally cover one owner
using two API keys and concurrent requests.

Each of the four persistence cases (restart, recreate, abrupt process exit and
Kubernetes pod replacement) compared **seven acknowledged IDs with seven recovered
IDs**, then checked semantic state and final outcomes: six successes and one
intentional saved failure. `7/7 × 100 = 100%` is the observed recovery fraction in
each fixture, not a guaranteed durability probability. Exact ID equality and
payload/owner/binding/PEL/TTL checks matter more than a count alone. These old raw
snapshots are private; [Operations](operations.md#verification-and-recovery)
documents supported isolated reruns. Fully cold builds and fresh live ClickHouse
schema verification remain unperformed.

The original audit used exported snapshots, while subsequent verification recovered ignored raw files. Historical queue counts were 12,000 accepted, 10,024 retained and 1,976 missing in the controlled original trim trial; do not repeat the audit's unsupported 1,968 as that trial's raw count. Corrected admission refused excess work explicitly. The original Artillery artifact [http-report.json](../http-report.json) records 760 OCR errors, 764 ASR errors and 726 listing successes: 760+764+726=2,250 requests and zero accepted inference. Aggregate 2/4/29 ms quantiles therefore cannot be attributed to accepted inference.

Private historical raw files are not a public reproducibility mechanism. Historical numeric campaigns lacking tracked raw observations are retained here only as qualified historical observations, not fresh benchmarks. Their full raw provenance/derivations remain in the private verification record. The original transport campaign had severe page failures; survivor timing comparisons cannot establish general protocol superiority. Original processing-log duplicates counted attempts rather than duplicate final results. Synthetic retries and admission trials are correctness exercises, not model capacity or production failure-rate measurements. No causal build-speedup percentage, accuracy score, production capacity, HA or exactly-once guarantee is established.
