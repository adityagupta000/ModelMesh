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
| `WS /v1/ws/infer/{model_name}`            | API key (first frame; legacy query) | Direct inference over a WebSocket      |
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
| `version`        | ASCII canonical `v0` or `v[1-9][0-9]*`, max 32 characters (default `v1`)     |
| `protocol`       | `http` or `grpc`                       |
| `canary_percent` | 0 to 100                               |
| `endpoint`       | Exact approved HTTP(S) inference URL or gRPC host:port |

Errors: `403 {"detail": "Admin key required"}` for a non-admin key; `409 {"detail": "Model version already registered"}`; `422` for a bad version, protocol or percentage.

### `PATCH /v1/models/{model_id}` (admin)

Any of `worker_name`, `protocol`, `endpoint`, `status` (`active` or `disabled`), `supports_streaming`, `canary_percent`, `description`. `200` → `{ "status": "updated" }`. Invalid values return `422` (for example `"Input should be 'http' or 'grpc'"`). Omitted fields are unchanged. Explicit null clears description and is rejected for other fields. The merged record is locked and validated transactionally; `name` and `version` cannot be changed. An unknown or deleted ID returns `404`; malformed UUIDs return `422`.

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
3. Header validation and bounded upload read (`422`, `413`).
4. Optional retained idempotent replay, then model lookup (`404`, `503`).
5. Atomic admission. A body-envelope rejection can precede authentication/parsing.

| Status | `detail`                                                                                                                                                              |
| ------ | --------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 401    | `Missing or invalid Authorization header` or `Invalid or revoked API key`                                                                                             |
| 404    | `Unknown model` (also for an unknown `?version=`)                                                                                                                     |
| 413    | `Upload exceeds maximum allowed size` (limit `MAX_UPLOAD_BYTES`, default 10 MiB; bounded before multipart parsing, plus an exact file check)                                                    |
| 422    | Missing `file` field                                                                                                                                                  |
| 429    | `Rate limit exceeded` (`Retry-After` reflects exceeded remaining windows)                                                                                                        |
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
an unkeyed POST creates a new job; a retained matching Idempotency-Key resolves the original job as described below.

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

This is direct **whole-file inference**, independent of the REST queue. It has
no queue retry/recovery, canary selection or queued worker metrics. A persistent
connection and a protobuf stream do not establish incremental model streaming.
The optional `version` query defaults to `v1`; labels do not change model weights.

1. Connect, then send a JSON text frame `{"api_key":"<key>"}` within 5 seconds.
2. Require `{"status":"ready","model":"doc-ocr","protocol":"http"}` before uploading.
3. Send exactly one binary frame containing the entire nonempty file within 30 seconds.
4. Receive one structured final response, then the server closes normally.

HTTP and unary gRPC return `{"result":{...},"is_final":true}`. ASR with
`supports_streaming` returns `{"partial":"<text>","is_final":true,"confidence":0.0}`.
The legacy confidence field is a constant default, **not Whisper confidence**.
Silence can validly return empty text; an empty input file is invalid.

Authentication uses the same active-key lookup and atomic account/per-key quota
as REST. Each connection reaching that limiter consumes one request, including
later failures. A key revoked before lookup is rejected. Authentication occurs
once: revoking it after ready does not cancel that operation; the next connection
must authenticate again. There is no submission idempotency on this direct path.

`ALLOW_WS_QUERY_KEY=true` initially preserves `?api_key=` clients. Prefer first-frame
authentication and set it false after migrating clients. Query values may remain
in browser/proxy history despite gateway log redaction. Neither method encrypts
the connection; TLS requires a separately configured terminating layer.

| Rejection | Close code | Safe error object |
| --- | --- | --- |
| Missing, invalid or revoked credential / malformed auth | 4401 | `Authentication failed` |
| Unknown model/version | 4404 | `Unknown model` |
| Shared quota exceeded | 4429 | `Rate limit exceeded`, plus numeric `retry_after` seconds |
| Disabled model / unavailable dependency | 4503 | `Inference service unavailable` |
| File or cumulative input too large | 1009 | `Input limit exceeded` |
| Invalid/empty/nonbinary data | 1007 | `Invalid input data` |
| Idle/result wait expires | 1008 | `Inference connection timed out` |
| Unexpected worker failure / worker deadline | 1011 | `Inference failed` / `Inference timed out` |

An oversized frame can be closed by Uvicorn before the application receives it,
with transport code 1009 and no JSON error. Disconnects do not trigger another
send or close. Unary gRPC and worker HTTP use 30-second deadlines; gRPC streaming
uses 60 seconds. The gateway result wait is bounded at 65 seconds. Reference
clients allow 10 seconds for ready and 70 seconds for the final response. Client
disconnect cancels the gateway call; it does **not** prove native inference stopped.
Workers retain their execution slot until an already-started native call finishes.

```bash
export BASE=http://127.0.0.1:8000
# API_KEY is already held in your private environment; do not print it.
export API_KEY
python test_ws_client.py asr fixtures/sample_audio.wav
```

The legacy three positional arguments remain accepted during transition, but
place credentials in process arguments. `test_ws_client.html` accepts a gateway
origin and sends credentials in its first frame. Both clients require ready and
one valid final response. Neither prints a credential-bearing URI.

### Direct worker HTTP and gRPC

