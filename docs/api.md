# API

The gateway's HTTP and WebSocket contract. Historical examples were captured from a running gateway; the queue admission/deadline examples below describe the current contract and are exercised by Redis-backed HTTP integration tests. Identifiers are shortened (`…`) and tokens truncated; nothing else is edited. FastAPI also serves interactive documentation at `/docs`, `/redoc` and `/openapi.json`, **without authentication**.

| Endpoint                                  | Auth            | Purpose                                |
| ----------------------------------------- | --------------- | -------------------------------------- |
| `POST /v1/auth/register`                  | none            | Create a user                          |
| `POST /v1/auth/login`                     | none            | Get a JWT                              |
| `POST /v1/auth/api-keys`                  | JWT             | Create an API key                      |
| `GET /v1/auth/api-keys` | JWT | List owned key metadata |
| `DELETE /v1/auth/api-keys/{key_id}` | JWT | Revoke an owned non-admin key |
| `GET /v1/models`, `GET /v1/models/{name}` | **none**        | List or read models (internals hidden) |
| `POST /v1/models`                         | admin API key   | Register a model version               |
| `PATCH /v1/models/{model_id}`             | admin API key   | Update a model version                 |
| `DELETE /v1/models/{model_id}`            | admin API key   | Disable a model version                |
| `POST /v1/infer/{model_name}`             | API key         | Submit an asynchronous job             |
| `GET /v1/jobs/{job_id}`                   | API key         | Poll a job                             |
| `WS /v1/ws/infer/{model_name}`            | API key (query) | Direct inference over a WebSocket      |
| `GET /health`, `GET /ready`               | none            | Liveness and readiness                 |

## Conventions

