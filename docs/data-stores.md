# Data stores

What lives in Postgres, Redis and ClickHouse, with exact keys, lifetimes and the places where the schema and the code disagree. Behaviour marked **verified** was observed on a real Postgres 16 and Redis 7.0.15 in the review environment.

| Store               | Holds                                                             | Required?                                          |
| ------------------- | ----------------------------------------------------------------- | -------------------------------------------------- |
| **Postgres 16**     | Users, API keys, the model registry                               | Yes                                                |
| **Redis 7**         | Job stream, payloads, job status and results, rate-limit counters | Yes                                                |
| **ClickHouse 24.8** | One row per finished job (metrics)                                | No. Kubernetes only, and only if you apply the DDL |

## Postgres

### Schema

```mermaid
erDiagram
    users ||--o{ api_keys : "owns"
    api_keys ||--o{ requests : "unused"
    models ||--o{ requests : "unused"
    users {
        uuid id PK
        text email UK
        text password_hash
        timestamptz created_at
    }
    api_keys {
        uuid id PK
        uuid user_id FK
        text key_hash UK
        int rate_limit_per_min
        bool is_admin
        bool revoked
        timestamptz created_at
    }
    models {
        uuid id PK
        text name
        text version
        text worker_name
        text protocol
        text endpoint
        text status
        bool supports_streaming
        int canary_percent
        text description
        timestamptz created_at
    }
    requests {
        uuid id PK
        uuid api_key_id FK
        uuid model_id FK
        text model_type
        text status
        int latency_ms
        timestamptz created_at
    }
```

| Table      | Notes                                                                                                                                                                                                                                               |
| ---------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `users`    | `password_hash` is bcrypt. Email is unique                                                                                                                                                                                                          |
| `api_keys` | Only the **SHA-256 hex** of the key is stored; the raw key is shown once at creation. `rate_limit_per_min` defaults to 60. `is_admin` and `revoked` default to false. Deleting a user cascades to their keys                                        |
| `models`   | `UNIQUE (name, version)`. Constraints (named): `protocol` in `http`/`grpc`; `status` in `active`/`disabled`/`deleted`; `canary_percent` between 0 and 100 (default 0, not null). `supports_streaming` defaults to false. `version` defaults to `v1` |
| `requests` | **Never written or read by any code.** It exists in `db/init.sql` and the Kubernetes ConfigMap only (checked by searching the whole repository)                                                                                                     |

The extension `pgcrypto` is created by `init.sql`; the admin-promotion SQL below relies on its `digest()` function.

### Seed rows

`init.sql` inserts two models (`ON CONFLICT DO NOTHING`):

| name      | version | worker_name      | protocol | endpoint                           | supports_streaming |
| --------- | ------- | ---------------- | -------- | ---------------------------------- | ------------------ |
| `doc-ocr` | `v1`    | `doc-ocr-worker` | `http`   | `http://doc-ocr-worker:8001/infer` | false              |
| `asr`     | `v1`    | `asr-worker`     | `http`   | `http://asr-worker:8002/infer`     | true               |

These endpoints are Compose service names. In Kubernetes the same names resolve inside the `modelmesh` namespace.

### When the schema is applied

- **Compose:** `db/init.sql` is mounted into `/docker-entrypoint-initdb.d/` and runs **only when the Postgres volume is empty**. An existing volume keeps its old schema; apply the files in `migrations/` by hand. They are not mounted.
- **Kubernetes:** the same SQL is embedded in `k8s/postgres/init-configmap.yaml`. The two copies are identical today (checked), but they are two copies; regenerate the ConfigMap from `init.sql` whenever it changes.

### Migrations

| File                                                | Does                                                                     | Idempotent? |
| --------------------------------------------------- | ------------------------------------------------------------------------ | ----------- |
| `migrations/003_add_supports_streaming.sql`         | Adds `supports_streaming`; historically sets it true for `asr` v1 | DDL repeats safely; UPDATE overwrites customization |
| `migrations/004_canary_percent_and_constraints.sql` | Adds `canary_percent NOT NULL DEFAULT 0` and the three CHECK constraints | Yes         |

P09 adds no SQL migration or database version-regex constraint. Canonical new versions (ASCII `v0` or `v` followed by a nonzero decimal integer, maximum 32 characters), merged destination validation and numeric-alias conflict checks are application rules. SQL retains exact `(name, version)` uniqueness and protocol/status/percentage constraints. Inventory legacy labels before upgrading; preserve IDs and require explicit operator remediation for ambiguous active numeric pairs. Exact legacy pins remain readable.

