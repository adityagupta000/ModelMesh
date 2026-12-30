# Security

What protects the system today, what does not, and what an operator must add before exposing it. This is a source review plus runtime checks against a real gateway, Postgres and Redis. It is **not** a penetration test, and nothing here has had external review. The project's own README says it is a development implementation and not production-ready; this document agrees and explains why.

## What is being protected

Users upload **documents and audio**, which may be sensitive, and get extracted text back. The system also holds credentials (password hashes, API-key hashes, a JWT signing secret) and an internal network of unauthenticated workers.

```mermaid
flowchart LR
    C["Client<br/>(untrusted)"] -->|"plain HTTP and WebSocket,<br/>no TLS"| G["Gateway<br/>auth, limits, registry"]
    G -->|"SQL"| P[("Postgres<br/>users, key hashes, registry")]
    G -->|"payloads, results, limits"| R[("Redis<br/>no password")]
    R --> W["Workers<br/>no authentication"]
    G -.->|"WebSocket path:<br/>direct call, plaintext"| W
    W -.->|"best effort"| CH[("ClickHouse<br/>dev user setup")]
```

Everything to the right of the gateway trusts the network it sits on. There is no authentication, encryption or network policy between internal components.

## Controls that exist

| Area                 | Control                                                                                                                                        | Where                     |
| -------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------- |
| Passwords            | bcrypt in bounded worker threads; new accounts need at least 8 characters and at most 72 UTF-8 bytes                                                                                         | `auth.py`, `schemas.py`   |
| API keys             | 256-bit random keys; only a SHA-256 hash is stored; a revoked flag is honoured on lookup                                                       | `auth.py`                 |
| Admin                | Registry writes need `is_admin`; admin cannot be granted through the API                                                                       | `auth.py`                 |
| Job privacy          | A job is visible only to the user who created it; a foreign job returns the same `404` as a missing one                                        | `job_queue.py` (verified) |
| Rate limiting        | Atomic fixed-window per-key and per-account counters in Redis                                                                                                                | `rate_limit.py`           |
| Upload size          | Exact 10 MiB file cap, pre-parser multipart envelope, pixel/audio policies and gRPC aggregate bounds; server frame cap                                                  | `main.py`, Dockerfile     |
| Registry input       | `version` pattern, `protocol` and `status` literals, `canary_percent` range, enforced by Pydantic and by database CHECK constraints            | `schemas.py`, `init.sql`  |
| SQL                  | Named parameters throughout; the one dynamic `UPDATE` builds its column list from a fixed allow-list                                           | `registry.py`             |
| Public model listing | `endpoint` and `worker_name` are not returned                                                                                                  | `main.py` (verified)      |
| Logging              | `api_key=` query values are redacted in the server's access and error logs                                                                     | `main.py`                 |
| Secrets in config    | Database URL and JWT secret come from environment or Kubernetes Secrets; startup rejects missing, placeholder or shorter-than-32-byte JWT secrets and requires DATABASE_URL              | `auth.py`, manifests      |
| Network exposure     | Compose gateway/worker mappings bind to 127.0.0.1; Postgres/Redis are unpublished except isolated loopback test ports; Kubernetes uses ClusterIP for everything except the gateway NodePort | Compose, `k8s/`           |
| Revoked keys         | Rejected on the WebSocket path too (it shares the same lookup)                                                                                 | `main.py`                 |

## Gaps

Every item was confirmed by reading the code; those marked **verified** were also reproduced.

### Transport and exposure

- **No TLS anywhere**, including gRPC, which uses insecure channels. Credentials, uploads and results cross the network in clear text. No Ingress or TLS termination exists in the manifests.
- **Worker endpoints have no authentication.** In Compose, ports 8001, 8002, 50051 and 50052 bind to **127.0.0.1 for local debugging**. Local clients can still bypass the gateway's auth and rate limit. In Kubernetes they are cluster-internal.
- **Redis has no password**, and the Kubernetes Redis has no NetworkPolicy in front of it. Anything that can reach it can read uploaded payloads and results.
- `/docs`, `/redoc` and `/openapi.json` are served without authentication (**verified**). The app sets no security headers and no CORS policy.

