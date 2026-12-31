# Data stores

What lives in Postgres, Redis and ClickHouse, with exact keys, lifetimes and the places where the schema and the code disagree. Current schema and lifecycle references use the tracked source; measured observations are centralized in the [results ledger](local-verification-results.md).

| Store               | Holds                                                             | Required?                                          |
| ------------------- | ----------------------------------------------------------------- | -------------------------------------------------- |
| **Postgres 16**     | Users, API keys, the model registry                               | Yes                                                |
| **Redis 7**         | Job stream, payloads, job status and results, rate-limit counters | Yes                                                |
| **ClickHouse 24.8** | Best-effort final-attempt rows (metrics)                          | No. Kubernetes only, and only if you apply the DDL |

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
| `requests` | Unused by runtime gateway/worker paths; test and safety fixtures inspect it. Its schema is defined in `db/init.sql` and the Kubernetes ConfigMap ; preserve the table and its existing rows                                                         |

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
- **Kubernetes:** the same SQL is embedded in `k8s/postgres/init-configmap.yaml`. The ConfigMap must match the tracked SQL (verify after edits), but they are two copies; regenerate the ConfigMap from `init.sql` whenever it changes.

### Migrations

| File                                                | Does                                                                                       | Idempotent?                                         |
| --------------------------------------------------- | ------------------------------------------------------------------------------------------ | --------------------------------------------------- |
| `migrations/003_add_supports_streaming.sql`         | Adds `supports_streaming`; historically sets it true for `asr` v1                          | DDL repeats safely; UPDATE overwrites customization |
| `migrations/004_canary_percent_and_constraints.sql` | Adds `canary_percent NOT NULL DEFAULT 0` and the three CHECK constraints                   | Yes                                                 |
| `migrations/005_api_key_invariants.sql`             | Preflight/lock key rows; enforce ownership, flags and rate constraints, partial user index | Yes; unsafe rows refuse without deletion            |

P09 adds no SQL migration or database version-regex constraint. Canonical new versions (ASCII `v0` or `v` followed by a nonzero decimal integer, maximum 32 characters), merged destination validation and numeric-alias conflict checks are application rules. SQL retains exact `(name, version)` uniqueness and protocol/status/percentage constraints. Inventory legacy labels before upgrading; preserve IDs and require explicit operator remediation for ambiguous active numeric pairs. Exact legacy pins remain readable.