Worker ports are unauthenticated trusted-local debugging interfaces. They bypass
gateway quotas and must remain isolated. HTTP `/infer` accepts the existing `file`
multipart field, returns the existing model result, and rejects malformed/empty
input with 400, oversize with 413 and unexpected inference failure with a fixed
500 `Inference failed`. ASR retains its supported MIME types; octet-stream remains
accepted. Gateway HTTP routing reuses one lifespan-owned client with redirects
disabled and a 30-second timeout; HTTP/gRPC dependency errors never forward raw
details or internal endpoints.

Both workers support unary `Predict`. ASR `PredictStream` processes independent
complete encoded audio files per chunk, not fragments of one audio recording.
The aggregate byte cap applies across chunks; at most `MAX_STREAM_CHUNKS=64`
messages are accepted. Each nonempty message is processed serially, a final
message ends the RPC, and missing/empty final data is invalid. No transcribed
chunk history is retained. Failure terminates via a safe gRPC status, never a
successful error transcript: invalid input `INVALID_ARGUMENT`, limit violation
`RESOURCE_EXHAUSTED`, unexpected inference `INTERNAL`. Native RPC deadline and
cancellation statuses remain applicable. Transport message size is the file cap
plus 1 MiB for protobuf overhead; this headroom does not enlarge the file cap.
No controlled comparison here establishes gRPC as faster than REST.

### Upload and decoded-input policy

`MAX_UPLOAD_BYTES=10485760` is the exact file cap on gateway and worker uploads,
unary gRPC, and aggregate ASR chunks. HTTP multipart bodies have a separate cap
of file limit plus 65,536 bytes. Extra form fields count toward that envelope.
The ASGI guard rejects oversized Content-Length before multipart parsing, counts
actual streamed bytes even without Content-Length, spools at most 64 KiB in RAM,
and closes its temporary buffer on rejection/disconnect. Multipart parser cleanup
and explicit UploadFile closes protect temporary parts; parser errors cannot
replace a body-size rejection. A valid file exactly at the cap remains accepted.

OCR checks Pillow header dimensions before OpenCV decoding and rechecks decoded
shape against `MAX_IMAGE_PIXELS=16000000`. ASR rejects empty/truncated data and
uses local-file ffprobe with a 10-second timeout to enforce
`MAX_AUDIO_SECONDS=300` before Whisper. Unknown duration triggers bounded mono
16 kHz PCM decoding through limit plus one sample; excess is rejected, never
silently truncated. Write, validation and model failures remove temporary audio
files. These positive demo policy values are input limits, not measured safe
capacity. HTTP inference is offloaded with one native model call per process;
health stays responsive while that model call is busy. HTTP, gRPC and queue remain
separate processes and may each hold a model copy; these changes do not remove
that memory cost.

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

## Direct-path verification snapshot

On the isolated local PostgreSQL 16.16 / Redis 7.4.12 stack with Python 3.11.18,
the complete suite passed 371 tests in 74.96 seconds and the focused direct,
authentication, quota, queue, recovery and idempotency modules passed 299 tests
in 67.72 seconds, with zero failures/skips or pytest warnings. Run
`bash scripts/test_stack.sh prepare`, then `source scripts/test_stack.sh env`
in a subshell and `python -m pytest -q`; run the seven direct modules listed in
the test directory separately for focused diagnosis. The 6 MiB unary regression
uses real gRPC transport and a controlled payload-size service, not real ASR of
that large file. Deadline/concurrency tests use event-controlled model substitutes.

Separate real model checks used the generated 13,308-byte HELLO JPEG and
64,044-byte two-second silence WAV. Worker HTTP and unary gRPC succeeded for both;
valid inputs padded to exactly 10,485,760 bytes succeeded over worker HTTP.
Gateway WebSockets succeeded for both models through both HTTP and gRPC backends.
The HTML script ran against real WebSockets with a minimal DOM/FileReader adapter;
visual browser layout was not exercised. Real ASR returned empty text for silence.
Two independent ASR chunks produced two replies with final flags false/true.
Temporary-file inventories were unchanged afterward. Real ffprobe/FFmpeg accepted
a two-second fixture at a two-second configured cap and rejected it at 1.9999375
seconds, including a metadata-hidden fallback trial. Real Pillow/OpenCV accepted
16,000,000 pixels and rejected 16,004,000; model execution was substituted for
these large uniform-image boundary cases.

Two final complete real smoke runs passed in 20.36/14.12 seconds; intentional
interruption after privileged mutation passed cleanup/restoration acceptance in
14.43 seconds. Model rows, temporary accounts/keys, test sentinels and resource
identities were checked before/after. An oversized socket frame actually closed
at the transport with 1009 and no JSON error. Missing authentication actually
closed with 4401 after 5.005 seconds. These are single local correctness/smoke
observations, not transport benchmarks, accuracy results or capacity guarantees.


Registry destinations must be explicitly approved through `MODEL_MESH_WORKER_ENDPOINTS`; add the custom worker in the registration example before using it. Defaults match the internal HTTP inference paths and gRPC port 50051 of both built-in services. Credentials, fragments, queries and incompatible protocol/endpoint combinations are rejected. Registration records metadata; it does not deploy weights or consumers. Database failures return sanitized 503 responses. See [Registry and canary](registry-and-canary.md) for legacy aliases, exact pins, disabled-only models, idempotent replay and the manual guard.