### Authentication and abuse

- **Open registration.** Anyone can create an account and API keys. Registration and login have independent immediate-peer 60-second counters, with tunable demo defaults of 10 and 30 attempts. Bcrypt work uses bounded worker threads. Multiple independent accounts remain a limitation.
- **Account and key limits are separate.** A user chooses a 1–1,000 per-key rate, while all keys share `USER_INFER_RPM` (demo default 1,000). Active key creation is serialized per user and capped by `MAX_ACTIVE_KEYS_PER_USER` (demo default 5).
- **Owner key management.** JWT-protected listing omits hashes and secrets; self-revocation applies only to the owner's non-admin keys. Ordinary endpoints cannot grant or revoke admin. Over-cap legacy users retain existing keys.
- **Protect the signing secret.** Startup rejects missing, blank, known placeholder and shorter-than-32-UTF-8-byte values. Compose also requires an explicit URL-safe PostgreSQL password, shared with the gateway connection URL. Keep generated values in private files; rotating JWT_SECRET invalidates existing JWTs, while changing an environment variable does not rotate an initialized PostgreSQL role.
- **Prefer first-frame WebSocket authentication.** Send `{"api_key":"<key>"}` within 5 seconds, before ready. Legacy query credentials remain enabled by `ALLOW_WS_QUERY_KEY=true`; gateway redaction cannot protect browser/proxy history. Disable the option after client migration. No credentials are returned in ready or printed in client connection status.
- **The WebSocket is accepted before authentication.** Unauthenticated clients can hold a connection open briefly before being closed with 4401.
- An admin can set a model's `endpoint` to **any string**. The gateway will POST user uploads to it on the WebSocket path. Admin keys are therefore powerful; treat them like root credentials. (The Phase 11 report records a local admin credential that was accidentally exposed and rotated; the guard script takes the admin key from the environment, not the command line, for this reason.)

### Information disclosure

- **Direct errors are sanitized.** HTTP/gRPC worker failures map to controlled errors without raw exception details, internal URLs or paths. ASR streaming failures terminate the RPC instead of becoming successful transcript text. The generic gateway socket error was already sanitized before this phase; worker gRPC and client handling still required correction.
- **`GET /v1/models` is public** and shows model IDs, versions, status and `canary_percent`.
- Worker `/health` is unauthenticated and uninformative by design.

### Data handling

- **Uploads are retained after processing.** The payload stays in Redis for an hour even after the job succeeds (**verified**); results and ownership for two hours; both are lost on a Redis restart in Kubernetes. There is no per-job delete endpoint and no encryption at rest.
- Results contain the extracted text or transcript, which may be personal data.
- The gateway and both workers guard upload routes before multipart parsing: actual body bytes are capped at `MAX_UPLOAD_BYTES + 65536`, including unknown-length transfers and extra form fields. File reads remain separately capped at the exact default 10 MiB plus one detection byte. The guard uses a bounded spool and closes it on all exits; an edge limit remains useful for connection-level abuse.
- Memory exhaustion: with the Kubernetes Redis limit (200 MB, no eviction), a single client sending maximum-size uploads makes the **16th request fail with HTTP 500** (**verified**), and `/ready` keeps returning 200. See [Data stores](data-stores.md).
- OCR inspects image headers using Pillow (runtime pin 13.0.0), caps pixels at the configurable demo default 16,000,000 and rechecks decoded shape. ASR uses bounded local-file ffprobe before Whisper with a configurable 300-second demo cap; missing duration requires bounded decode through one extra sample, rejecting excess rather than truncating. Temporary audio files are removed after write/decode/model failures. These policies do not establish safe capacity for every encoded input.

### Deployment hygiene

