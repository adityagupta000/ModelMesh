# Operations

Configuration reference, sizing, monitoring, routine tasks and troubleshooting. For first-time setup see [Getting started](getting-started.md).

## Configuration reference

Source settings below are defaults/policies, not measured results. All application environment settings require a process restart; container environment changes require a reviewed service update, while image rebuild is needed only for source/build inputs. Redis dynamic CONFIG transitions require the persistence procedure, not a blind restart. Cluster resource/image/probe differences are in the manifests. Validate syntactic Compose configuration with `docker compose config --quiet`, then verify only sanitized settings on the intended instance. Never publish rendered secret-bearing config. Runtime readers parse some input-policy values directly rather than validating positive/finiteness at startup; do not claim they have QueueConfig validation.

| Name                                                                                   | Source default                                              | Unit                            | Reader / symbol                                      | Validity                                                             | Service           | Compose                               | Kubernetes difference                | Security/performance/failure effect                                       |
| -------------------------------------------------------------------------------------- | ----------------------------------------------------------- | ------------------------------- | ---------------------------------------------------- | -------------------------------------------------------------------- | ----------------- | ------------------------------------- | ------------------------------------ | ------------------------------------------------------------------------- |
| `DATABASE_URL`                                                                         | required                                                    | private URL                     | `gateway/db.py: DATABASE_URL`                        | nonblank; Database parses URL                                        | gateway           | constructed from private password     | db-secret.url                        | SQL connection/auth startup failure                                       |
| `REDIS_URL`                                                                            | redis://localhost:6379 gateway; redis://redis:6379 consumer | URL                             | `gateway/db.py; shared/consumer.py`                  | Redis client URL parser                                              | gateway/consumer  | redis://redis:6379                    | same                                 | wrong target risks data isolation; unavailable fails quota/admission      |
| `JWT_SECRET`                                                                           | required                                                    | UTF-8 bytes                     | `gateway/auth.py: load_signing_secret`               | ≥32 bytes and nonplaceholder                                         | gateway           | required private env                  | jwt-secret.secret                    | startup refusal; rotation invalidates JWT                                 |
| `MAX_UPLOAD_BYTES`                                                                     | 10485760                                                    | bytes                           | `gateway/main.py; upload_limits.py; worker servers`  | int parse; keep positive deployment policy                           | gateway/workers   | env default                           | same                                 | limits file/frame; HTTP envelope adds 65536; gRPC envelope adds 1048576   |
| `MAX_ACTIVE_JOBS`                                                                      | 10000                                                       | jobs                            | `queue_store.QueueConfig`                            | ASCII integer 1..2147483647                                          | gateway admission | env; legacy STREAM_MAXLEN fallback    | 10000 explicit                       | 503 on capacity; does not evict accepted jobs                             |
| `STREAM_MAXLEN`                                                                        | fallback only                                               | jobs                            | `queue_store.QueueConfig.from_env`                   | same as active cap                                                   | gateway           | fallback for MAX_ACTIVE_JOBS          | not set                              | compatibility name, never live-stream trimming                            |
| `PAYLOAD_TTL_SECONDS`                                                                  | 3600                                                        | seconds                         | `queue_store.QueueConfig`                            | ASCII integer 1..2147483647                                          | gateway admission | env default                           | 3600 explicit                        | absolute job deadline/payload expiry; terminal failure then retention     |
| `QUEUE_MEMORY_BUDGET_BYTES`                                                            | unset                                                       | bytes                           | `queue_store.memory_headroom/QueueConfig`            | positive integer when set; can only lower calculated budget          | gateway           | empty default                         | empty                                | safe-admission reserve, not total Redis capacity                          |
| `REDIS_MAXMEMORY`                                                                      | 512mb Compose                                               | Redis size                      | `docker-compose.yml: redis command`                  | Redis CONFIG validation                                              | Redis             | env substitution                      | 200mb; container 256Mi               | noeviction, finite writes; preserve terminal/AOF reserve                  |
| `MAX_ACTIVE_KEYS_PER_USER`                                                             | 5                                                           | active keys                     | `gateway/main.py; auth.create_api_key`               | positive ASCII integer                                               | gateway           | env default                           | 5                                    | 409 at cap; existing keys retained                                        |
| `USER_INFER_RPM`                                                                       | 1000                                                        | attempts/window                 | `gateway/rate_limit.py: positive_policy`             | positive ASCII integer                                               | gateway           | env default                           | 1000                                 | shared by REST/socket across keys; rejected attempts count after limiter  |
| `REGISTER_RPM`                                                                         | 10                                                          | attempts/window                 | `gateway/rate_limit.py`                              | positive ASCII integer                                               | gateway           | env default                           | 10                                   | immediate peer scope; proxy clients can share scope                       |
| `LOGIN_RPM`                                                                            | 30                                                          | attempts/window                 | `gateway/rate_limit.py`                              | positive ASCII integer                                               | gateway           | env default                           | 30                                   | independent login scope; 429 with Retry-After                             |
| `ALLOW_WS_QUERY_KEY`                                                                   | true                                                        | boolean-like string             | `gateway/main.py: ws_infer`                          | 1/true/yes enable case-insensitively; others disable                 | gateway           | env default                           | true                                 | legacy URL credential exposure; prefer first-frame                        |
| `MODEL_MESH_WORKER_ENDPOINTS`                                                          | two worker HTTP URLs and two gRPC destinations              | comma-separated exact allowlist | `gateway/schemas.py: DEFAULT_WORKER_ENDPOINTS`       | exact membership, URL/protocol/port and capability validation        | gateway           | default internal service destinations | same                                 | privileged routing policy; does not deploy workers or weights             |
| `WORKER_NAME`                                                                          | doc-ocr-worker / asr-worker adapter                         | identifier                      | `worker consumer adapters; shared.Consumer`          | must match registry stream identity; schema forbids empty/whitespace | consumer          | explicit per service                  | same                                 | unknown name may queue until deadline                                     |
| `RECLAIM_IDLE_MS`                                                                      | 300000                                                      | milliseconds                    | `workers/shared/consumer.py: Consumer`               | int parse; choose positive valid interval                            | consumer          | env default                           | 300000                               | heartbeat/reclaim policy; not exact recovery-time guarantee               |
| `MAX_IMAGE_PIXELS`                                                                     | 16000000                                                    | pixels                          | `workers/doc_ocr/inference.py`                       | int parse; deployment policy must be meaningful/positive             | OCR               | env default                           | 16000000                             | header and decoded-shape check; encoded bytes not peak-memory proxy       |
| `MAX_AUDIO_SECONDS`                                                                    | 300                                                         | seconds                         | `workers/asr/inference.py`                           | float parse; use finite positive policy                              | ASR               | env default                           | 300                                  | ffprobe/unknown-duration decode bound; temporary file cleanup             |
| `MAX_STREAM_CHUNKS`                                                                    | 64                                                          | messages                        | `gateway/grpc_client.py; worker grpc_server.py`      | int parse; positive deployment policy                                | gRPC              | env default                           | 64                                   | aggregate byte cap also applies; ASR chunks are complete audio            |
| `GRPC_MAX_WORKERS`                                                                     | 10                                                          | threads                         | `worker grpc_server.py: serve`                       | int parse; ThreadPoolExecutor requires >0                            | gRPC server       | env default                           | 3                                    | serialized model slot per process; threads do not imply model parallelism |
| `WHISPER_MODEL`                                                                        | tiny                                                        | model name                      | `workers/asr/inference.py: _load_model`              | Whisper model loader                                                 | ASR               | tiny                                  | tiny                                 | nondefault model needs explicit weights/provisioning and new sizing       |
| `CLICKHOUSE_HOST`                                                                      | unset worker; clickhouse guard                              | hostname                        | `workers/shared/metrics.py; gateway/canary_guard.py` | client resolution; unset disables worker metrics                     | consumer/guard    | unset by default                      | clickhouse                           | best effort cooldown drops rows; not queued completion dependency         |
| `CLICKHOUSE_PORT`                                                                      | 8123                                                        | port                            | `shared/metrics.py; canary_guard.py`                 | int parser; guard positive                                           | consumer/guard    | env default                           | 8123                                 | wrong endpoint loses telemetry/holds guard                                |
| `POSTGRES_PASSWORD`                                                                    | required private                                            | credential                      | `docker-compose.yml`                                 | URL-safe value for constructed gateway URL                           | PostgreSQL        | required                              | db-secret.postgres-password          | env change does not rotate initialized role                               |
| `GATEWAY_PORT / DOC_OCR_HTTP_PORT / ASR_HTTP_PORT / DOC_OCR_GRPC_PORT / ASR_GRPC_PORT` | 8000 / 8001 / 8002 / 50051 / 50052                          | host ports                      | `docker-compose.yml`                                 | Compose port parser; free loopback port                              | host mapping      | 127.0.0.1 bindings                    | ClusterIP internal; gateway NodePort | port collisions; direct workers unauthenticated                           |
| `GATEWAY_URL / ADMIN_KEY`                                                              | http://localhost:8000 / unset                               | URL / credential                | `gateway/canary_guard.py: main`                      | ADMIN_KEY required for --apply                                       | guard process     | not service env                       | operator supplied                    | manual apply only; protect credential                                     |
| `HOSTNAME`                                                                             | 1 fallback                                                  | consumer identity               | `workers/shared/consumer.py: Consumer`               | runtime string                                                       | consumer          | container hostname                    | pod hostname                         | combined with PID/random suffix; not a stable workload label              |

