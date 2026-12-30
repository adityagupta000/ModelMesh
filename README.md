# ModelMesh

ModelMesh separates accepting inference requests from running CPU models. A FastAPI gateway authenticates clients, resolves a PostgreSQL model registry and either admits a bounded asynchronous Redis job or calls a worker directly for a WebSocket request. The supplied adapters run EasyOCR (`doc-ocr`) and Whisper `tiny` (`asr`).

This is a local development implementation. Read [Security](docs/security.md) before exposing services and [Status and limitations](docs/status-and-limitations.md) before relying on its guarantees. Registering a version changes routing metadata; it does not install a model or deploy weights.

## Capabilities

- **Queued REST:** `POST /v1/infer/{model_name}` returns HTTP 200 with a job ID. Poll `GET /v1/jobs/{job_id}` using a key belonging to the same user. Atomic admission reserves job and payload capacity; overload and dependency failures have controlled error contracts.
- **Client retries:** optional user-scoped `Idempotency-Key` bindings replay matching accepted requests and reject conflicting requests. Replay still passes authentication and quota checks.
- **Workers:** a stream and consumer group per worker type, delayed retries, heartbeat-based ownership, bounded inference starts, crash recovery and protected terminal results. Terminal cleanup removes payloads and releases reservations.
- **Direct WebSocket:** first-frame API-key authentication, one complete binary file and one final response. The registry selects HTTP or gRPC transport. Legacy query-key authentication remains configurable. This path does not use the queue or its recovery mechanisms.
- **Routing:** explicit REST version pins bypass canary selection. Unpinned REST uses the lowest and highest active numeric versions as stable and canary; middle versions receive no unpinned traffic. WebSocket and model-detail reads default to `v1`.
- **Accounts:** bcrypt passwords, JWT-managed API keys stored as hashes, owner isolation, key listing/revocation, account and per-key quotas, authentication throttles and administrative registry writes.
- **Operations:** reusable Compose images, an optional local Kubernetes deployment with persistent Redis storage, isolated dependency tests and real-model smoke tooling. ClickHouse telemetry is optional and best effort; the canary guard requires operator action to apply changes.

Implementation entrypoints: [gateway](gateway/main.py), [queue lifecycle](queue_store.py), [shared consumer](workers/shared/consumer.py), [authentication](gateway/auth.py), [registry](gateway/registry.py) and [protocol](inference.proto).

## Architecture

```mermaid
flowchart LR
    C[Client] -->|REST or WebSocket| G[FastAPI gateway]
    G -->|accounts and registry| P[(PostgreSQL)]
    G -->|atomic job admission and polling| R[(Redis)]
    O[OCR consumer] -->|read group and publish terminal state| R
    A[ASR consumer] -->|read group and publish terminal state| R
    G -->|direct HTTP or gRPC| D[Worker direct servers]
    O -.->|best effort| M[(Optional ClickHouse)]
    A -.->|best effort| M
```

The workers expose separate HTTP, gRPC and consumer processes, potentially with separate model copies. PostgreSQL owns identities and model configuration; Redis owns jobs, payloads, reservations, retries, replay bindings and quota windows. See [Architecture](docs/architecture.md), [Data stores](docs/data-stores.md) and [Queue and workers](docs/queue-and-workers.md).

## Start locally