- **Keep deployment credentials private.** `.env` variants and the local Kubernetes Secret paths are ignored; `.env.example` contains no usable credentials. Previously tracked Secret material is removed from the current tree; operators must rotate any historically deployed values through a planned procedure. In namespace `modelmesh`, provision `db-secret` keys `url` and `postgres-password`, and `jwt-secret` key `secret`, from private files as shown in [Getting started](getting-started.md#run-on-kubernetes-minikube). No live cluster Secret is removed by this change.
- Application images run as UID 10001. They still lack a read-only filesystem and network policy; this is not comprehensive container hardening. Data-service images have their own user configuration.
- ClickHouse runs with `CLICKHOUSE_SKIP_USER_SETUP=1` in development (no default-user password).
- No dependency or image scanning, and no CI pipeline.
- A model-registry write by anyone with an admin key takes effect on the next request with no audit trail.

## What an operator must add before real use

1. **TLS** in front of the gateway (Ingress or a reverse proxy), and an internal mesh or at least a NetworkPolicy so only the gateway reaches workers, Redis and Postgres.
2. Generate and protect a **real `JWT_SECRET`**; startup already refuses unsafe signing configuration.
3. Choose appropriate account/key/auth demo policy settings; additional registration control may be needed for a public deployment.
4. A **request body size limit** at the edge.
5. A **Redis password**, persistence and a memory policy that fails gracefully; alert on memory use because `/ready` will not.
6. **Replace development secrets**; do not use the committed values.
7. Keep worker mappings on loopback for local debugging; remove them entirely outside trusted local development.
8. Decide **retention**: how long uploads and results may remain, and how to delete them.
9. Remove or protect `/docs` and `/openapi.json`; keep direct error responses sanitized and review new error paths.
10. Run containers as a non-root user and add resource and image scanning to a pipeline.

## What was verified for this document

Against a real Postgres 16 and Redis 7:

- Foreign users cannot read a job (404); the owner can.
- `/v1/models` entries contain no `endpoint` or `worker_name`.
- Historical WebSocket internal-URL disclosure is superseded by controlled direct errors; the current generic gateway error was already safe at the baseline.
- A finished job's payload remains in Redis (TTL 3600).
- A full Redis causes a 500 on upload while `/ready` stays 200.
- `/docs`, `/redoc`, `/openapi.json` return 200; `/metrics` returns 404; a CORS preflight returns 405 and no security headers are present.
- No active path writes the `requests` table. Owner-scoped revocation now updates `revoked`.

Not verified: TLS behaviour (none), Kubernetes network behaviour, container hardening, dependency vulnerabilities (no scan was run), and the behaviour of the real EasyOCR and Whisper models on hostile input.


## Account policy, migration and compatibility

The positive integer settings are `MAX_ACTIVE_KEYS_PER_USER=5`,
`USER_INFER_RPM=1000`, `REGISTER_RPM=10`, `LOGIN_RPM=30`. They are tunable local
demo defaults. Per-key and per-owner inference increments are atomic, use
60-second windows and count submissions rejected after the limiter. Replays
remain quota-charged; polling stays outside that bucket. Auth scopes are
separate by operation and immediate peer. Provided launch commands disable
forwarded-client rewriting. Do not assume proxy headers identify a trustworthy
client. Redis outages produce safe 503 responses rather than unlimited access.
A rate refusal is 429 with remaining-window `Retry-After`; active-key capacity
is 409; duplicate-email registration remains 400; invalid new passwords are 422.
Key listing/revocation and rotation are described in [API](api.md#account-policy-and-key-rotation).

Before deploying the gateway, apply `migrations/005_api_key_invariants.sql`
using `psql -X -v ON_ERROR_STOP=1 -f migrations/005_api_key_invariants.sql`
against the intended database through your private credential mechanism. The
transaction locks key writes, reports only counts of ownerless, null or
out-of-range rows, and refuses unsafe data. Resolve such rows through an
operator-reviewed procedure; the migration invents no owners and deletes no
rows. It sets ownership, flags and rate non-null, enforces rates 1–1,000 and
adds the partial active-key user index. It is repeatable; fresh init SQL and
the PostgreSQL ConfigMap include matching constraints. Existing user, key and
model values are preserved. Never replay old model migrations merely to apply
005. Changed init SQL intentionally needs reviewed schema bookkeeping on an
existing guarded test stack; it must not be reapplied over live data.

Pinned bcrypt 4.1.3 was measured accepting a 73-byte password and matching its
72-byte prefix. Historical login behavior is retained, including short
passwords. New registration rejects more than 72 UTF-8 bytes without truncation.
There is no password-reset endpoint in this phase. If a historical overlength
password needs replacement, use an operator-controlled identity verification
and password-hash replacement procedure before adopting a bcrypt version with
different behavior; never silently truncate newly supplied registration data.

Rollback can retain the stronger schema constraints and index: previous valid
key writes remain compatible. Stop admissions while switching the gateway
version; older code loses account/auth limits and self-service management.
Preserve credentials, revoked flags and all existing data. No database reset
or destructive down migration is needed.

Verification uses real PostgreSQL and Redis: ten simultaneous same-email
registrations, ten key creations for one remaining slot, two-key quota races,
TTL/rollover/isolation, ownership and admin protection, Unicode byte bounds,
legacy login, safe outages, and migration repetition on fresh/upgraded scratch
schemas plus refusal of invalid data. Run `python -m pytest -q
 tests/test_account_limits.py tests/test_auth.py tests/test_gateway.py` in the
guarded test environment. Separate full-stack smoke exercises real OCR/ASR;
quota tests use deterministic payloads and are not model performance claims.
These controls do not establish production readiness or prevent creation of
multiple independent accounts.

Measured local outcomes with PostgreSQL 16.16 and Redis 7.4.12: ten concurrent
same-email requests produced one registration and nine controlled 400s with
one user row; ten key creations racing for one remaining slot produced one
creation and nine 409s with exactly five active rows. With a user limit of
three and two 1,000-RPM keys, ten simultaneous submissions produced three 200s,
seven 429s, key counters of five each and a user counter of ten. A matched
four-attempt probe at user RPM two changed from four approvals before the
account limiter to two approvals and two 429s afterward. Counter rollover was
verified by expiring only isolated test keys early, rather than reporting a
full minute of wall-clock waiting. Fresh and representative legacy scratch
schemas accepted migration 005 twice without changing their key row; an
invalid fixture was refused with counts only and remained unchanged. These
are local correctness measurements, not public-traffic capacity estimates.


## Direct-path verification and limits

The direct-path tests use real in-process gRPC transport with controlled model
substitutes, ASGI multipart requests with and without Content-Length, and actual
Redis/PostgreSQL for quota/credential regression. They cover exact file and
aggregate boundaries, malformed/empty inputs, safe worker failures, query auth
on/off, first-frame authentication, deterministic close codes, timeouts,
disconnects, temporary-file cleanup and HTTP client reuse. Busy native substitutes
prove cheap health requests can run while one model call is active. Separate
smoke runs exercise actual OCR/ASR models; unit substitutes are not accuracy or
performance evidence. Run the seven direct-path test modules in the guarded test
environment; common verification also retains queue/recovery/idempotency/accounts.

A connection authenticates and charges its shared account/key quota once. A key
revoked before that lookup fails; revocation after ready applies to the next
connection, not the already-authorized operation. Worker ports remain trusted,
unauthenticated local debugging interfaces which can bypass gateway quotas.
Native inference cannot be forcibly stopped by cancelling an asyncio task or
closing a gRPC connection. HTTP worker slots remain held until native completion;
gRPC handlers check cancellation before starting a waiting call. HTTP, gRPC and
queue processes remain separate, with their existing separate model copies.

The Python/browser clients authenticate in the first frame, require ready before
upload and validate one final structured result. WebSocket is a whole-file
transport, not incremental transcription. ASR's legacy confidence 0.0 is not a
measured confidence. No transport speed advantage is established here. Defaults
are input policy rather than a production capacity claim. Other historical
security/operations observations above still need the planned complete evidence
and documentation reconciliation; this phase does not certify public deployment.