Exact approved default endpoints: `http://doc-ocr-worker:8001/infer`, `http://asr-worker:8002/infer`, `doc-ocr-worker:50051`, `asr-worker:50051`. SQL/Redis connection values are private; validate connectivity through `/ready` and isolated helper status rather than echoing them. Query effective Redis policy with `CONFIG GET`/`INFO` as below. Inspect nonsecret worker/gateway settings against the matrix after deployment. See [Testing](testing.md) for test-target, smoke and benchmark-only variables.

| Fixed policy              | Source / value                                                                                                          | Validation                                      |
| ------------------------- | ----------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------- |
| Terminal/replay retention | queue_store `_FINISH`: 7,200,000 ms from publication                                                                    | retention/expiry and interrupted-cleanup tests  |
| Retry / poison            | `_BEGIN` maximum 4 starts; `_SCHEDULE` 2/4/8 seconds                                                                    | real Redis crash/retry tests                    |
| DLQ history               | `_FINISH` MAXLEN ~1000, no time TTL                                                                                     | lifecycle/DLQ tests                             |
| Count/metadata budget     | METADATA_ALLOWANCE=4096 bytes/job; unlimited Redis budget 128 MiB; configured maxmemory ceiling 80%                     | admission/pressure tests; provisional reserve   |
| Quota                     | `_WINDOWS` 60000 ms from first use; repair missing TTL                                                                  | account TTL/race tests                          |
| JWT                       | auth HS256, 1440 minutes                                                                                                | auth signing/expiration tests                   |
| Gateway direct timeouts   | HTTPX per-operation timeout/unary RPC deadline 30 s, gRPC stream deadline 60 s; socket auth 5 s/upload 30 s/result 65 s | direct tests; client ready/final 10/70 s        |
| Expiry loop               | main bounded call 5 s then sleep 1 s, bounded sweep selection                                                           | lifecycle/deadline tests                        |
| Metrics                   | shared.metrics connect 2 s/send+receive 5 s, cooldown 60 s                                                              | mocked failure/cooldown tests; rows can be lost |
| Guard defaults            | window 10 min; minimum 30/cohort; error delta 0.10; starvation fraction 0.2                                             | canary guard pure/HTTP tests                    |

