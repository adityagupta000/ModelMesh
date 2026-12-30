# Registry and canary

Registration stores metadata in PostgreSQL. It does not deploy a consumer or change model weights. The queued REST path uses the selected record's `worker_name`; the direct WebSocket path uses its protocol and endpoint. Multiple labels pointing to one worker execute that worker's installed weights. Registry reads remain on each request, without a cache.

## Version rules

New versions are ASCII strings matching `^v(0|[1-9][0-9]*)$`, at most 32 characters including `v`. Examples: `v0`, `v1`, `v9`, `v10`. New aliases such as `v01`, Unicode digits and signed numbers are rejected with 422. Names and versions cannot be changed by PATCH.

Inventory existing rows before upgrading. No IDs or legacy labels are rewritten or deleted. Exact legacy pins remain readable. Ambiguous active numeric identities such as `v1` and `v01`, or malformed labels in a multi-version routing set, stop unpinned selection with 503 and require an operator to review the affected model. The manual guard reports that model and makes no change. Do not silently rename or merge rows. A canonical registration conflicting with a legacy numeric alias returns 409.

## How a model version is chosen (REST)

Explicit `?version=v2` uses that exact label: unknown or deleted is 404, disabled is 503. Without a pin, no undeleted row is 404; only disabled rows are 503, including a model whose only version is disabled `v2`. One active version is used directly. With two or more active versions, the lowest numeric version is stable and the highest is canary. Intermediate versions receive no unpinned traffic.

The gateway draws an inclusive integer from 1 through 100. A roll at or below the highest active row's `canary_percent` selects it; otherwise the stable row is selected. Thus 0 selects stable and 100 selects canary. Other rows' percentages have no effect. Finite random samples need not equal the configured percentage. Selection, acceptance, completion and successful model execution are different measurements.

Model detail and WebSocket inference retain their default exact `v1` lookup. WebSockets do not use canary routing. Matching REST idempotency replays return the original job ID and selected version before consulting current routing, even after a percentage change or original version disablement; quota and ownership checks still apply. No additional payload, queue entry or reservation is created.

## Registration and administrative updates

POST, PATCH and DELETE require a live admin API key. Non-admin keys receive 403 and invalid or revoked keys receive 401. Duplicate registration returns 409, malformed model UUIDs return 422, and unknown or deleted update targets return 404. Public model reads omit `endpoint` and `worker_name`. Database availability failures return a sanitized 503.

A combined route must have a nonempty worker identifier and an exact approved destination compatible with its protocol. `MODEL_MESH_WORKER_ENDPOINTS` is a comma-separated allowlist. Defaults are `http://doc-ocr-worker:8001/infer`, `http://asr-worker:8002/infer`, `doc-ocr-worker:50051` and `asr-worker:50051`. These are internal service ports in Compose and Kubernetes, regardless of host mappings. Add legitimate custom destinations explicitly before registration. HTTP(S) uses a full URL with an inference path; gRPC uses host:port without a scheme. Credentials, fragments, queries, suffix hosts and unapproved paths are rejected. Redirects remain disabled.

PATCH locks the record and validates the merged configuration transactionally. Omitted fields retain their values; only description accepts explicit null. Change protocol and endpoint together:

```bash
curl -X PATCH "http://localhost:8000/v1/models/$MODEL_ID" \
  -H "Authorization: Bearer $ADMIN_KEY" -H 'Content-Type: application/json' \
  -d '{"protocol":"grpc","endpoint":"doc-ocr-worker:50051","supports_streaming":false}'
```

HTTP ASR with `supports_streaming=true` is valid because only gRPC uses this capability. The known OCR worker has no streaming RPC, so that gRPC combination is rejected. Registration does not verify worker health or provision weights. Configuration changes affect subsequent selections; accepted jobs retain their original metadata.

## The rollback guard

`gateway/canary_guard.py` is an optional manual CLI, never scheduled by this phase. It queries one configured look-back window of final completion metrics. At 0% it returns noop. At 100% it holds because there is no comparable stable cohort. At 1–99% it retains the minimum-count, error-delta and starvation diagnostics. Starvation alone cannot authorize PATCH: completion metrics include pinned jobs, omit unfinished jobs and can be dropped during telemetry failures. Direct WebSocket calls are absent.

Dry run is the default. Applying an error-rate rollback requires all of:

- `--apply` and an `ADMIN_KEY` environment value;
- `--rollout-started-at` with a past, explicit UTC offset;
- one full `--window-min` window elapsed since that start;
- `--confirm-comparable-window`, confirming comparable unpinned traffic and healthy metrics;
- both cohorts at least `--min-requests` (default 30) and canary minus stable error rate strictly above `--error-delta` (default 0.10);
- available metrics and a fresh registry read with the same active IDs, versions and percentages.

```bash
python gateway/canary_guard.py --window-min 10
# Set ADMIN_KEY privately. Use the actual UTC rollout start, after waiting a full window:
python gateway/canary_guard.py --apply --window-min 10 \
  --rollout-started-at "$ROLLOUT_STARTED_AT" --confirm-comparable-window
```

