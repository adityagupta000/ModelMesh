# Operations

Configuration reference, sizing, monitoring, routine tasks and troubleshooting. For first-time setup see [Getting started](getting-started.md).

## Configuration reference

Every environment variable the code reads (found by searching the whole codebase). Defaults are the values in code.

### Gateway

| Variable              | Default                                      | Meaning                                                                                                        |
| --------------------- | -------------------------------------------- | -------------------------------------------------------------------------------------------------------------- |
| `DATABASE_URL`        | `postgresql://user:pass@localhost/modelmesh` | Postgres connection. Compose uses `…@postgres/modelmesh`; Kubernetes reads it from `db-secret`                 |
| `REDIS_URL`           | `redis://localhost:6379`                     | Redis connection                                                                                               |
| `JWT_SECRET`          | `change-me-in-production`                    | JWT signing key. If left at the default a warning is logged but the gateway still starts                       |
| `MAX_UPLOAD_BYTES`    | `10485760` (10 MiB)                          | Upload cap for REST and WebSocket; also sets uvicorn's `--ws-max-size` and the gRPC message limit (plus 1 MiB) |
| `PAYLOAD_TTL_SECONDS` | `3600` | Maximum admission-to-completion deadline in seconds; overdue work becomes failed |
| `MAX_ACTIVE_JOBS` | `10000` | Positive active-job cap across worker streams; legacy `STREAM_MAXLEN` fallback |
| `QUEUE_MEMORY_BUDGET_BYTES` | unset | Optional positive downward override of 128 MiB when Redis is unlimited, otherwise 80% of maxmemory |

### Workers

| Variable           | Default                              | Meaning                                                                        |
| ------------------ | ------------------------------------ | ------------------------------------------------------------------------------ |
| `WORKER_NAME`      | `doc-ocr-worker` / `asr-worker`      | Consumer group is `{WORKER_NAME}_group`; must equal the registry `worker_name` |
| `REDIS_URL`        | `redis://redis:6379`                 |                                                                                |
| `RECLAIM_IDLE_MS`  | `300000`                             | How long an entry must be idle before another consumer reclaims it             |
| `GRPC_MAX_WORKERS` | `10` (3 in the Kubernetes manifests) | gRPC server threads                                                            |
| `MAX_UPLOAD_BYTES` | `10485760`                           | gRPC message size limit (plus 1 MiB)                                           |
| `WHISPER_MODEL`    | `tiny`                               | ASR only. The image preloads `tiny`; another size would download at start-up   |
| `CLICKHOUSE_HOST`  | unset                                | **Unset disables metrics.** Set to `clickhouse` in the Kubernetes manifests    |
| `CLICKHOUSE_PORT`  | `8123`                               |                                                                                |
| `HOSTNAME`         | `1`                                  | Part of the consumer name alongside process ID and a random suffix             |

Admission/deadline configuration belongs to the gateway. Obsolete worker payload-TTL and live-stream trimming settings have been removed; reclaim configuration is unchanged.

### Canary guard (CLI)