## Image layers, caches and retained resources

Read the actual [gateway](../gateway/Dockerfile), [OCR](../workers/doc_ocr/Dockerfile)
and [ASR](../workers/asr/Dockerfile) build definitions in order. They begin with
Python 3.11 slim, install OS/runtime dependencies, install pinned service
requirements, provision default worker weights, generate protobuf bindings, and
finally copy application code/shared helpers. Gateway has no model layer. ASR
needs FFmpeg; OCR needs its image libraries. CPU PyTorch dependencies precede the
weight download, and weights precede proto/source copies. A source-only change
therefore need not invalidate dependency or model layers.

A BuildKit cache mount is builder storage, not automatically part of the final
image. The worker build explicitly copies downloaded weights from that mount into
the non-root runtime home. Pip caches keep package downloads; apt caches keep
package indexes/archives with locked sharing; architecture-specific cache IDs
avoid mixing those caches. Layer reuse can skip a complete instruction; if an
instruction reruns, its download cache can still save network work. Neither
proves a fully cold build or a causal speedup percentage. ASR's setuptools
constraint and no-build-isolation installation are build compatibility choices,
not a reason to update dependencies during routine startup.

| Resource           | What persists / depends on it                                                         | Routine policy                                                                                                                                               |
| ------------------ | ------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| Image              | Read-only application/dependency/weight layers; multiple tags can name one image ID.  | Reuse matching images; rebuild affected inputs normally. Adding tag sizes double-counts shared content.                                                      |
| Container          | A process configuration plus writable layer; depends on an image, network and mounts. | Start compatible stopped containers; investigate changed configuration before recreation. Container replacement does not rotate stored database credentials. |
| Named volume / PVC | PostgreSQL data or Redis persistence independently of an individual container/pod.    | Preserve across shutdown/replacement. Deleting it is a data operation; keep tested backups elsewhere.                                                        |
| Network / Service  | Compose connectivity or Kubernetes discovery; does not store model weights/jobs.      | Keep project isolation and avoid publishing data services. A network's name alone is not an ownership check.                                                 |
| Build cache        | Reusable intermediate layers/downloads, sometimes shared across builds.               | Retain compatible caches. Cache reclaimability is not additive to image sizes and is not authorization to prune.                                             |