The guarded test runner skips historical 003 when the column already exists. On an older schema without the column, it applies the original migration once. Never manually replay its data UPDATE on customized seed rows: an ASR v1 `supports_streaming=false` setting must remain false. Existing initialized volumes are not reinitialized. Registry writes lock merged updates transactionally; registration uses conflict-aware INSERT and per-name serialization. No unrelated rows are merged, renamed or deleted. See [Registry and canary](registry-and-canary.md#upgrade-and-rollback) for upgrade and rollback limitations.

Fresh init and upgraded volumes are different paths. Inspect columns/constraints before deployment; missing required columns can break reads. Tests exercise fresh/upgraded migration 005, repetition and unsafe-row refusal; guarded test setup records applied SQL hashes rather than replaying seed updates.

### Connection settings

`DATABASE_URL` is required; gateway startup refuses an empty value. Compose constructs it using the required private `POSTGRES_PASSWORD`. Kubernetes reads `db-secret` (`url` and `postgres-password`). Keep values private.

### Making a key an administrator

There is **no API** for this. Admin keys are created with SQL (shown in the setup guide):

```sql
UPDATE api_keys SET is_admin = TRUE
WHERE key_hash = encode(digest('<the raw API key>', 'sha256'), 'hex');
```

### Where schema and code disagree

- `status = 'deleted'` is allowed by the constraint, but no public API path sets it. `DELETE /v1/models/{id}` sets `disabled`.
- Owner JWT endpoints list key metadata and revoke ordinary keys; operator SQL manages admin status.
- `requests` has no runtime writer; test/safety fixtures still inspect it and retained rows can constrain deletion.

## Redis

One standalone Redis 7 instance stores queue lifecycle state, replay bindings and rate counters. Gateway and workers preserve binary responses. PostgreSQL remains the registry and credential store.

### Persistent state

| Key/state                                        | Purpose and lifetime                                                                                                                                                                                                          |
| ------------------------------------------------ | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `inference_jobs:{worker}`                        | One live stream entry per accepted job; its owning consumer group and pending-entry list survive with Redis data. Terminal cleanup ACKs and deletes the entry.                                                                |
| `job:{job_id}`                                   | Owner, selected model/version, state, deadline, worker/entry, starts, attempt token; pending owner/idle lease belongs to the group PEL. Active until resolved; terminal metadata retained for 7,200 seconds from publication. |
| `payload:{job_id}`                               | Binary payload, bounded by the admission deadline; removed during terminal cleanup.                                                                                                                                           |
| `inference:deadlines`, `inference:payload_bytes` | Active/resolving membership and exact reserved raw payload bytes, shared across workers.                                                                                                                                      |
| `inference:retry:{worker}`                       | Delayed retry scores; the same job remains pending. At most four reserved starts, including crash recovery.                                                                                                                   |
| `inference_jobs_dlq`                             | Bounded recent failure diagnostics, approximately 1,000 entries.                                                                                                                                                              |
| `inference:idempotency:*`                        | Owner-scoped digest/fingerprint/original response. Active bindings do not expire independently; terminal bindings share completion retention. Replay retains the original job and selected version.                           |
| `rl:{key_id}`, `rl:user:{user_id}`, `rl:auth:*`  | Per-key/account/auth fixed-window counters and expiration. Persistence does not extend their original expiry times.                                                                                                           |
| Legacy stream/results/owner/status keys          | Retained compatibility data. Do not delete or reinterpret these during a persistence upgrade. Back up every Redis database, not only DB0.                                                                                     |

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

No TTL/uniqueness is specified; there is no automatic retention policy. Apply operator retention and disk monitoring. A live SHOW CREATE comparison has not been rerun in this documentation session; treat live deployed DDL as unverified until queried.

### What writes to it

Both Redis workers may attempt an insert after a winning **final** transition. A continuing retry writes nothing; cooldown or ambiguous replies can omit final telemetry. `latency_ms` is the duration of the last attempt, not including earlier attempts or backoff sleeps.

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

## Exact structure and lifecycle reference

Source: root [queue_store.py](../queue_store.py) `_ADMIT`, `_BEGIN`, `_FINISH`, `_SCHEDULE`, `_TAKE_DUE`, `_HEARTBEAT`; [rate_limit.py](../gateway/rate_limit.py) `_WINDOWS`.

| Key pattern / type                                                          | Writer and reader                                        | Fields / creation and update                                                                                                                                                       | Expiry / deletion / recovery                                                                                                                   |
| --------------------------------------------------------------------------- | -------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------- |
| `job:{uuid}` hash                                                           | Admission; begin, finish, heartbeat/recovery; owner poll | owner, serialized state, phase, worker, entry, deadline, size, model_id/name/version, api_key_id, released; later starts, attempt, completed, reason, dlq_id, optional idempotency | No blind active TTL. Completion+7,200,000 ms after cleanup; interrupted cleanup persists metadata. Restarts retain it if Redis retains writes. |
| `payload:{uuid}` binary string                                              | Admission; begin reads; finish deletes                   | Exact file bytes; SET PX at admission                                                                                                                                              | Admission TTL milliseconds; explicit terminal DEL. Capacity uses stored size even after bytes expire.                                          |
| `inference:deadlines` sorted set                                            | Admission/finish/sweeper/poll                            | member job UUID, score admission deadline or cleanup completion time                                                                                                               | No key TTL; remove member only through conditional release. ZCARD is active/resolving count.                                                   |
| `inference:payload_bytes` string integer                                    | Admission/finish                                         | Exact raw payload-byte sum; no allocator/result accounting                                                                                                                         | No TTL; decremented once using released checkpoint. Do not edit manually.                                                                      |
| `inference_jobs:{worker}` stream                                            | Admission; consumer reads/claims; finish ACK/DEL         | job_id, model_id, model_name/version, worker_name, api_key_id, status                                                                                                              | Live entries have no MAXLEN/TTL. Terminal cleanup deletes exact entry. Group/PEL persist with Redis.                                           |
| `{worker}_group` group and PEL                                              | Consumer XGROUP/XREADGROUP/XAUTOCLAIM/XCLAIM             | Delivery ownership, idle age, pending stream IDs                                                                                                                                   | Not standalone keys. ACK clears PEL; missing group is recreated; data loss is not repaired by group recreation.                                |
| `inference:retry:{worker}` sorted set                                       | Schedule/due transfer/finish                             | Original stream entry ID → Redis due time in ms                                                                                                                                    | No TTL; due transfer or finish removes member. Same pending entry, no re-enqueue.                                                              |
| `inference_jobs_dlq` stream                                                 | Winning failed finish                                    | job_id, reason, model_id/name/version, worker_name                                                                                                                                 | MAXLEN approximately 1,000; no time TTL; not full failure history.                                                                             |
| `inference:idempotency:{sha256}` hash                                       | Keyed admission; replay; finish expiry                   | fingerprint, original response, job_id; job hash holds binding key                                                                                                                 | Active binding no independent TTL; same absolute completion retention as job; after expiry reused key may create work.                         |
| `rl:{key_id}`, `rl:user:{user_id}` strings                                  | infer/socket quota Lua                                   | Atomic increment; key/user both charged                                                                                                                                            | PEXPIRE 60,000 ms when absent; preserve existing TTL; repair missing TTL.                                                                      |
| `rl:auth:{register-or-login}:{peer-sha256}` string                          | auth quota Lua                                           | Independent operation/immediate-peer scope                                                                                                                                         | Same fixed-window TTL. Redis recovery does not reset stored expiration.                                                                        |
| legacy `job:{id}:owner`, `result:{id}`, `job:{id}:status`, `inference_jobs` | Legacy compatibility read                                | MGET snapshot only after no new hash found                                                                                                                                         | Original retained lifetimes, not extended. Preserve history; missing old bodies are not reconstructed.                                         |

`request_identity` uses compact ASCII JSON `[str(owner), client_key]` hashed for the binding suffix. Fingerprint is SHA-256 of compact JSON `[model_name, requested_version_or_null, sha256(payload)]`. No raw idempotency header is used as a Redis key. Heartbeat ownership uses the group PEL and job attempt token rather than a separate expiring heartbeat record. Lua isolation does not provide rollback for arbitrary runtime errors; admission explicitly compensates checked writes and reports uncertainty when compensation is not confirmed.

### PostgreSQL constraint and index details

The following is the complete fresh-install column contract from
[db/init.sql](../db/init.sql), mirrored in the Kubernetes init ConfigMap. A default
is used when a column is omitted; it does not prohibit explicit SQL NULL unless
the column is non-null. API schemas can impose stronger rules than this DDL.

| Table    | Column             | SQL type    | Nullable | Default / relationship                   |
| -------- | ------------------ | ----------- | -------- | ---------------------------------------- |
| users    | id                 | UUID        | no       | gen_random_uuid(); primary key           |
| users    | email              | TEXT        | no       | none; unique                             |
| users    | password_hash      | TEXT        | no       | none; bcrypt hash, no plaintext password |
| users    | created_at         | TIMESTAMPTZ | yes      | now()                                    |
| api_keys | id                 | UUID        | no       | gen_random_uuid(); primary key           |
| api_keys | user_id            | UUID        | no       | users(id), ON DELETE CASCADE             |
| api_keys | key_hash           | TEXT        | no       | none; unique SHA-256 hex                 |
| api_keys | rate_limit_per_min | INT         | no       | 60; CHECK 1–1000                         |
| api_keys | is_admin           | BOOLEAN     | no       | FALSE                                    |
| api_keys | created_at         | TIMESTAMPTZ | yes      | now()                                    |
| api_keys | revoked            | BOOLEAN     | no       | FALSE                                    |
| models   | id                 | UUID        | no       | gen_random_uuid(); primary key           |
| models   | name               | TEXT        | no       | none; unique together with version       |
| models   | version            | TEXT        | no       | 'v1'; unique together with name          |
| models   | worker_name        | TEXT        | no       | none; queue stream selector              |
| models   | protocol           | TEXT        | no       | none; CHECK http/grpc                    |
| models   | endpoint           | TEXT        | no       | none; direct transport destination       |
| models   | status             | TEXT        | no       | 'active'; CHECK active/disabled/deleted  |
| models   | supports_streaming | BOOLEAN     | no       | FALSE                                    |
| models   | canary_percent     | INT         | no       | 0; CHECK 0–100                           |
| models   | description        | TEXT        | yes      | none                                     |
| models   | created_at         | TIMESTAMPTZ | yes      | now()                                    |
| requests | id                 | UUID        | no       | gen_random_uuid(); primary key           |
| requests | api_key_id         | UUID        | yes      | api_keys(id), default NO ACTION          |
| requests | model_id           | UUID        | yes      | models(id), default NO ACTION            |
| requests | model_type         | TEXT        | no       | none                                     |
| requests | status             | TEXT        | no       | none; comment is not a CHECK constraint  |
| requests | latency_ms         | INT         | yes      | none; no nonnegative CHECK               |
| requests | created_at         | TIMESTAMPTZ | yes      | now()                                    |

Primary-key and unique constraints create their supporting indexes. The explicit
partial index `api_keys_active_user_idx(user_id) WHERE revoked = FALSE` supports
the active-key count under the owner-row lock; it does not itself enforce the
configurable five-key policy. Exact `(name, version)` uniqueness prevents duplicate
labels, while application transactions additionally prevent numeric aliases and
validate merged route updates. Foreign keys preserve references; nullable request
foreign keys do not mean referenced rows may always be deleted. Although requests
has no runtime writer, old rows can still block deletion through NO ACTION.

Migration 003 adds streaming support and updates ASR capability; 004 adds canary
and route constraints; 005 checks legacy key data before enforcing owner/rate/flag
invariants and adding the partial index. Initialization is not an upgrade engine:
`CREATE TABLE IF NOT EXISTS` leaves an existing table unchanged. Review and apply
the [documented migrations](#when-the-schema-is-applied) to retained installations;
never discard data to obtain the fresh schema. Isolated tests exercise fresh,
upgrade, replay and invalid-row behavior in
[test_account_limits.py](../tests/test_account_limits.py).

[init.sql](../db/init.sql) is authoritative for fields/types/defaults. All table IDs are UUID primary keys with `gen_random_uuid()`; created_at columns are nullable TIMESTAMPTZ default now(). `users.email` and `password_hash` are non-null; email has a unique index. `api_keys.user_id`, key_hash, rate, flags are non-null; user deletion cascades keys; key_hash is unique, rate CHECK 1–1000, partial `api_keys_active_user_idx` indexes user_id where revoked=false. Models require name/version/worker/protocol/endpoint/status/streaming/canary; description is nullable; (name,version) unique. Protocol/status/canary CHECKs match the schema table above. Requests has nullable API-key/model foreign keys with default NO ACTION (no cascade), required model_type/status and nullable latency_ms. Neither request status nor latency has a CHECK. No active implementation writes the requests table.

Do not infer physical deployed constraints from a ConfigMap alone. Query `information_schema.columns`, `pg_constraint` and `pg_indexes` on the intended database after migrations. Legacy rows must be reviewed before migration 005; its preflight invents no owners and deletes no records. See [Testing](testing.md) for the isolated migration regressions.

## Persistence and recovery boundary

```mermaid
flowchart LR
    G[Gateway and workers] -->|lifecycle writes| R[Single Redis writer]
    R -->|AOF everysec plus configured snapshots| V[(Named volume or RWO PVC)]
    V -->|load retained data after replacement| N[Replacement Redis process]
    N --> J[Jobs payloads bindings groups PEL and retries]
    J --> C[Consumers reclaim or expiry resolves]
    V -.->|coordinated consistent copy| B[(Separate backup storage)]
    B -->|isolated restore verification| S[Separate Redis volume and instance]
```

The dashed backup step requires an operator procedure; persistence does not perform it automatically. A retained model invocation is not part of Redis storage, and acknowledged writes can still be lost. Never run two Redis writers on the same data directory.