- Base URL `http://localhost:8000`. There is no TLS, no CORS handling (a browser preflight returns `405`), and no `/metrics` endpoint.
- Request and response bodies are JSON, except inference uploads, which are `multipart/form-data` with one field named `file`.
- Errors use FastAPI's shape: `{ "detail": "<message>" }`, or for validation errors (`422`) `{ "detail": [ { "type", "loc", "msg", … } ] }`.
- **Two credentials:**
  - A **JWT** (24 hours, HS256) from `/v1/auth/login`. It protects creation, listing and self-revocation under `/v1/auth/api-keys`.
  - An **API key** (random, shown once) sent as `Authorization: Bearer <key>`. It is accepted by everything else. Admin routes need a key with `is_admin = true`, which can only be set in the database ([Data stores](data-stores.md#making-a-key-an-administrator)).
- The app sets no security headers (no `nosniff`, framing, CSP or HSTS).

## Authentication

### `POST /v1/auth/register`

```json
{ "email": "user@example.com", "password": "at-least-8-chars" }
```

`200` → `{ "message": "User registered" }`. A duplicate email returns `400 {"detail": "Email already registered"}`. A password under 8 characters returns `422` (`"String should have at least 8 characters"`). New passwords must also fit within 72 UTF-8 bytes. These bounds apply only to registration; existing short passwords still work for login. Registration uses an immediate-peer fixed-window limit (demo default 10/minute); no email verification is provided.

### `POST /v1/auth/login`

Same body. `200` → `{ "access_token": "eyJhbGciOiJI…", "token_type": "bearer" }`. Wrong credentials: `401 {"detail": "Invalid credentials"}`. Login has an independent immediate-peer fixed-window limit (demo default 30/minute).

### `POST /v1/auth/api-keys`

Send `Authorization: Bearer <JWT>` and optionally `{ "rate_limit_per_min": 100 }` (default 60, allowed 1 to 1000).

`200` → `{ "key": "iMhjy9…", "rate_limit_per_min": 100 }`. **The raw key is returned once**; only its SHA-256 is stored. A value outside 1 to 1000 returns `422` (`"Input should be less than or equal to 1000"`). A missing or invalid token returns `401 {"detail": "Missing or invalid Authorization header"}`.

The tunable demo default allows 5 active keys per user; an atomic count under a user-row lock returns 409 when full. Revoked keys do not consume a slot. Existing over-cap users retain their keys but cannot add more until below the configured cap. A signed JWT for a missing user returns 401.

## Models

### `GET /v1/models` and `GET /v1/models/{name}?version=v1`

No authentication. The response **omits** `worker_name` and `endpoint` (the internal routing) but includes the model `id` and `canary_percent`. `GET /v1/models/{name}` defaults to `version=v1`.

```json
{
  "id": "…",
  "name": "asr",
  "version": "v1",
  "protocol": "http",
  "status": "active",
  "supports_streaming": true,
  "canary_percent": 0,
  "description": "Whisper-tiny speech-to-text"
}
```

Unknown: `404 {"detail": "Unknown model"}`. Disabled models are still listed, with `"status": "disabled"`; deleted models are not.

### `POST /v1/models` (admin)

```json
{
  "name": "doc-ocr",
  "version": "v2",
  "worker_name": "doc-ocr-worker-v2",
  "protocol": "http",
  "endpoint": "http://doc-ocr-worker-v2:8001/infer",
  "supports_streaming": false,
  "canary_percent": 0,
  "description": "candidate"
}
```

`200` → `{ "id": "…", "status": "registered" }`.

| Field            | Rule                                   |
| ---------------- | -------------------------------------- |
| `version`        | Must match `^v\d+$` (default `v1`)     |
| `protocol`       | `http` or `grpc`                       |
| `canary_percent` | 0 to 100                               |
| `endpoint`       | Any string; **not validated as a URL** |

Errors: `403 {"detail": "Admin key required"}` for a non-admin key; `409 {"detail": "Model doc-ocr:v2 already registered"}`; `422` for a bad version, protocol or percentage.

### `PATCH /v1/models/{model_id}` (admin)

Any of `worker_name`, `protocol`, `endpoint`, `status` (`active` or `disabled`), `supports_streaming`, `canary_percent`, `description`. `200` → `{ "status": "updated" }`. Invalid values return `422` (for example `"Input should be 'http' or 'grpc'"`). Null values are ignored, so a description cannot be cleared; `name` and `version` cannot be changed. An unknown ID returns `404`.

### `DELETE /v1/models/{model_id}` (admin)

Soft delete: sets `status` to `disabled` and returns `{ "status": "disabled" }`. The row stays readable. New requests get `503 {"detail": "Model is currently disabled"}`.

How a version is chosen when none is given is described in [Registry and canary](registry-and-canary.md#how-a-model-version-is-chosen-rest).

## Inference (asynchronous)

### `POST /v1/infer/{model_name}?version=v2`

`multipart/form-data`, field `file`. Requires an API key.

```http
POST /v1/infer/doc-ocr
Authorization: Bearer <api key>
```

`200`:

```json
{
  "job_id": "a583a59d-…",
  "status": "queued",
  "model": "doc-ocr",
  "version": "v1"
}
```

Order of checks (this matters for which error you see and what counts against your limit):

1. API key (`401`).
2. **Rate limit** (`429`). This is counted even if the request fails a later check.
3. Model lookup (`404`, `503`).
4. Upload read and size check (`413`).
5. Enqueue.

| Status | `detail`                                                                                                                                                              |
| ------ | --------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 401    | `Missing or invalid Authorization header` or `Invalid or revoked API key`                                                                                             |
| 404    | `Unknown model` (also for an unknown `?version=`)                                                                                                                     |
| 413    | `Upload exceeds maximum allowed size` (limit `MAX_UPLOAD_BYTES`, default 10 MiB; checked after the body is parsed)                                                    |
| 422    | Missing `file` field                                                                                                                                                  |
| 429    | `Rate limit exceeded` (no `Retry-After` or rate-limit headers)                                                                                                        |
| 503 | `Model is currently disabled`, definite queue refusal/unavailability, or an explicitly unknown acceptance outcome (see below) |
| 500 | Unexpected programming failures; anticipated Redis quota/admission/read failures are sanitized 503s |

Only committed acceptance returns the successful JSON above. A definite capacity
refusal returns HTTP 503 with `Retry-After: 1`, for example:

```json
{"detail": "Queue capacity reached; try again later"}
```

Memory risk uses `Queue temporarily unavailable: insufficient safe capacity`;
Redis availability/quota-write failure uses `Queue service unavailable`. A lost
admission reply instead returns `Job acceptance could not be confirmed; do not
assume rejection`, without Retry-After. Do not automatically resend that request:
a new POST has a new job ID and no replay/idempotency guarantee.

Pinning a version with `?version=` bypasses the canary split.

### `GET /v1/jobs/{job_id}`

Requires an API key belonging to the **same user** that created the job.

```json
{
  "job_id": "a583a59d-…",
  "status": "queued",
  "model_name": "doc-ocr",
  "model_version": "v1"
}
```

Later responses: `{ "job_id", "status": "processing" }` while a worker holds the job (only the initial `queued` record carries the model name and version), then `{ "job_id", "status": "success", "result": { … } }` or `{ "job_id", "status": "failed", "error": "…" }`. Result shapes per model are in [Queue and workers](queue-and-workers.md#the-workers).

A missing job, an expired job and **another user's job all return the same** `404 {"detail": "Job not found or expired"}`. Active metadata remains until resolved. The default completion deadline is 3,600 seconds from admission; overdue or missing-worker jobs become failed with `Job deadline exceeded`, rather than disappearing. The final owner and state share 7,200-second retention from publication. Payloads are deleted at terminal cleanup, including when their raw TTL already elapsed. Legacy retained results remain readable with their original owner requirement; legacy owner expiry is not extended.

## WebSocket: `/v1/ws/infer/{model_name}`

Query parameters: `api_key` (required) and `version` (optional; **defaults to `v1`**, never uses the canary).

The server accepts the connection first, then validates. Flow:

1. Server sends `{ "status": "ready", "model": "doc-ocr", "protocol": "http" }`.
2. Client sends **one binary message** containing the whole file.
3. Server replies, then closes:

| Path                                   | Reply                                                                            |
| -------------------------------------- | -------------------------------------------------------------------------------- |
| HTTP worker, or gRPC without streaming | `{ "result": { … }, "is_final": true }`                                          |
| gRPC with `supports_streaming`         | One or more `{ "partial": "<text>", "is_final": <bool>, "confidence": <float> }` |

Rejections, each sent as `{ "error": "<message>" }` followed by a close (all verified):

| Case                             | Message                           | Close code          |
| -------------------------------- | --------------------------------- | ------------------- |
| No `api_key`                     | `Missing api_key query parameter` | 4401                |
| Bad or revoked key               | `Invalid API key`                 | 4401                |
| Unknown model or version         | `Unknown model`                   | 4404                |
| Model disabled                   | `Model is currently disabled`     | 4503                |
| Rate limited                     | `429: Rate limit exceeded`        | 1000 (normal close) |
| Message above `MAX_UPLOAD_BYTES` | none                              | 1009                |

Notes:

- **Credentials travel in the URL.** The gateway redacts `api_key=` in its own access logs, but proxies and browsers may not.
- Unexpected errors return the fixed `{ "error": "Inference service unavailable" }`, without endpoint or exception details.
- The WebSocket path is **not queued, not retried, not metered and does not use the canary.**
- "Streaming" means the gRPC `PredictStream` call with a single final chunk; see [Queue and workers](queue-and-workers.md#grpc-servers).
- A reference client is `test_ws_client.py` (`python test_ws_client.py <api_key> <model> <file>`); it exits non-zero on any error or timeout. `test_ws_client.html` is a browser version.

## Health

- `GET /health` → `200 {"status": "ok"}` always; it checks nothing.
- `GET /ready` → `200 {"status": "ready"}` after bounded Postgres/Redis connectivity and measured write-headroom checks. Failure is 503 with `Not ready: Postgres unavailable` or `Not ready: Redis capacity unavailable`. A saturated job-count boundary stays ready so polling remains available. Missing workers are handled by deadlines, not this probe.

## Rate limiting

Per API key, a **fixed 60-second window** that starts at the key's first request and is not extended by later ones. The counter increments atomically (`SET … NX EX 60` then `INCR`, in one transaction). Exceeding `rate_limit_per_min` returns `429`. Notes:

- Rate-limited, unknown-model and oversize requests all still count.
- A burst at the end of one window and the start of the next can reach twice the limit.
- A 429 sends `Retry-After` from the longest exceeded remaining window, rounded up to at least one second; no `X-RateLimit-*` headers are sent.
- Anticipated Redis quota-write failures return sanitized 503 with Retry-After; there is no fail-open. This is availability/backpressure, not a quota 429.
- Registration and login use independent immediate-peer counters; inference adds an account-wide counter across keys and REST/WebSocket transports.

## Limits

| Limit                                             | Value                                                   |
| ------------------------------------------------- | ------------------------------------------------------- |
| Upload size (REST and WebSocket)                  | `MAX_UPLOAD_BYTES`, default 10,485,760                  |
| `rate_limit_per_min`                              | 1 to 1000 per key                                       |
| Password length                                   | at least 8 characters, at most 72 UTF-8 bytes (new registrations) |
| JWT lifetime                                      | 24 hours                                                |
| Job state lifetime | Active deadline defaults to 3,600 s; terminal owner/state retained together for 7,200 s from publication |
| Active queue capacity | Default 10,000 across worker streams, plus atomic payload-byte and measured memory safeguards |
| gRPC call timeout                                 | 30 s (`Predict`), 60 s (`PredictStream`)                |
| HTTP call from gateway to worker (WebSocket path) | 30 s                                                    |

## Quirks worth knowing

- `GET /v1/models/{name}` and `PATCH/DELETE /v1/models/{model_id}` share a path shape. A model **ID** passed to `GET` is treated as a name and returns `404`.
- `GET /v1/models` is public and shows `canary_percent` and model IDs.
- An unauthenticated caller can reach `/docs`, `/openapi.json` and register accounts.

Queue key layout, retry/deadline semantics and coordinated cutover/rollback are in [Queue and workers](queue-and-workers.md). A stale completion cannot replace the first terminal result. Gateway expiry emits no worker metric; telemetry remains best effort.

## Retrying a REST submission

`POST /v1/infer/{model_name}` accepts an optional `Idempotency-Key` header.
Supply exactly one value containing 1–128 visible ASCII characters (bytes
0x21–0x7e). Empty values, whitespace, non-ASCII and duplicate header fields
return 422. The key is case-sensitive. Authentication and the normal API-key
request limit apply to every attempt; a 429 can delay a replay.

The binding belongs to the authenticated user, so different API keys for that
user can replay it. Other users have independent bindings and cannot read the
original user's job. Storage contains a SHA-256 key digest. The request
fingerprint canonically encodes the model name, explicit requested version
(or a distinct unpinned marker), and SHA-256 of the exact uploaded bytes.
Filename and multipart boundaries are ignored. A changed model, pin or byte
sequence with the same retained key returns 409.

An identical replay returns HTTP 200 and the original queued response,
including its job ID, model and selected version, even if that job is already
processing, successful or failed. Poll the original ID for its current state.
Replay does not reserve another slot, copy the payload, enqueue another entry
or reroll a canary. It can succeed when new work is refused for capacity or
the model has since been disabled. Upload size validation still applies.
A request without the header continues to create a fresh job for each POST.

Keep the original key, bytes, model and requested pin until the submission is
resolved. If the HTTP response is lost or acceptance is ambiguous, retry that
same request with the same key after service recovery. A definite admission
refusal creates no binding. Bindings persist while jobs are active and expire
with terminal retention, 7,200 seconds after terminal publication. Once the
binding expires, the same key can create new work. Avoid changing keys merely
because a response was interrupted. This protects submission; model execution
may still repeat after crashes.


## Account policy and key rotation

These are configurable positive integer **demo policy defaults**, rather than
universal security recommendations: `MAX_ACTIVE_KEYS_PER_USER=5`,
`USER_INFER_RPM=1000`, `REGISTER_RPM=10`, `LOGIN_RPM=30`. Invalid settings fail
startup. Inference retains the key's 1�1,000/minute limit and also charges its
owner in the same atomic Redis operation. Every submission attempt reaching
the limiter counts, including idempotent replays and later refusals. Job polling
does not consume the submission bucket. Creating more keys cannot increase the
owner's configured inference quota.

All windows are 60 seconds from first use. Existing expirations are preserved;
a missing expiry is repaired. A 429 includes `Retry-After`, rounded up from the
maximum remaining expiry among exceeded limits, with a minimum of one second.
Auth operations use separate immediate-peer scopes and ignore arbitrary
forwarded headers; the supplied Compose/Kubernetes gateway command disables
proxy-header rewriting. A reverse proxy may group its clients into one peer.
Anticipated Redis failures fail closed with a generic 503; auth database outages
also return a generic 503. WebSocket limiter failures send a sanitized error
frame; final WebSocket close-code policy is outside this change.

`GET /v1/auth/api-keys` requires a JWT and returns only that owner's key IDs,
creation dates (possibly null for legacy rows), per-key rates and revoked flags.
It returns no key hash or raw key. `DELETE /v1/auth/api-keys/{key_id}` with the
owner's JWT revokes a non-admin key and returns `200 {"status":"revoked"}`.
Repeating it is safe. Foreign, absent, malformed or admin key IDs return the
same 404. These endpoints neither grant nor revoke admin privileges.

To rotate a key, create and securely store its replacement, update clients,
then revoke the old non-admin key by ID. If all slots are occupied, revoke an
unused key first; revocation takes effect on the next lookup. The raw key is
shown only at creation. JWT signing-secret rotation invalidates existing JWTs
but does not revoke API keys.