`docker system df -v`, sanitized `docker ps -a`, image IDs, volume references and
project labels distinguish logical size from shared/reclaimable storage. Inspect
dependencies before proposing removal; a stopped container can still reference
an image or volume. Model files in an image are not necessarily a separate Docker
volume. Avoid deleting caches to manufacture a cold-build result. For repeated
startup compare actual container/image IDs and retained data, not just service
names. Use [Getting started](getting-started.md) for stop/start commands and
[Testing](testing.md) for the dependency-only project.

For a source change confined to one worker, a scoped rebuild/start is
`docker compose build doc-ocr-worker` followed by
`docker compose up -d --no-build doc-ocr-worker`; replace the service for ASR or
gateway changes. Shared worker code affects both workers; root lifecycle/upload
helpers and the proto can affect all three images, according to their COPY lines.
An environment-only change needs the affected container configuration updated,
not a dependency build. After a machine reboot, start Docker, select the existing
project and private configuration, run `docker compose up -d --no-build --wait`,
then verify `/ready` and a real request. Do not regenerate existing database
credentials or delete volumes. An already-configured stopped container can be
started with `docker compose start <service>`; it keeps its prior configuration.

### Kubernetes manifest map

| Tracked path                                                                                                                                               | Resource role                                                                                                                                                            |
| ---------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| [namespace.yaml](../k8s/namespace.yaml)                                                                                                                    | Namespace boundary; does not itself enforce network security.                                                                                                            |
| [gateway deployment](../k8s/gateway/deployment.yaml), [service](../k8s/gateway/service.yaml)                                                               | One gateway replica, configuration/Secret references and probes; Service exposes its HTTP port through the supplied NodePort configuration.                              |
| [OCR deployment](../k8s/workers/doc-ocr-deployment.yaml), [service](../k8s/workers/doc-ocr-service.yaml)                                                   | OCR pod's three supervised roles, resource/probe policy and HTTP/gRPC discovery.                                                                                         |
| [ASR deployment](../k8s/workers/asr-deployment.yaml), [service](../k8s/workers/asr-service.yaml)                                                           | ASR equivalent with tiny-model configuration. Each worker starts at one replica.                                                                                         |
| [Redis deployment](../k8s/redis/deployment.yaml), [service](../k8s/redis/service.yaml), [PVC](../k8s/redis/pvc.yaml)                                       | One Recreate writer, internal discovery and retained redisdata claim; AOF/everysec/noeviction.                                                                           |
| [PostgreSQL StatefulSet](../k8s/postgres/statefulset.yaml), [service](../k8s/postgres/service.yaml), [init ConfigMap](../k8s/postgres/init-configmap.yaml) | One stable database pod with volume claim, private password reference and empty-data-directory initialization. ConfigMap changes do not migrate an initialized database. |
| [ClickHouse deployment](../k8s/clickhouse/deployment.yaml), [service](../k8s/clickhouse/service.yaml), [ConfigMap](../k8s/clickhouse/configmap.yaml)       | Optional single development metrics store and init DDL; no persistent metrics volume or production authentication policy.                                                |