Clone the repository and enter its root. Follow [Getting started](docs/getting-started.md#run-with-docker-compose) to generate a private `.env` with the required signing secret and database password before running:

```bash
docker compose config --quiet
docker compose build gateway doc-ocr-worker asr-worker
docker compose up -d --no-build --wait
curl --fail --silent http://127.0.0.1:8000/ready
```

A fresh builder downloads dependencies and default weights. Existing installations reuse compatible images, caches and volumes; rebuild only changed services. Existing PostgreSQL volumes require their current password. Follow the existing-volume migration and Redis transition instructions before changing their configuration. Local gateway and worker debug ports bind to loopback; direct worker ports have no authentication.

Create fixtures and obtain a private API key using [the first-request instructions](docs/getting-started.md#your-first-requests). With `API_KEY` in your shell environment and a document fixture available:

```bash
BASE=http://127.0.0.1:8000
JOB=$(curl --fail --silent "$BASE/v1/infer/doc-ocr?version=v1" \
  -H "Authorization: Bearer $API_KEY" \
  -H 'Idempotency-Key: first-document' \
  -F 'file=@fixtures/sample_document.jpg' | jq -er .job_id)
curl --fail --silent "$BASE/v1/jobs/$JOB" \
  -H "Authorization: Bearer $API_KEY" | jq
```

Schematic acceptance response: `{"job_id":"<uuid>","status":"queued","model":"doc-ocr","version":"v1"}`. Poll until `success` or `failed`; acceptance is not completion. The same job endpoint returns status and the terminal result or error. Use a new idempotency key for a different request. An ambiguous submission failure does not prove rejection; retry the same request with the same key. Full schemas, error contracts and transport examples are in [API](docs/api.md).

Stop while retaining data with `docker compose stop`. Optional minikube installation, Secret prerequisites, image loading and storage procedures are in [Getting started](docs/getting-started.md) and [Operations](docs/operations.md).

## Verify

Use Python with the pinned [test dependencies](tests/requirements.txt), Bash and Docker. Ordinary pytest uses real isolated PostgreSQL and Redis, with model execution substituted:

```bash
(
  set -e
  bash scripts/test_stack.sh prepare
  source scripts/test_stack.sh env
  python -m pip check
  python -m pytest --collect-only -q
  python -m pytest -q
)
```

The helper starts dependency services without application image builds. [Testing](docs/testing.md#running-the-tests) covers the persistent virtual environment, target guards, repeat runs and separate real OCR/ASR smoke tests. [The CI workflow](.github/workflows/tests.yml) defines push and PR checks; a workflow definition alone does not establish a passing run.

[Local verification results](docs/local-verification-results.md) is the measured-results ledger. It links the sanitized [environment](docs/evidence/environment.json), [request observations](docs/evidence/requests.jsonl) and [derived summary](docs/evidence/summary.json). Historical synthetic queue trials and current real-model observations have different workloads and measurement boundaries. Tiny CPU fixtures, polling estimates and small samples do not establish production capacity, model accuracy or robust tail latency.

## Guarantees and limits

Admission is bounded, processing can repeat after failures, and terminal-state fencing does not guarantee exactly-once model execution. Redis AOF with periodic fsync and persistent storage can still lose recent acknowledged writes; this deployment is not highly available. Native inference can outlive cancellation. Readiness checks dependencies and Redis headroom, not successful inference on every worker. Telemetry can be lost independently of job completion.

There is no incremental transcription, automatic rollout promotion, TLS termination, autoscaling or Prometheus endpoint in the supplied application. Open registration, unauthenticated direct worker interfaces and trusted-network assumptions require deployment controls beyond the local examples. See [Security](docs/security.md) and [Status and limitations](docs/status-and-limitations.md).

## Documentation

| Guide                                                            | Purpose                                                                     |
| ---------------------------------------------------------------- | --------------------------------------------------------------------------- |
| [Getting started](docs/getting-started.md)                       | Private configuration, Compose, first requests, smoke and optional minikube |
| [Architecture](docs/architecture.md)                             | Process boundaries, imports and queued/direct flows                         |
| [API](docs/api.md)                                               | REST routes, WebSocket messages and gRPC contracts                          |
| [Data stores](docs/data-stores.md)                               | SQL schema, Redis structures and optional ClickHouse                        |
| [Queue and workers](docs/queue-and-workers.md)                   | Admission, state transitions, retries and crash recovery                    |
| [Registry and canary](docs/registry-and-canary.md)               | Version selection and manual guard decisions                                |
| [Security](docs/security.md)                                     | Enforced controls, trust boundaries and remaining exposure                  |
| [Operations](docs/operations.md)                                 | Configuration, diagnostics, persistence, backup and rollback                |
| [Testing](docs/testing.md)                                       | Test families, real versus substituted dependencies and reproduction        |
| [Local verification results](docs/local-verification-results.md) | Authoritative measured-results ledger and derivations                       |
| [Status and limitations](docs/status-and-limitations.md)         | Audit reconciliation and unverified behavior                                |
