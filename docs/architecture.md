# Architecture

[README](../README.md) · [API](api.md) · [Queue](queue-and-workers.md) · [Operations](operations.md)

ModelMesh separates admission from CPU inference. PostgreSQL stores identities and routing metadata; Redis stores mutable inference lifecycle state. The supplied workers run EasyOCR and Whisper tiny. The separation lets a caller leave an accepted job running and poll later, while direct clients can receive a result on their existing connection. These are implementation trade-offs, not claims about historical design intent.

## Components and trust boundaries

| Boundary / implementation                                                                                                                  | Responsibility, inputs and outputs                                                                 | State and failure behavior                                                                                                                  |
| ------------------------------------------------------------------------------------------------------------------------------------------ | -------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------- |
| Client → [gateway/main.py](../gateway/main.py)                                                                                             | Multipart queued uploads; JSON accounts/registry operations; whole-file WebSocket messages         | Gateway enforces credentials, quota, envelope and file limits. Public schemas omit worker destinations. No supplied TLS termination.        |
| [auth.py](../gateway/auth.py), [schemas.py](../gateway/schemas.py), [rate_limit.py](../gateway/rate_limit.py)                              | JWT/key validation, bcrypt, input policy, atomic fixed-window accounting                           | SQL owns identities; Redis owns quota windows. Availability failures fail closed with controlled responses.                                 |
| [registry.py](../gateway/registry.py), [versioning.py](../gateway/versioning.py)                                                           | Per-request SQL lookup, exact pins, canonical version writes and numeric selection                 | Database outage is 503. Disabled models are distinct from unknown models. A version row does not deploy weights.                            |
| [job_queue.py](../gateway/job_queue.py), root [queue_store.py](../queue_store.py)                                                          | Request identity, UUID, Redis admission, owner/state reads                                         | Isolated Lua transitions reserve capacity and fence attempts. Ambiguous replies remain ambiguous; they do not trigger speculative deletion. |
| [shared consumer](../workers/shared/consumer.py) and thin [OCR](../workers/doc_ocr/consumer.py)/[ASR](../workers/asr/consumer.py) adapters | Consume one worker-specific stream entry, call the model, schedule retry or publish terminal state | Durable delayed entries, starts and pending ownership live in Redis. Native calls can repeat after process failure.                         |
| Worker HTTP / gRPC servers                                                                                                                 | Direct inference, decoded-input limits and per-process model serialization                         | Unauthenticated trusted-network interfaces. HTTP, gRPC and consumer processes can each load their own model.                                |
| [shared metrics](../workers/shared/metrics.py)                                                                                             | Optional final-attempt telemetry → ClickHouse                                                      | Best effort after terminal transition; missing rows never invalidate a job result.                                                          |
| [canary_guard.py](../gateway/canary_guard.py)                                                                                              | Optional manual completion-metric evaluation                                                       | Dry run by default; guarded operator-authorized PATCH, with a final-read/PATCH race.                                                        |

```mermaid
flowchart LR
    C[Untrusted client] -->|HTTP or WebSocket| G[Gateway]
    G -->|identity and routing SQL| P[(PostgreSQL)]
    G -->|admission and owner polling| R[(Redis)]
    Q[Worker consumer] -->|group reads and conditional transitions| R
    G -->|direct HTTP or gRPC| W[Worker direct servers]
    Q --> I[Model adapter]
    W --> I
    Q -.->|best effort| H[(Optional ClickHouse)]
    O[Operator guard] -->|read metrics| H
    O -->|authorized registry update| G
```

Only the gateway authenticates external inference clients. Network reachability to Redis or a worker bypasses gateway controls. Compose binds debug ports to loopback and leaves data services unpublished; Kubernetes service boundaries do not themselves provide authentication or NetworkPolicy.

## Queued REST sequence

```mermaid
sequenceDiagram
    participant C as Client
    participant G as Gateway infer
    participant P as PostgreSQL
    participant R as Redis
    participant W as Consumer
    C->>G: multipart POST, API key, optional Idempotency-Key
    G->>P: verify_api_key / lookup_key
    G->>R: _rate_limit (key and user)
    G->>G: validate key header and bounded file bytes
    opt keyed submission
        G->>R: replay_job before new routing
        R-->>G: existing response or no binding
    end
    G->>P: exact registry.get_model or get_model_with_canary
    G->>R: enqueue_job / enqueue_idempotent → admit_job
    R-->>G: atomic acceptance, replay, conflict or refusal
    G-->>C: HTTP 200 queued metadata on acceptance
    W->>R: XREADGROUP / begin_job (reserve start)
    W->>W: _run_model in thread
    W->>R: finish_job or schedule_retry
    C->>G: GET /v1/jobs/{job_id}
    G->>R: read_job coherent owner/state snapshot
    G-->>C: queued, processing, success or failed
```

The pre-parser `UploadBodyLimit` runs before the endpoint: it bounds actual multipart body bytes and spools the bounded body. The endpoint order above begins after parsing/dependency resolution. Matching replay returns before registry selection, preserving the original model version even if current routing changes. A retry racing another admission is checked again in Lua. Queued routing uses `worker_name`, not the registry endpoint/protocol. [Queue and workers](queue-and-workers.md) describes refusal, delayed retries, expiry and cleanup.

## Direct WebSocket over HTTP