The private `db-secret` and `jwt-secret` inputs are created by the commands in
[Getting started](getting-started.md#run-on-kubernetes-minikube), rather than
committing credentials. The table above is static manifest verification; the
historical local rollout/persistence observations are separately qualified in
the [ledger](local-verification-results.md). This documentation task does not
restart the retained cluster or freshly query ClickHouse.

## Resource sizing

### Sizing method

Measure startup and representative decoded-input peaks, then budget all simultaneous worker processes, gateway, database/Redis, telemetry, runtime overhead and safety headroom. Host memory ≥ sum of simultaneous service working sets plus OS/backend reserve; worker budget must cover HTTP, gRPC and consumer copies. Payload budget ≈ sum of admitted byte sizes plus active metadata, results, buffers and AOF rewrite/COW reserve; job count alone is insufficient. Disk budget includes image layers, build/dependency/model caches, SQL data/WAL, complete Redis AOF/RDB, logs and separately retained backups. Measure on the actual deployment; historical idle values are not limits. See the [ledger](local-verification-results.md) for retained samples and failures.

### Kubernetes requests and limits (from the manifests)

| Workload       | CPU request / limit | Memory request / limit            |
| -------------- | ------------------- | --------------------------------- |
| gateway        | 250m / 500m         | 256Mi / 512Mi                     |
| postgres       | 250m / 500m         | 256Mi / 512Mi                     |
| redis          | 100m / 250m         | 128Mi / 256Mi (`maxmemory 200mb`) |
| clickhouse     | 250m / 500m         | 400Mi / 700Mi                     |
| asr-worker     | 500m / 1 CPU        | 1200Mi / 1800Mi                   |
| doc-ocr-worker | 500m / 1 CPU        | 1Gi / 3Gi                         |

The OCR manifest limit is a deployment setting, not a measured universal bound. Historical startup/pressure observations must not be extrapolated to arbitrary documents. Probes: gateway liveness `/health` (5 s initial, 10 s period) and readiness `/ready` (3 s, 5 s); workers readiness `/health` (30 s, 10 s) and liveness `/health` (60 s, 20 s, three failures).

Redis maxmemory 200mb (200 MiB) with no eviction is easy to fill with large uploads (see [Data stores](data-stores.md#memory-and-durability-boundaries)). Account for payloads, metadata, retained results, client buffers, AOF rewrite/COW and disk headroom; the nominal limit is not usable payload capacity.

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

`request_metrics` is a ClickHouse **event table**, not a registry of exported
counters, gauges or histograms. [log_metric](../workers/shared/metrics.py) inserts
`request_id`, `model_id`, `model_name`, `model_version`, `worker_name`, `status`
and integer `latency_ms`; table `timestamp` defaults to `now()`. The consumer emits
only after winning terminal publication and completing cleanup. The latency is
the final attempt's observed model-call duration in milliseconds, not queue wait,
sum of retries or client-observed end-to-end latency. Direct worker calls and
gateway-driven expiration do not automatically produce these consumer rows.

| Observation / query                              | Kind, dimensions and units                                            | Meaning and limitation                                                                                                                                       |
| ------------------------------------------------ | --------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `count()` over request_metrics                   | Derived event count, grouped by model_name/model_version/status; rows | Counts retained telemetry, not every authoritative completion. A time-window count can decrease as its window moves; it is not a monotonic exported counter. |
| `avg(latency_ms)` / `quantile(0.95)(latency_ms)` | Derived latency statistics per selected cohort; milliseconds          | ClickHouse quantile is not the client's sorted linear percentile calculation. Specify the cohort/status/time window; missing rows can bias it.               |
| `ZCARD inference:deadlines`                      | Current-state gauge-like read; jobs                                   | Active/resolving reservations across workers, including interrupted cleanup. Not all jobs ever accepted.                                                     |
| `GET inference:payload_bytes`                    | Current-state gauge-like read; bytes                                  | Reserved raw payload size. Excludes allocator overhead, results and persistence buffers.                                                                     |
| `XPENDING <stream> <group>`                      | Current-state delivery read per worker/group; entries                 | Pending delivery ownership, not successful-completion count or another payload copy.                                                                         |
| `INFO memory` used_memory                        | Current Redis allocator observation; bytes, server-wide               | Includes other databases and overhead. It is not the payload counter.                                                                                        |

A counter conventionally accumulates events; a gauge reports a value that can
rise or fall; a histogram records a distribution in buckets. ModelMesh supplies
the event rows and current-state reads above, **no application histogram buckets**
or automatic metric scraper. SQL can derive a distribution from retained rows;
the benchmark tooling derives distributions from recorded client observations.
Do not rename either into a nonexistent Prometheus metric.

Unset `CLICKHOUSE_HOST` disables writes. Client creation is lazy, with 2-second
connect and 5-second I/O timeouts; an exception resets the client and suppresses
inserts for 60 seconds without buffering/replaying them. Completion remains
authoritative in Redis even when the row is missing. Use
[metrics tests](../tests/test_metrics.py) for the failure/cooldown contract and
[the guard guide](registry-and-canary.md) before interpreting allocation. Fresh
live `SHOW CREATE TABLE` verification remains unperformed; tracked reconstructed
DDL and static ConfigMap equality do not certify a deployed table.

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
| Revoke an API key      | Owner JWT: `DELETE /v1/auth/api-keys/{key_id}` for non-admin keys; operator SQL for admin keys                                                                                                      |
| Grant admin            | SQL, see [Getting started](getting-started.md#becoming-an-admin)                                                                                                                                    |
| Back up                | Postgres (users, keys, registry); also back up Redis consistently and test a separate restore; see the safe upgrade procedure below                                                                 |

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

| Symptom                                                              | Likely cause and action                                                                                                                                                                                                                             |
| -------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `GET /v1/models` returns 500, log shows `KeyError: 'canary_percent'` | The database predates migration 004. Apply `migrations/004_canary_percent_and_constraints.sql`                                                                                                                                                      |
| Model list is missing the seeded models                              | `init.sql` did not run: it only runs on an empty Postgres volume                                                                                                                                                                                    |
| Upload returns **503**                                               | Count/byte capacity, memory risk or Redis availability. Definite refusals include Retry-After; an unknown acceptance reply must not be treated as definite rejection. Check INFO memory and the active set.                                         |
| Upload returns 413                                                   | Larger than `MAX_UPLOAD_BYTES`                                                                                                                                                                                                                      |
| Upload returns 429                                                   | The key or shared account limit was exceeded. Honor the remaining-window Retry-After header                                                                                                                                                         |
| `503 Model is currently disabled`                                    | `status` is `disabled`, or you pinned a disabled version                                                                                                                                                                                            |
| `404 Unknown model` for an existing model                            | Check whether this was an exact detail/WS lookup (default v1), an unknown exact pin, or an absent model; unpinned REST distinguishes disabled models with 503; see [Registry and canary](registry-and-canary.md#how-a-model-version-is-chosen-rest) |
| `404 Job not found or expired`                                       | Retained terminal result expired, unknown ID, or foreign owner; overdue active work becomes failed                                                                                                                                                  |
| Job `failed` with `Invalid image data` or `Invalid audio data`       | Permanent input error; no retries were attempted                                                                                                                                                                                                    |
| Job `processing` while its entry is pending                          | Check its stream ID in `inference:retry:<worker>`. A due score is Redis milliseconds; a scheduled entry retains its original pending ID and capacity. Do not ACK or delete it manually.                                                             |
| Job `failed` after three delayed retries                             | Check persisted `starts` (maximum 4), DLQ safe reason and deadline. A fresh worker can reclaim after `RECLAIM_IDLE_MS`; a dead worker can consume its start budget.                                                                                 |
| Jobs complete but ClickHouse has no rows                             | `CLICKHOUSE_HOST` unset, DDL not applied, or the back-off window; look for `metric insert failed`                                                                                                                                                   |
| Canary receives no traffic                                           | `canary_percent` is set on the wrong row (it is read from the highest version), the model has fewer than two active versions, or you are using the WebSocket path or `?version=`                                                                    |
| WebSocket closes 4401 / 4404 / 4503 / 1009                           | Bad or missing key / unknown model or version / disabled model / message above `MAX_UPLOAD_BYTES`                                                                                                                                                   |
| WebSocket reports `Inference service unavailable`                    | Unexpected transport errors are sanitized. Inspect safe local diagnostics without disclosing endpoints or credentials.                                                                                                                              |
| Worker container restarts repeatedly                                 | One of its three processes exited; check logs. On Kubernetes an out-of-memory kill is likely if the limit is below about 2.5 GiB for OCR                                                                                                            |
| Gateway cannot import `inference_pb2`                                | The protobuf stubs were not generated. All three images build bindings from `inference.proto`; startup does not compile them                                                                                                                        |
| Tests leave rows behind                                              | Unexpected after guarded teardown; inspect preserved failure evidence and fixture identities; never reset data ([Testing](testing.md#test-hygiene))                                                                                                 |
| Data disappeared after `docker compose down -v`                      | `-v` deletes the Postgres and Redis volumes. Recreate users, keys and models                                                                                                                                                                        |
| Redis restart lost jobs on Kubernetes                                | Check the PVC identity, effective AOF policy, write/rewrite status and recovery evidence; recent acknowledged writes can still be lost                                                                                                              |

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

Retained P10 evidence exercised separate-volume restore before live conversion and preserved logical data. This historical experiment was not repeated during Markdown verification; the procedure above is an operator template, not evidence of a fresh backup of the current installation. No migration against normal owner application data is authorized by this guide. Existing ephemeral Kubernetes Redis requires a quiesced export/restore or drained migration before replacement; merely adding a PVC cannot recover old ephemeral contents.

### Verification and recovery

Use `CONFIG GET` and `INFO` on the intended instance:

```bash
docker compose exec -T redis redis-cli CONFIG GET appendonly appendfsync save maxmemory maxmemory-policy dir
docker compose exec -T redis redis-cli INFO persistence
docker compose exec -T redis redis-cli INFO memory
kubectl --context="$MODEL_MESH_KUBE_CONTEXT" -n modelmesh get pvc redisdata
kubectl --context="$MODEL_MESH_KUBE_CONTEXT" -n modelmesh exec deployment/redis -- redis-cli INFO persistence
```

Check `aof_last_write_status`, `aof_last_bgrewrite_status`, rewrite progress, `aof_pending_bio_fsync`, `aof_delayed_fsync`, free space and memory. Preserve Redis 7's whole multipart AOF directory and manifest for an AOF backup, coordinated with rewrite; copying a random active incremental file is not a consistent backup. Retain versioned backups on separate storage and test restores. Never repair corruption or delete a volume without an operator-approved recovery plan.

The guarded helper requires an empty experiment DB numbered 3-15, an output directory outside the checkout, and ownership-verified P10 resources. Docker mode additionally requires exact project/volume/network/loopback/run-ID agreement; Kubernetes mode accepts only the isolated `modelmesh-p10` context and P10-labelled `modelmesh` namespace. It refuses unrelated contexts and retained test/smoke projects before operations. It never flushes data. Use the existing Python test environment (`MODEL_MESH_PYTHON` can select its interpreter):

```bash
bash scripts/verify_persistence.sh --project modelmesh-p10-demo   --container modelmesh-p10-demo-redis --redis-url redis://127.0.0.1:16410/3   --operation restart --output "$HOME/modelmesh-evidence/persistence-run-1"
```

Create only a new dedicated fixture: label container, volume and network with `modelmesh.phase=P10`, `modelmesh.purpose=persistence-verification` and `com.docker.compose.project=modelmesh-p10-demo`; name its volume `modelmesh-p10-demo_redisdata`, its network `modelmesh-p10-demo_default`, and mount only that volume at `/data`. Use a fixed free loopback port, Redis 7 AOF/everysec/noeviction and a bounded memory limit. Never relabel an existing instance to bypass the guard. `--operation recreate` retains this fixture's volume; `abrupt` deliberately omits the sync-interval wait and is a process-failure observation, not a power-loss test. Kubernetes `pod-replace` retains and verifies the PVC UID, stops/resumes its workers, and manages its own loopback port-forward.

The fixture saves success/failure results, pending and delayed work, start counters, ownership, idempotency bindings and TTLs. It compares exact acknowledged/recovered job ID sets and stream/group state, then resumes real Consumer logic with explicitly deterministic inference and verifies terminal outcomes and released reservations. Real OCR/ASR inference is tested separately. Everysec may still lose recent acknowledged writes; the nominal interval is not a universal strict upper bound. AOF is not a backup, and a single Redis/PVC provides no high availability or guaranteed RPO/RTO.

### Historical verification and rollback

Historical persistence samples and limitations are centralized in the [results ledger](local-verification-results.md). Runtime configuration, successful restart and successful backup restore establish different properties. Do not infer host/power/disk-failure survival, HA or a guaranteed RPO/RTO from process-restart checks.

For software rollback, quiesce admissions and reconcile work before changing applications. Prefer retaining AOF/noeviction/storage protection while rolling back code. Returning to RDB-only operation requires a current tested snapshot/export and coordinated configuration transition. Preserve results and replay data; never use volume deletion, manual ACK or counter edits as recovery steps.

## Troubleshooting and safe response

| Symptom                          | Diagnostic                                                                         | Safe action and verification                                                                                              |
| -------------------------------- | ---------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------- |
| 401 / revoked key                | Key ID metadata via owner JWT; check correct Bearer credential type                | Replace/revoke ordinary key, retry new lookup; never log raw value                                                        |
| 429                              | Retry-After and key/user policy                                                    | Wait remaining window; review legitimate quota needs rather than issuing keys to bypass account quota                     |
| 413 / invalid image or audio     | Exact bytes, MIME, dimensions/duration, multipart overhead                         | Correct input within policy; verify valid fixture; do not remove limits                                                   |
| Unknown/disabled/ambiguous model | Public listing and exact version; operator SQL inventory of labels                 | Correct pin or review active aliases; no automatic rename or invented fallback                                            |
| 503 queue capacity               | ZCARD deadlines, reserved bytes, INFO memory/persistence                           | Let work complete; check worker readiness/headroom; preserve accepted IDs                                                 |
| queued/processing too long       | Per-worker XPENDING, retry sorted set, gateway expiry task, worker logs            | Restore matching consumer/dependencies; compare deadline; do not manually ACK/delete live work                            |
| Unexpected DLQ                   | Safe diagnostic reason/model/job and retained public failed result                 | Correct input/model/dependency; a fresh submission is explicit new work, not automatic redrive                            |
| SQL/Redis unavailable            | Health, bounded readiness, service logs, disk/memory and private endpoint settings | Restore dependency, verify readiness plus owner poll; preserve volumes                                                    |
| AOF write/rewrite failure        | INFO persistence, disk space, permissions, memory/COW                              | Stop new admissions if unsafe, preserve directory, diagnose storage; test isolated restore before recovery                |
| OOM / failed worker readiness    | Inspect OOMKilled/restarts, cgroup peaks, model startup logs                       | Stop optional idle workloads, budget representative peaks; preserve failed evidence; avoid repeated uncontrolled restarts |
| Missing weights                  | Verify image/cache path and configured model                                       | Reuse verified default image; explicitly provision nondefault weights once, never routine redownload                      |
| Smoke cleanup failure            | Guarded script exit and exact identity/model snapshot                              | Preserve failure, remove only known scratch IDs/restore recorded fields, rerun state checks                               |
| Benchmark reconciliation failure | Compare offered/accepted/terminal ID sets and deadlines                            | Fail the run, retain missing/unknown observations; never count listing 200s as inference                                  |
| Kubernetes management failure    | Explicit context/profile status, private kubeconfig, PVC identity                  | Repair management access to retained profile; do not delete/recreate storage to get a green status                        |

Before cluster commands set `MODEL_MESH_KUBE_CONTEXT` to the intended isolated context and inspect it. `kubectl` commands here are operational templates; they must not silently target a default/shared cluster. Service restart is `docker compose restart <service>` only after assessing in-flight work. Safe shutdown quiesces submissions, reconciles work and uses `docker compose stop`; restart with existing images and verify readiness and a real request. A restart alone does not migrate schemas or rotate passwords. For rollbacks follow [queue cutover](queue-and-workers.md#cutover-and-rollback).