`GATEWAY_URL` (default `http://localhost:8000`), `ADMIN_KEY` (required with `--apply`), `CLICKHOUSE_HOST` (default `clickhouse`), `CLICKHOUSE_PORT` (default 8123). See [Registry and canary](registry-and-canary.md#the-rollback-guard).

### Tests

`TEST_DATABASE_URL` and `TEST_REDIS_URL`; see [Testing](testing.md).

### Fixed in code (not configurable)

| Value                                   | Setting                                       |
| --------------------------------------- | --------------------------------------------- |
| Active / terminal metadata | Active until resolved; terminal owner/state retained together for 7,200 s from publication |
| Expiry sweep | At most 100 due jobs per pass, with a one-second interval and bounded calls |
| Retries and backoff                     | 3 Redis-scheduled retries due after 2, 4, 8 s; at most 4 reserved model starts |
| Dead-letter stream cap                  | about 1,000 entries                           |
| Consumer read                           | 1 entry, block at most 50 ms                  |
| Maintenance interval                    | 30 s                                          |
| Rate-limit window                       | 60 s                                          |
| JWT lifetime                            | 24 hours                                      |
| Gateway to worker HTTP timeout          | 30 s                                          |
| gRPC timeouts                           | 30 s (unary), 60 s (stream)                   |
| ClickHouse timeouts / back-off          | 2 s connect, 5 s send and receive / 60 s skip |
| Canary guard starvation threshold       | 20% of expected                               |

## Resource sizing

### Historical reported memory (pre-plan archive)

Measured by the project author with `docker stats` after smoke runs. Small synthetic inputs only; **not** a large-document or load result.

| Container      |    Memory |
| -------------- | --------: |
| gateway        |  66.5 MiB |
| doc-ocr worker | 1.185 GiB |
| asr worker     | 1.084 GiB |
| Redis          |  20.0 MiB |
| Postgres       |  31.8 MiB |

Each worker loads its model in three processes ([Architecture](architecture.md#worker-container-process-model)), which is why these are large.

### Kubernetes requests and limits (from the manifests)

| Workload       | CPU request / limit | Memory request / limit            |
| -------------- | ------------------- | --------------------------------- |
| gateway        | 250m / 500m         | 256Mi / 512Mi                     |
| postgres       | 250m / 500m         | 256Mi / 512Mi                     |
| redis          | 100m / 250m         | 128Mi / 256Mi (`maxmemory 200mb`) |
| clickhouse     | 250m / 500m         | 400Mi / 700Mi                     |
| asr-worker     | 500m / 1 CPU        | 1200Mi / 1800Mi                   |
| doc-ocr-worker | 500m / 1 CPU        | 1Gi / 3Gi                         |

Recorded on minikube: the OCR container's cgroup peak was **2,503 MiB**; limits of 1.5 GiB and 2 GiB each caused out-of-memory kills at start-up, so the limit is 3 GiB. Probes: gateway liveness `/health` (5 s initial, 10 s period) and readiness `/ready` (3 s, 5 s); workers readiness `/health` (30 s, 10 s) and liveness `/health` (60 s, 20 s, three failures).

Redis at 200 MB with no eviction is easy to fill with large uploads (see [Data stores](data-stores.md#memory-and-durability-boundaries)). Account for payloads, metadata, retained results, client buffers, AOF rewrite/COW and disk headroom; the nominal limit is not usable payload capacity.

## Monitoring

### Queue

```bash
docker compose exec redis redis-cli ZCARD inference:deadlines
docker compose exec redis redis-cli GET inference:payload_bytes
docker compose exec redis redis-cli XLEN inference_jobs:doc-ocr-worker
docker compose exec redis redis-cli XPENDING inference_jobs:doc-ocr-worker doc-ocr-worker_group
docker compose exec redis redis-cli XPENDING inference_jobs:asr-worker asr-worker_group
docker compose exec redis redis-cli ZCARD inference:retry:doc-ocr-worker
docker compose exec redis redis-cli ZCARD inference:retry:asr-worker
docker compose exec redis redis-cli ZRANGE inference:retry:doc-ocr-worker 0 9 WITHSCORES
docker compose exec redis redis-cli XREAD COUNT 10 STREAMS inference_jobs_dlq 0
docker compose exec redis redis-cli INFO memory
```

ZCARD is the cross-worker active/resolving count. The byte counter is reserved raw
payload size, not allocator or result memory. New live entries are deleted only
through conditional terminal cleanup; retries stay pending on one entry. The DLQ
is approximately 1,000 recent diagnostics with safe reason codes, not a complete
failure ledger. Do not delete live entries or manually decrement counters.

### Logs

Workers log periodic active/pending counts. Unexpected model
errors use fixed public messages and safe diagnostic categories. Optional metrics
remain best effort after a winning terminal transition. Do not log payload bytes,
credentials or raw service exceptions.

### Metrics (Kubernetes with ClickHouse only)

Use the queries in [Data stores](data-stores.md#useful-queries). There is no Prometheus, no Grafana and no `/metrics` endpoint, and the health endpoints do not report queue depth or memory.

### Health

- `/ready` checks Postgres, Redis connectivity and measured write headroom with bounded timeouts. Count saturation alone stays ready for polling; memory pressure or an unavailable expiry task returns 503. A missing worker is not a readiness failure and is handled by deadlines.
- `/health` on the gateway and workers always reports ok.
- `kubectl top pods -n modelmesh` needs `minikube addons enable metrics-server`.

## Routine tasks

| Task                   | How                                                                                                                                                                                                 |
| ---------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Add capacity           | Kubernetes: `kubectl scale deployment <worker> -n modelmesh --replicas=N`. Compose publishes fixed host ports for each worker, so `--scale` would collide; run extra replicas on Kubernetes instead |
| Disable a model        | `DELETE /v1/models/{id}` or `PATCH` `status: disabled` (already-queued jobs still run)                                                                                                              |
| Add a model or version | [Registry and canary](registry-and-canary.md#adding-a-model-or-a-version)                                                                                                                           |
| Run a canary           | [Registry and canary](registry-and-canary.md#running-a-canary)                                                                                                                                      |
| Change the schema      | Edit `db/init.sql`, add an **idempotent** file in `migrations/`, apply it by hand to existing databases, and copy the SQL into `k8s/postgres/init-configmap.yaml`                                   |
| Rotate `JWT_SECRET`    | Restart the gateway with the new value. Existing JWTs stop working; API keys are unaffected                                                                                                         |
| Revoke an API key      | `UPDATE api_keys SET revoked = TRUE WHERE …` in SQL (no API)                                                                                                                                        |
| Grant admin            | SQL, see [Getting started](getting-started.md#becoming-an-admin)                                                                                                                                    |
| Back up                | Postgres (users, keys, registry); also back up Redis consistently and test a separate restore; see the safe upgrade procedure below                                                                                                   |

Deployment and rollback require a quiesced drain and exact accepted-ID/pending
reconciliation, not a rolling mix of queue versions. Follow
[the queue cutover procedure](queue-and-workers.md#cutover-and-rollback). Preserve
legacy streams/results and stop on unresolved work. A full rollback must also
preserve new-format result polling until its retention expires.

### Isolated backlog verification

Run ordinary pytest through the reusable test helper. The 12,000-job experiment
is an explicit separate command, never a per-test workload. Use a dedicated Redis
7 container with only tmpfs data and loopback publication, reusing its downloaded
image. The script requires matching ownership labels, endpoint/container run IDs,
an empty DB numbered 3–15 and an evidence directory outside the checkout. It never
flushes data. Do not use the test or smoke Redis services.

```bash
# Create only if an appropriate owned target does not already exist. Use another
# free loopback port rather than stopping an unrelated service.
docker run -d --pull never --name modelmesh-queue-check \
  --label modelmesh.phase=P04 --label modelmesh.purpose=queue-verification \
  --mount type=tmpfs,destination=/data -p 127.0.0.1:16380:6379 \
  redis:7-alpine redis-server --save "" --appendonly no
python scripts/verify_backlog.py --jobs 12000 \
  --redis-url redis://127.0.0.1:16380/4 --redis-container modelmesh-queue-check \
  --output "$HOME/modelmesh-evidence/queue-run-1"
```

The command labels inference as a deterministic stub and starts real consumers
only after admission completes. Under its default controlled conditions the
acceptance criteria are 10,000 accepted/2,000 explicit count refusals, exact retained
and terminal ID-set equality, all accepted jobs successful, no unknown/unresolved
outcomes, zero pending/live entries/payload leftovers and restored count/byte
capacity. These are expectations, not measured performance claims. The output
records observed values, Redis/source identity, fixture digest, elapsed clock,
memory snapshots/key estimates and exact manifests. INFO memory is server-wide;
key estimates do not equal allocator memory. Keep failed trials and their reasons.

The suite's memory-pressure cases use a separately ownership-verified low-memory
Redis container. Never change maxmemory/policy on shared test, smoke or user Redis.
The provisional 4 KiB/job allowance and 20% reserve do not guarantee arbitrary
result sizes; lower the admission budget if measured reserve is insufficient.

### Recovery checks

Use `python -m pytest -q tests/test_consumer_reliability.py
tests/test_crash_recovery.py tests/test_queue_lifecycle.py` with the isolated
test helper. The crash suite starts disposable Python children against an
owned Redis 7 service and exits them at six points: before begin, after begin,
after scheduling, after due transfer, after terminal publication and while a
prior owner is still finishing. It records public state, pending count,
reserved starts, delayed membership, DLQ, capacity and recovery duration.
The after-begin case ended after four reserved starts with one failed result
and one diagnostic; no fifth model call occurred. An ambiguous terminal reply
did not produce a second result or release. A slow old owner could still
finish its native model call, but its stale result did not replace the new
owner's terminal result. A duplicate model execution remains possible after
a crash; terminal publication and capacity release remained singular in
these checks.

For an incident, inspect `starts` and `attempt` in `job:<id>`, its original
stream entry's pending consumer/idle time, the per-worker retry score and
`inference:deadlines`. A future score means the job is deliberately delayed;
leave its PEL entry and capacity reservation intact. After a worker restart,
the same group reclaims stale pending entries. If the group was lost, it is
recreated from the live stream's beginning. Missing entries must be resolved
by the deadline path; neither XLEN nor a missing PEL row proves success.
Do not manually remove an active ID or decrement the byte counter.

## Troubleshooting

```mermaid
flowchart TD
    A["Job stays queued"] --> B{"Is a worker running whose WORKER_NAME<br/>equals the model's worker_name?"}
    B -->|"no"| C["Start it, or correct worker_name in the registry.<br/>It owns a separate stream; overdue work becomes failed"]
    B -->|"yes"| D{"Do worker logs show the maintenance line<br/>about every 30 s?"}
    D -->|"no"| E["Consumer process is down. The container should restart<br/>if any process exits; check logs and memory limits"]
    D -->|"yes"| F{"XPENDING idle for minutes?"}
    F -->|"yes"| G["A consumer is stuck or died. Entries are reclaimed<br/>after RECLAIM_IDLE_MS"]
    F -->|"no"| H["Backlog, or the job already expired.<br/>Inspect the active deadline and terminal state; only retained-result expiry becomes 404"]
```

| Symptom                                                              | Likely cause and action                                                                                                                                                                        |
| -------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `GET /v1/models` returns 500, log shows `KeyError: 'canary_percent'` | The database predates migration 004. Apply `migrations/004_canary_percent_and_constraints.sql`                                                                                                 |
| Model list is missing the seeded models                              | `init.sql` did not run: it only runs on an empty Postgres volume                                                                                                                               |
| Upload returns **503** | Count/byte capacity, memory risk or Redis availability. Definite refusals include Retry-After; an unknown acceptance reply must not be treated as definite rejection. Check INFO memory and the active set. |
| Upload returns 413                                                   | Larger than `MAX_UPLOAD_BYTES`                                                                                                                                                                 |
| Upload returns 429                                                   | The key's `rate_limit_per_min` for the current 60 s window. There is no `Retry-After`; wait up to a minute                                                                                     |
| `503 Model is currently disabled`                                    | `status` is `disabled`, or you pinned a disabled version                                                                                                                                       |
| `404 Unknown model` for an existing model                            | Its only active version is not `v1` and you did not pin it, or the only version is disabled and not `v1`; see [Registry and canary](registry-and-canary.md#how-a-model-version-is-chosen-rest) |
| `404 Job not found or expired`                                       | Retained terminal result expired, unknown ID, or foreign owner; overdue active work becomes failed                                                                                                                     |
| Job `failed` with `Invalid image data` or `Invalid audio data`       | Permanent input error; no retries were attempted                                                                                                                                               |
| Job `processing` while its entry is pending | Check its stream ID in `inference:retry:<worker>`. A due score is Redis milliseconds; a scheduled entry retains its original pending ID and capacity. Do not ACK or delete it manually. |
| Job `failed` after three delayed retries | Check persisted `starts` (maximum 4), DLQ safe reason and deadline. A fresh worker can reclaim after `RECLAIM_IDLE_MS`; a dead worker can consume its start budget. |
| Jobs complete but ClickHouse has no rows                             | `CLICKHOUSE_HOST` unset, DDL not applied, or the back-off window; look for `metric insert failed`                                                                                              |
| Canary receives no traffic                                           | `canary_percent` is set on the wrong row (it is read from the highest version), the model has fewer than two active versions, or you are using the WebSocket path or `?version=`               |
| WebSocket closes 4401 / 4404 / 4503 / 1009                           | Bad or missing key / unknown model or version / disabled model / message above `MAX_UPLOAD_BYTES`                                                                                              |
| WebSocket reports `Inference service unavailable` | Unexpected transport errors are sanitized. Inspect safe local diagnostics without disclosing endpoints or credentials. |
| Worker container restarts repeatedly                                 | One of its three processes exited; check logs. On Kubernetes an out-of-memory kill is likely if the limit is below about 2.5 GiB for OCR                                                       |
| Gateway cannot import `inference_pb2`                                | The protobuf stubs were not generated. All three images build bindings from `inference.proto`; startup does not compile them                                                       |
| Tests leave rows behind                                              | Expected; use a scratch database ([Testing](testing.md#test-hygiene))                                                                                                                          |
| Data disappeared after `docker compose down -v`                      | `-v` deletes the Postgres and Redis volumes. Recreate users, keys and models                                                                                                                   |
| Redis restart lost jobs on Kubernetes                                | Check the PVC identity, effective AOF policy, write/rewrite status and recovery evidence; recent acknowledged writes can still be lost                                                                                                                                                    |


## Redis persistence and safe upgrades

Compose uses Redis 7, AOF, `appendfsync everysec`, `noeviction`, the existing named `/data` volume, and `REDIS_MAXMEMORY=512mb` as a configurable development default. A private environment override changes the Compose limit; it does not resize Kubernetes. Keep gateway admission beneath the actual limit. Its 80% ceiling and provisional metadata allowance are safeguards, not exact allocator accounting. Redis healthchecks and Kubernetes readiness use bounded PING checks; they do not prove durable storage or write headroom.

Kubernetes keeps the existing Redis 200mb maximum and 256Mi container limit. The single replica uses Recreate and one RWO `redisdata` claim. A 1Gi local claim was chosen for this bounded development workload: three 200MiB generation/snapshot allowances consume 600MiB, leaving 424MiB for metadata and additional headroom. This is a conservative planning calculation, not a bound on AOF growth. The measured 200mb pressure fixture used 507 acknowledged 256KiB filler SETs; its sampled AOF size before the explicit rewrite was 65,030,587 bytes and 1,526,144 bytes afterward. Automatic rewrites also occurred. Repeated writes, incompressible data, rewrite overlap and a full disk can require a larger claim; monitor actual disk use and retain backups elsewhere.

Separate bounded pressure fixtures tested Compose 512mb with a 768Mi test-container cap and Kubernetes 200mb with its actual 256Mi cap. At observed `used_memory` 429,569,992 and 168,021,904 bytes respectively, new admission was refused without a leaked job. A previously accepted job published a 4KiB result and released capacity, and AOF rewrite succeeded. Neither fixture recorded an OOM kill. These synthetic cases do not establish universal memory capacity or persistence overhead.

Worker startup probes use the existing HTTP health endpoints, every five seconds with a 300-second startup window; readiness and liveness begin only after startup succeeds. Requests and limits are unchanged. In the isolated test, a 4GiB node hit its memory limit and stalled API watches without a recorded OOM kill. Raising only that node to 5GiB allowed the real worker rollouts. This is a local sizing observation, not a minimum-memory guarantee; account separately for control-plane, ClickHouse and other retained stacks. Health of the HTTP process alone does not prove consumer or gRPC health; the verification also inspected all three process roles and ran real jobs.

### Existing RDB-only installations

Never activate the new startup flags by simply recreating a populated RDB-only container. Do not delete its volume to make startup work.

1. Stop admissions and quiesce/drain or reconcile queued, delayed and pending work. Record exact IDs, ownership, reservations and retention. Preserve all Redis databases and existing credentials.
2. Verify the exact instance, volume and `/data` directory. Create a completed RDB snapshot with `SAVE` during an approved maintenance pause, or a completed `BGSAVE`; verify persistence status. Copy the completed snapshot to a protected backup location and record its checksum.
3. Restore that backup to a new, separate volume on an isolated Redis 7 instance. Verify logical types/values, stream entries/groups/pending work, owner/state, bindings, byte accounting and absolute expirations. Hash-table serialization order can change, so a DUMP checksum alone is not a logical-state comparison. Never attach two servers to the original directory.
4. While the original Redis is still running with its original data, issue `CONFIG SET appendfsync everysec`, then `CONFIG SET appendonly yes`. Wait for the initial AOF rewrite to complete; require AOF enabled, successful write/rewrite status and data equality. Investigate any failure before proceeding.
5. Only after those checks, persist the AOF startup policy in the deployment configuration. Recreate the intended isolated service on the same original volume and verify effective configuration, exact recovered state and application readiness. `CONFIG REWRITE` is appropriate only when Redis actually started with a writable configuration file; it cannot persist a Docker command line.

This sequence was verified on disposable data, including restore to another volume before live conversion and 25 logical keys preserved after loading the persisted policy. The retained isolated test/smoke fixtures were separately backed up, restored elsewhere and compared before their live conversion. No migration was run against normal owner application data. Existing ephemeral Kubernetes Redis requires a quiesced export/restore or drained migration before replacement; merely adding a PVC cannot recover old ephemeral contents.

### Verification and recovery

Use `CONFIG GET` and `INFO` on the intended instance:

```bash
docker compose exec -T redis redis-cli CONFIG GET appendonly appendfsync save maxmemory maxmemory-policy dir
docker compose exec -T redis redis-cli INFO persistence
docker compose exec -T redis redis-cli INFO memory
kubectl --context=modelmesh-p10 -n modelmesh get pvc redisdata
kubectl --context=modelmesh-p10 -n modelmesh exec deployment/redis -- redis-cli INFO persistence
```

Check `aof_last_write_status`, `aof_last_bgrewrite_status`, rewrite progress, `aof_pending_bio_fsync`, `aof_delayed_fsync`, free space and memory. Preserve Redis 7's whole multipart AOF directory and manifest for an AOF backup, coordinated with rewrite; copying a random active incremental file is not a consistent backup. Retain versioned backups on separate storage and test restores. Never repair corruption or delete a volume without an operator-approved recovery plan.

The guarded helper requires an empty experiment DB numbered 3-15, an output directory outside the checkout, and ownership-verified P10 resources. Docker mode additionally requires exact project/volume/network/loopback/run-ID agreement; Kubernetes mode accepts only the isolated `modelmesh-p10` context and P10-labelled `modelmesh` namespace. It refuses unrelated contexts and retained test/smoke projects before operations. It never flushes data. Use the existing Python test environment (`MODEL_MESH_PYTHON` can select its interpreter):

```bash
bash scripts/verify_persistence.sh --project modelmesh-p10-demo   --container modelmesh-p10-demo-redis --redis-url redis://127.0.0.1:16410/3   --operation restart --output "$HOME/modelmesh-evidence/persistence-run-1"
```

Create only a new dedicated fixture: label container, volume and network with `modelmesh.phase=P10`, `modelmesh.purpose=persistence-verification` and `com.docker.compose.project=modelmesh-p10-demo`; name its volume `modelmesh-p10-demo_redisdata`, its network `modelmesh-p10-demo_default`, and mount only that volume at `/data`. Use a fixed free loopback port, Redis 7 AOF/everysec/noeviction and a bounded memory limit. Never relabel an existing instance to bypass the guard. `--operation recreate` retains this fixture's volume; `abrupt` deliberately omits the sync-interval wait and is a process-failure observation, not a power-loss test. Kubernetes `pod-replace` retains and verifies the PVC UID, stops/resumes its workers, and manages its own loopback port-forward.

The fixture saves success/failure results, pending and delayed work, start counters, ownership, idempotency bindings and TTLs. It compares exact acknowledged/recovered job ID sets and stream/group state, then resumes real Consumer logic with explicitly deterministic inference and verifies terminal outcomes and released reservations. Real OCR/ASR inference is tested separately. Everysec may still lose recent acknowledged writes; the nominal interval is not a universal strict upper bound. AOF is not a backup, and a single Redis/PVC provides no high availability or guaranteed RPO/RTO.

### Observed isolated verification

The final helper cases each admitted seven known jobs (two saved terminal outcomes and five active jobs). Exact recovered IDs, payload hashes, group/pending state, retry scores, bindings and reservations matched before and after. Each case then resolved to six successes and the one saved failure, with zero active/pending/delayed work and zero reserved payload bytes. Inference in this helper is explicitly a deterministic stub.

| Operation | Recovered / acknowledged jobs | Missing / unexpected | Observed restart-to-readable time |
|---|---:|---:|---:|
| Graceful Docker restart | 7 / 7 | 0 / 0 | 1.444 seconds |
| Container recreation, same volume | 7 / 7 | 0 / 0 | 2.122 seconds |
| Abrupt process kill, same volume | 7 / 7 | 0 / 0 | 1.370 seconds |
| Kubernetes pod replacement, same PVC UID | 7 / 7 | 0 / 0 | 3.289 seconds |

These are single correctness observations, not latency benchmarks or durability guarantees. The abrupt case omitted the sync wait; the last write acknowledgement preceded the stop command by 0.796 seconds, including inspection overhead. It did not simulate host, power or disk failure. The original disposable RDB-only abrupt case recovered zero of ten recently acknowledged jobs; its separate graceful case recovered ten of ten. Final samples and disclosures of failed harness trials were retained in private verification evidence. The first preliminary RDB harness did not save its acknowledged-ID manifest and is excluded from exact reconciliation.

Separate real cluster jobs completed OCR and ASR successfully, and their results and owners remained intact after the Redis pod replacement. ClickHouse SHOW CREATE, a dummy insert/query and actual metric rows from both workers were verified. An OCR job also succeeded while ClickHouse was scaled to zero. After its ephemeral replacement the outage job had no metric row and earlier metric rows were gone; this demonstrates the example's optional metrics and lack of durable ClickHouse storage, not a reliable metric-delivery guarantee.

For software rollback, quiesce admissions and reconcile work before changing applications. Prefer retaining compatible AOF/noeviction/storage protection while rolling back app code. To return deliberately to RDB-only operation, first take and test a current snapshot/export on separate storage and coordinate the configuration transition; never point old flags at an unverified stale snapshot. Keep the claim and all result/replay data. Do not use `down -v`, prune volumes, manually ACK pending entries or decrement counters as recovery steps.