The guarded test runner skips historical 003 when the column already exists. On an older schema without the column, it applies the original migration once. Never manually replay its data UPDATE on customized seed rows: an ASR v1 `supports_streaming=false` setting must remain false. Existing initialized volumes are not reinitialized. Registry writes lock merged updates transactionally; registration uses conflict-aware INSERT and per-name serialization. No unrelated rows are merged, renamed or deleted. See [Registry and canary](registry-and-canary.md#upgrade-and-rollback) for upgrade and rollback limitations.

Verified: applying both on top of a database built from `init.sql` produced only "already exists, skipping" notices and no errors. A database that predates migration 004 makes `GET /v1/models` fail with `KeyError: 'canary_percent'`.

### Connection settings

`DATABASE_URL` (default `postgresql://user:pass@localhost/modelmesh`). The Compose file uses `postgresql://user:pass@postgres/modelmesh` with the password in plain text. Kubernetes reads `db-secret` (`url` and `postgres-password`).

### Making a key an administrator

There is **no API** for this. Admin keys are created with SQL (shown in the setup guide):

```sql
UPDATE api_keys SET is_admin = TRUE
WHERE key_hash = encode(digest('<the raw API key>', 'sha256'), 'hex');
```

### Where schema and code disagree

- `status = 'deleted'` is allowed by the constraint, but no code path sets it. `DELETE /v1/models/{id}` sets `disabled`.
- `revoked` is read by key lookup, but nothing sets it. There is no endpoint to list or revoke keys.
- `requests` is dead schema.

## Redis

One standalone Redis 7 instance stores queue lifecycle state, replay bindings and rate counters. Gateway and workers preserve binary responses. PostgreSQL remains the registry and credential store.

### Persistent state

| Key/state | Purpose and lifetime |
|---|---|
| `inference_jobs:{worker}` | One live stream entry per accepted job; its owning consumer group and pending-entry list survive with Redis data. Terminal cleanup ACKs and deletes the entry. |
| `job:{job_id}` | Owner, selected model/version, state, deadline, worker/entry, starts, attempt owner/token and heartbeat/lease metadata. Active until resolved; terminal metadata retained for 7,200 seconds from publication. |
| `payload:{job_id}` | Binary payload, bounded by the admission deadline; removed during terminal cleanup. |
| `inference:deadlines`, `inference:payload_bytes` | Active/resolving membership and exact reserved raw payload bytes, shared across workers. |
| `inference:retry:{worker}` | Delayed retry scores; the same job remains pending. At most four reserved starts, including crash recovery. |
| `inference_jobs_dlq` | Bounded recent failure diagnostics, approximately 1,000 entries. |
| `inference:idempotency:*` | Owner-scoped digest/fingerprint/original response. Active bindings do not expire independently; terminal bindings share completion retention. Replay retains the original job and selected version. |
| `rl:{key_id}`, `rl:user:{user_id}`, `rl:auth:*` | Per-key/account/auth fixed-window counters and expiration. Persistence does not extend their original expiry times. |
| Legacy stream/results/owner/status keys | Retained compatibility data. Do not delete or reinterpret these during a persistence upgrade. Back up every Redis database, not only DB0. |

Persistence stores bytes and queue ownership records; it does not preserve a native model call in progress. A recovered job can execute inference again. Conditional terminal publication and attempt ownership remain necessary; this is not exactly-once execution.

### Persistence policy and storage

Compose retains `redisdata:/data`, enables `appendonly yes`, `appendfsync everysec`, and `maxmemory-policy noeviction`. `REDIS_MAXMEMORY` defaults to `512mb` and may be overridden in the private Compose environment. Application services wait for Redis's healthcheck. PING establishes availability, not durable writes or spare capacity.

Kubernetes retains one Redis replica with `Recreate`, a `redisdata` ReadWriteOnce PVC mounted at `/data`, AOF/everysec/noeviction, and bounded readiness checks. Apply the PVC before Redis. Its existing `200mb` Redis maximum and `256Mi` container limit remain unchanged. The local PVC requests 1Gi; sizing assumptions and observed pressure results are in [Operations](operations.md#redis-persistence-and-safe-upgrades). Do not run two writers on the data path.

The default RDB snapshot rules remain enabled alongside AOF. Redis 7 uses a multipart AOF directory and manifest; preserve the whole directory. With AOF enabled, startup loads its AOF state. Simply adding the startup flag to an existing RDB-only deployment can load empty AOF state instead of the existing snapshot. Follow the verified backup, separate-volume restore and live-transition procedure before persisting the startup configuration.

### Memory and durability boundaries

Admission is bounded by job count, raw bytes plus provisional metadata, and measured Redis memory. Its default memory budget is at most 80% of the effective `maxmemory`; an explicit `QUEUE_MEMORY_BUDGET_BYTES` can only lower it. Thus the proposed 512mb policy does not offer 512MiB of payload capacity. The Kubernetes 200mb policy yields an admission ceiling of 160MiB before other usage. The reserve was tested for bounded terminal writes and AOF rewrite; it does not cover every result, client buffer, fork/COW pattern or external writer.

AOF everysec can lose recent acknowledged writes under some failures. The nominal interval is not a universal strict loss bound. A successful graceful restart or process-kill sample does not simulate host OS failure, power loss, disk failure, volume deletion or data corruption. This single-node example provides neither high availability nor a guaranteed RPO/RTO. AOF is not a backup.

Inspect actual settings with `CONFIG GET appendonly appendfsync save maxmemory maxmemory-policy dir` and `INFO persistence`, rather than relying only on YAML. Check write/rewrite status, rewrite progress, delayed fsyncs, disk space and memory. [Operations](operations.md#redis-persistence-and-safe-upgrades) describes recovery, backups and safe rollback.

## ClickHouse

### Table

`clickhouse/init.sql` (marked in its header as **reconstructed** from the insert statements and documented queries; verify with `SHOW CREATE TABLE` against a live table):

```sql
CREATE TABLE IF NOT EXISTS request_metrics (
    timestamp     DateTime DEFAULT now(),
    request_id    String,
    model_id      String,
    model_name    String,
    model_version String,
    worker_name   String,
    status        String,      -- 'success' or 'error'
    latency_ms    UInt32
) ENGINE = MergeTree
ORDER BY (model_name, model_version, timestamp);
```

No partitioning and no TTL, so the table grows without bound.

### What writes to it

Both Redis workers, once per job, on the **final** outcome only. A retry that will continue writes nothing. `latency_ms` is the duration of the last attempt, not including earlier attempts or backoff sleeps.

Not measured: direct WebSocket inference, and jobs that never finish.

The writer:

- is disabled when `CLICKHOUSE_HOST` is unset;
- creates its client lazily with a 2 s connect and 5 s send/receive timeout;
- inserts one row per call, off the event loop;
- on any failure drops the client and skips attempts for **60 seconds**; rows for jobs finishing in that window are lost, not buffered;
- logs at most one warning per back-off window.

Per-process back-off state means each worker process decides independently.

### Deploying it (Kubernetes only)

The manifests mount the SQL ConfigMap into the initialization directory, but provide no persistent ClickHouse data volume. Deployment availability and even SELECT 1 can precede completion of initialization; verify SHOW CREATE TABLE and a dummy insert/query before relying on metrics. The init SQL can also be applied explicitly once the final server is ready:

```bash
kubectl exec -i -n modelmesh deployment/clickhouse -- clickhouse-client --multiquery < clickhouse/init.sql
```

The development image runs with `CLICKHOUSE_SKIP_USER_SETUP=1`, which removes the default-user password. That is not production-safe. Compose has no ClickHouse service, so metrics are off there.

### Useful queries

Latency over successful jobs only:

```sql
SELECT model_name, model_version,
       count() AS successful_jobs,
       avg(latency_ms) AS avg_latency_ms,
       quantile(0.95)(latency_ms) AS p95_latency_ms
FROM request_metrics
WHERE timestamp > now() - INTERVAL 1 HOUR AND status = 'success'
GROUP BY model_name, model_version;
```

Error rate over all final rows (errors stay in the denominator):

```sql
SELECT model_name, model_version,
       countIf(status = 'error') / count() AS error_rate
FROM request_metrics
WHERE timestamp > now() - INTERVAL 1 HOUR
GROUP BY model_name, model_version;
```

The canary guard runs a parameterised version of the second query; see [Registry and canary](registry-and-canary.md#the-rollback-guard).
