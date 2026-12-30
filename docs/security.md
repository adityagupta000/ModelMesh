# Security

[README](../README.md) · [API](api.md) · [Operations](operations.md)

This is a local prototype with trusted internal services. The controls below are established by source and regression tests; they are not an external security review, penetration test or certification. Documents/audio, extracted text, credentials and routing configuration may be sensitive.

## Trust boundaries

The gateway accepts untrusted HTTP and WebSocket clients. PostgreSQL stores identities, key hashes and routing; Redis stores plaintext payloads, results and lifecycle state. Direct worker HTTP/gRPC endpoints trust their network. Compose publishes them on loopback for debugging and leaves PostgreSQL/Redis unpublished. Kubernetes uses internal Services but supplies no NetworkPolicy or internal TLS. A caller reaching a worker bypasses gateway authentication and quotas. Public gateway routes include account registration/login, model reads, health/readiness, `/docs`, `/redoc` and `/openapi.json`.

## Authentication and authorization

| Control           | Actual implementation and limits                                                                           | Source / regression                                                                                            |
| ----------------- | ---------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------- |
| New passwords     | At least 8 characters, at most 72 UTF-8 bytes; no silent truncation                                        | [schemas.py](../gateway/schemas.py) `UserCreate`; [account tests](../tests/test_account_limits.py)             |
| Password hashes   | bcrypt salted hashes; verification in bounded threads                                                      | [auth.py](../gateway/auth.py), [main.py](../gateway/main.py) `_bcrypt`                                         |
| Legacy login      | Login retains prior bcrypt compatibility, including existing short/overlength passwords; no reset endpoint | [auth tests](../tests/test_auth.py), account tests; do not change hashing policy without a migration procedure |
| JWT               | HS256, subject is user ID, expiration 24 hours; JWT protects key issue/list/revoke                         | `create_access_token`, `decode_token`                                                                          |
| Signing secret    | Required non-placeholder value, at least 32 UTF-8 bytes; missing/unsafe values refuse startup              | `load_signing_secret`; [.env.example](../.env.example)                                                         |
| API keys          | `secrets.token_urlsafe(32)`; only SHA-256 hex stored; raw value returned on creation                       | `create_api_key`, `_hash_key`, `lookup_key`                                                                    |
| Admin             | Live API key with `is_admin`; only operator SQL can grant it                                               | `verify_admin_key`; registry tests                                                                             |
| Ownership         | Jobs scoped to user, not individual key; foreign/missing/expired IDs all 404                               | [queue store](../queue_store.py) `read_job`; queue/idempotency tests                                           |
| Key management    | JWT list omits hashes/secrets; owner can revoke only own non-admin key                                     | `list_api_keys`, `revoke_api_key`; account tests                                                               |
| Concurrent writes | Conflict-aware registration; user-row lock around count and key issue                                      | account concurrency tests; [migration 005](../migrations/005_api_key_invariants.sql)                           |

There is no email verification, account approval, JWT logout/revocation list or public password-reset API. API keys have no automatic lifetime. JWT signing-secret rotation invalidates JWTs, not existing API keys. Revoked keys fail the next lookup; an already-authorized WebSocket operation does not repeat the lookup after ready.

## Quotas and failure behavior