```mermaid
sequenceDiagram
    participant C as Client
    participant G as ws_infer
    participant P as PostgreSQL
    participant R as Redis quota
    participant W as Worker HTTP infer
    G-->>C: accept socket
    C->>G: first JSON frame with api_key
    G->>P: API-key lookup
    G->>R: key/account quota once
    G->>P: exact model lookup (default v1)
    G-->>C: ready
    C->>G: one complete binary file
    G->>W: route_request → shared AsyncClient multipart POST
    W->>W: bounded decode and model call in thread
    W-->>G: structured JSON
    G-->>C: result and is_final true
```

The source additionally handles legacy query credentials, timeouts and deterministic closes. Authentication occurs once; post-ready revocation affects the next connection. There is no queue reservation, retry, DLQ, idempotency binding or worker queue metric for this operation.

An authenticated connection consumes quota before exact model lookup. Unknown
versions or disabled models can therefore fail after that quota has been charged;
they do not receive a ready response or execute inference.

## Direct unary gRPC

```mermaid
sequenceDiagram
    participant G as route_request
    participant C as call_worker_grpc
    participant W as InferenceWorker.Predict
    G->>C: endpoint, model_name, payload
    C->>C: validate nonempty bytes and size
    C->>W: scoped insecure channel, InferenceRequest
    W->>W: validate, serialize model call, execute
    W-->>C: InferenceResponse result_json and latency_ms
    C->>C: decode JSON object or sanitize RpcError
    C-->>G: result dictionary
```

The contract is the tracked [inference.proto](../inference.proto), not a reconstructed substitute. Channels close after each call. Message headroom is distinct from the file-byte limit. [API](api.md) documents status mapping and limits.

## ASR single final chunk

```mermaid
sequenceDiagram
    participant C as WebSocket client
    participant G as ws_infer.execute
    participant B as stream_worker_grpc
    participant W as ASR PredictStream
    C->>G: complete audio file
    G->>B: chunks yields data, sequence 1, final true
    B->>W: InferenceChunk then done_writing
    W->>W: transcribe this complete audio chunk
    W-->>B: final InferenceResult or RPC error
    B-->>G: text and final flag
    G-->>C: partial text, confidence 0.0, is_final true
```

`partial` is a legacy field name. Confidence is a placeholder, not a measured probability. Direct ASR gRPC can receive multiple complete audio chunks subject to aggregate limits, but this is not incremental transcription. OCR implements unary only.

## Worker container process model

Each [entrypoint](../workers/asr/entrypoint.sh) supervises an HTTP process, gRPC process and consumer. An unexpected child exit terminates siblings and fails the container; termination signals stop and wait for children. Protobuf bindings are generated at image build time. Model libraries/weights precede application source in cached layers; default runtime caches belong to the non-root modelmesh user.

Serial queued inference is offloaded with `asyncio.to_thread`; heartbeats continue while it runs. HTTP keeps a model slot until native completion even after cancellation. Separate processes isolate interfaces but increase memory and allow concurrency across interfaces. Adding consumers does not imply linear speedup; see the [measured ledger](local-verification-results.md).

## Deployment and dependency outages

Compose runs gateway, both workers, PostgreSQL and Redis with named data volumes. Optional Kubernetes manifests add ClickHouse, Secrets supplied privately and a Redis single-writer PVC. Redis AOF/everysec is restart persistence with a residual acknowledged-write loss window, not HA or backup. PostgreSQL init SQL runs only on empty storage; upgrades need reviewed migrations.

Gateway lifespan creates a reusable HTTP client, connects SQL, validates policy and starts the bounded expiry loop. Shutdown cancels expiry and closes HTTP, SQL and Redis resources. SQL registry/identity outages map to controlled errors. Redis outages can prevent admission and quota accounting; retained results become available again after recovery. Worker absence does not make readiness fail: the job deadline resolves missing-worker work once a gateway or worker can maintain state. `/health` proves only the serving process; `/ready` checks SQL, Redis headroom and expiry-task state, not inference accuracy or every worker.

## Repository map and trade-offs

| Paths                                                | Role                                                                |
| ---------------------------------------------------- | ------------------------------------------------------------------- |
| `gateway/`                                           | Routes, auth, registry, schema, quota, gRPC client and manual guard |
| `queue_store.py`, `upload_limits.py`                 | Shared lifecycle Lua wrappers and pre-parser upload bounds          |
| `workers/{doc_ocr,asr}/`                             | Entrypoints, HTTP/gRPC servers, adapters and model functions        |
| `workers/shared/`                                    | Consumer and optional metrics implementation                        |
| `db/init.sql`, `migrations/`, `clickhouse/init.sql`  | Data definitions and upgrades                                       |
| `docker-compose*.yml`, `k8s/`, component Dockerfiles | Local/test and optional cluster deployment                          |
| `scripts/`, root socket clients, `load-test.yml`     | Guarded tests, fixtures, smoke and measurement tools                |
| `tests/`, `.github/workflows/tests.yml`              | Service-backed regressions and CI; real models separate             |
| `docs/evidence/`                                     | Sanitized retained observations and derived values                  |

Worker-specific Streams avoid cross-type consumption; keeping payloads outside streams avoids copying them on retry. Bounded admission replaces trimming live work. Delayed scheduling lets healthy work run while another job waits. SQL identities and registry remain separate from ephemeral high-frequency queue transitions. Best-effort telemetry avoids making completion depend on an optional store. At-least-once recovery plus terminal fencing is sufficient for the documented local scope; exactly-once inference, a second broker, automatic rollout and HA storage are not implemented.