Missing assurances produce raw diagnostics plus an ineligible/hold state and no write. A valid rollback PATCH changes only that canary ID's percentage to zero. The final read and PATCH are separate requests: an administrative race remains. Coordinate operators. This is not a statistically validated rollout system and offers no automatic promotion, health-based routing or guaranteed rollback.

## Upgrade and rollback

No P09 schema migration is introduced. Existing SQL uniqueness and range constraints remain; canonical versions and endpoint policy are application validation, not database regex constraints. The guarded test runner skips historical migration 003 when `supports_streaming` already exists, preserving a customized ASR v1 false value. Do not replay that historical UPDATE manually on an upgraded database; see [Data stores](data-stores.md#migrations).

Before deployment inventory aliases and custom destinations, configure the allowlist, and coordinate any operator remediation. Preserve all IDs, users, credentials and requests. To roll back software, stop new admissions and direct calls, drain/reconcile queued, delayed and pending work with compatible workers, then restore matching prior gateway/configuration. Preserve data, volumes and idempotency bindings. Older gateway code reintroduces permissive destinations, alias ambiguity and unsafe guard application; keep the manual guard disabled until reviewed.

## Decision reference and worked examples

Source: [versioning.py](../gateway/versioning.py) `select_stable_and_canary`; [main.py](../gateway/main.py) `get_model_with_canary`; [canary_guard.py](../gateway/canary_guard.py) `decide` / `apply_eligibility`. Values below are configured policy or arithmetic examples, not measured allocation.

| Guard condition, in source order                   | Diagnostic                     | May operator apply?                                                               |
| -------------------------------------------------- | ------------------------------ | --------------------------------------------------------------------------------- |
| p=0                                                | noop                           | No rollback needed                                                                |
| p=100                                              | hold, no stable comparator     | No                                                                                |
| 1≤p≤99, stable count < minimum                     | hold                           | No                                                                                |
| expected ≥ minimum and canary count < 0.2×expected | rollback starvation diagnostic | No on starvation alone                                                            |
| canary count < minimum                             | hold                           | No                                                                                |
| canary error fraction − stable fraction > delta    | rollback                       | Only with full elapsed window, confirmations, samples, metrics and unchanged pair |
| Otherwise                                          | hold healthy                   | No                                                                                |

Expected canary completions = stable completions × p/(100−p). At p=20 and stable=200 this is 50, and the starvation cutoff is 10, strictly less than that cutoff. At p=100 the ratio is undefined and the guard holds. Defaults are minimum 30, delta 0.10 and lookback 10 minutes; error delta is an absolute fraction (10 percentage points), not 10% relative increase. Pinned traffic, completion lag, warm-up and dropped telemetry invalidate a naive allocation interpretation.

For active v1/v2/v10 with v10 at 20%, rolls 1–20 choose v10 and 21–100 choose v1; v2 gets no unpinned traffic. At 0% all unpinned choices use v1 and at 100% all use v10. A pinned v2 request still uses v2. To deploy distinct weights, build/deploy a separate worker destination and configure its allowlist/worker identity before registering its row. A second row pointing at the original worker runs the same weights.

### Adding a model or a version

Provision the actual inference server/consumer and weights, verify health and a real request, add its exact destination to the gateway allowlist, then use the admin registration example in [API](api.md#post-v1models-admin). Choose a unique canonical version and matching worker identifier. Inspect the returned ID and public listing. If registration fails, preserve existing rows; do not bypass destination validation.

### Running a canary

Keep the candidate percentage at zero while verifying pinned requests, then coordinate a percentage change and record the actual UTC start. Wait a full comparable metrics window, inspect counts/errors and run the guard dry. Apply only after the documented conditions and operator review. Rollback changes percentage to zero; verify new unpinned routing and preserve accepted jobs. No automatic promotion, weight deployment or rollback daemon is supplied. Measured deterministic/random allocation campaigns and their different sampling methods are in the [results ledger](local-verification-results.md).

## Selection and manual guard flow

```mermaid
flowchart TD
    R[REST infer after quota and bytes] --> B{Matching retained replay}
    B -->|yes| E[Return original queued response]
    B -->|no| P{Exact version supplied}
    P -->|yes| X[Exact registry lookup]
    P -->|no| A[Read active versions]
    A --> V{Active version count}
    V -->|one| S[Use sole active row]
    V -->|multiple| N[Validate numeric identities]
    N --> C[Lowest stable and highest canary]
    C --> D[Roll 1 through 100 against highest percentage]
    D --> Q[Atomic admission retains choice]
    X --> Q
    S --> Q
    M[Operator guard] --> H[Read completion metrics]
    H --> G{Apply eligibility and unchanged pair}
    G -->|authorized rollback only| U[PATCH canary percent to zero]
    G -->|insufficient or ambiguous| O[Report hold or advisory diagnostic]
```

The guard does not intercept inference, deploy weights or promote a candidate. A final-read/PATCH race remains. Disabled/unknown/malformed routing outcomes follow the status rules above rather than this success-oriented selection diagram.