[rate_limit.py](../gateway/rate_limit.py) atomically increments per-key and per-user counters before infer validation/routing. Defaults and units are in [Operations](operations.md#configuration-reference). Windows last 60 seconds from the first increment. Even a rejected request after this point consumes quota. Polls are outside this infer bucket; matching keyed replay consumes quota but no new queue capacity. A 429 carries remaining-window `Retry-After`, rounded upward to seconds. Registration and login have separate immediate-peer scopes; forwarded headers are not trusted by supplied launch commands. Behind a proxy, clients may share the proxy's bucket. Multiple independent accounts remain possible.

Redis quota outages fail closed with sanitized 503; they do not authorize unlimited traffic. Authentication database failures also map to sanitized 503. Key-capacity refusal is 409, duplicate registration 400, bad credentials 401, non-admin access 403 and input validation 422. Per-key rate can be chosen only within the schema bounds; account policy prevents multiplying quota by issuing keys.

## WebSocket and direct worker security

The socket is accepted before authentication. Preferred authentication is first JSON frame `{"api_key":"<private-key>"}` within the bounded auth timeout. Legacy query-key mode remains available under `ALLOW_WS_QUERY_KEY`; disable it after client migration because browser/proxy URL history is outside gateway redaction. The server requires ready before one whole binary upload and returns deterministic safe errors/closes. A connection charges quota once. There is no incremental transcript stream.

Gateway HTTP/gRPC adapters map worker failures to fixed public messages. gRPC errors use status codes, not successful transcript text containing an exception. The ASR confidence 0.0 is a placeholder. Worker endpoints and gRPC channels have no supplied TLS/authentication; keep them on trusted networks. Cancelling a task or client connection cannot stop a native model invocation already running; per-process serialization limits multiplication of work but is not global resource scheduling.

## Input, registry and retained data

[UploadBodyLimit](../upload_limits.py) caps actual upload-envelope bytes before multipart parsing, including unknown-length bodies. The endpoint independently caps file bytes. OCR validates image headers and decoded pixels; ASR probes duration and bounds unknown-duration decode, deleting temporary files on failure. gRPC limits message, aggregate bytes and chunks. These policies limit work but do not prove every encoded input safe. An edge connection/body/rate policy is still recommended.

Admin writes validate exact approved destinations and merged protocol/capability combinations; redirects are disabled. An allowlist is not a network firewall. Treat admin credentials and the allowlist configuration as privileged. Version regex is application validation; SQL enforces exact uniqueness and protocol/status/percentage constraints, not canonical-version regex.

Terminal queue cleanup removes payloads and releases reservations. Results and owner metadata have completion-based retention; active replay bindings do not expire independently. A stuck cleanup can retain data until resumed. Redis persists retained plaintext data to its volume; no application encryption at rest or per-job deletion endpoint is supplied. Backup copies inherit the same sensitivity. AOF persistence can lose recent acknowledged writes and is not a backup.

## Secrets and operator response

Keep `.env`, local Secret files and credentials outside version control and shared logs. Provision Kubernetes `db-secret` (`url`, `postgres-password`) and `jwt-secret` (`secret`) privately. Changing an environment value does not rotate an existing PostgreSQL role. No actual historical credential exposure is asserted by this guide.

If a value is disclosed: identify its scope, revoke the affected ordinary key through the owner API or coordinate admin-key revocation through SQL, create a replacement privately, update consumers and verify the old value fails a new lookup. Rotate signing/database secrets with coordinated service configuration and restart; verify readiness and real requests. Preserve required audit evidence without retaining the secret itself. Review logs, caches and backups for copies. Do not publish values while investigating.

## Deployment recommendations and residual limits

TLS termination, private worker/data networks, restricted registration, network policy, encrypted storage/backups, edge abuse controls, least-privilege database roles, scanning and security monitoring require operator deployment work. Application images already run as UID 10001; they do not supply read-only root filesystems or complete container hardening. Optional ClickHouse uses development user setup and needs separate protection. The [CI workflow](../.github/workflows/tests.yml) runs regression tests; it is not a vulnerability scan. Public error sanitization, bounded uploads and passing tests do not establish public-deployment safety or model robustness against hostile content.

## Credential and owner flow

```mermaid
flowchart TD
    C[Client] --> T{Credential purpose}
    T -->|account registration or login| A[Immediate-peer auth quota]
    A --> B[Bcrypt and SQL identity]
    B --> J[Login issues signed JWT]
    T -->|manage own keys| V[Validate JWT]
    V --> K[Owner key issue list or revoke]
    T -->|inference or poll| H[Hash API key and lookup live row]
    H --> I{Operation}
    I -->|submit or socket| Q[Atomic key and user quota]
    I -->|poll| O[Coherent owner and state check]
    O -->|foreign or missing| N[Same 404]
    Q --> F[Validate and route]
```

Source: `main` dependencies, `auth` lookup/key methods and `rate_limit._WINDOWS`. Authentication precedes protected endpoint behavior; the upload body guard can reject before parsing/auth. Owner key issue uses a user-row lock, and listing/revocation is not inference quota accounting.
