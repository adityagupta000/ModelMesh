# Queue and workers

How a REST job travels from the gateway to a worker and back, what happens when something fails, and what each worker actually does. Storage details (key names, TTLs) are in [Data stores](data-stores.md).

## Job lifecycle and admission

A successful REST submission remains HTTP 200 with `job_id`, `status: queued`,
`model` and the selected `version`. Acceptance means one Redis operation committed
its payload, owner/state metadata, deadline, byte reservation and worker-stream
entry. Live streams are never trimmed. Each exact worker name owns
`inference_jobs:<worker_name>` through `<worker_name>_group`.

```mermaid
stateDiagram-v2
    [*] --> queued: atomic acceptance
    queued --> processing: verified pending owner and entry
    processing --> processing: same entry, retries after 2/4/8 seconds
    processing --> success: first conditional completion
    processing --> failed: invalid input or retries exhausted
    queued --> failed: deadline reached
    processing --> failed: deadline reached
    success --> [*]
    failed --> [*]
```

| Key | Meaning and lifetime |
|---|---|
| `payload:<id>` | Binary bytes, absent from streams and public responses; expires at the admission deadline and is deleted on terminal publication/cleanup |
| `job:<id>` | One hash containing owner and serialized public state together, exact worker/entry, model identity, deadline, payload size and current attempt |
| `inference:deadlines` | One active membership per queued/processing job; also retains an interrupted terminal cleanup until it can release capacity |
| `inference:payload_bytes` | Exact reserved payload-byte sum, including pending retries; release uses the size stored in the hash even if the raw payload expired |
| `inference_jobs:<worker>` | One live entry per accepted job until terminal cleanup ACKs/deletes that matching entry; no MAXLEN |
| `inference:retry:<worker>` | Due time by original stream entry ID for a durable delayed retry; removed on a due transfer or terminal cleanup |
| `inference_jobs_dlq` | Safe failure category and identifying model/job metadata; approximate 1,000-entry diagnostic history, not a complete failure ledger |

Active metadata has no blind expiry. A terminal hash retains owner and final state
for 7,200 seconds from publication. Retrying cleanup does not refresh that original
retention deadline or overwrite the first result. During an interrupted cleanup,
metadata stays available so capacity can be released safely when Redis recovers.

## Capacity and backpressure

`MAX_ACTIVE_JOBS` defaults to 10,000, with legacy `STREAM_MAXLEN` fallback. It counts
all active jobs across workers, including pending retries, rather than stream
history. `PAYLOAD_TTL_SECONDS` defaults to 3,600 seconds from admission and defines
the absolute completion deadline, not a silent disappearance policy. Both must be
positive integers.

The provisional memory admission budget is 128 MiB for unlimited Redis, or 80% of
Redis maxmemory when configured. `QUEUE_MEMORY_BUDGET_BYTES` can only lower it.
Admission requires noeviction, measured write headroom and atomic count/byte
checks. The atomic payload-byte boundary includes a conservative 4 KiB allowance
per active job. This is not exact allocator or result-size accounting. Large
results, other clients and allocator overhead still require operational reserve;
adjust the budget downward if pressure testing shows insufficient completion room.

A definite refusal is HTTP 503 with `Retry-After: 1`; no accepted-job state is left
by that refused attempt. Quota-write availability failures also produce a sanitized
503. Existing 404, upload 413 and quota 429 behavior remains. A lost admission reply
is different: `Job acceptance could not be confirmed; do not assume rejection`.
That response has no retry header. Automatically repeating a POST can create a new
job; client replay/idempotency keys are not provided.

## Consumer and terminal transitions

`workers/shared/consumer.py` is shared by both runnable worker adapters. It reads
one entry at a time from its own stream. `queue_store.py` contains the Redis-only
admission, begin, finish, expiry and owner-read operations.

Before each model attempt, begin checks active membership, Redis time, exact worker
and stream entry, pending consumer, and absence of a future retry. It increments
the Redis-backed start count before invoking the model. At most four starts are
reserved across exceptions and crashes, including starts whose processes die
before returning. Transient failures after starts 1, 2 and 3 schedule the same
pending entry for 2, 4 and 8 seconds. The consumer immediately selects other
work. A due retry transfers ownership atomically; it never appends a new entry.
The public state remains processing while delayed.

Fresh entries, due retries and stale pending entries rotate through bounded
selection. Reads block for at most 50 ms, and idle loops yield. Reclaim uses a
cursor and one entry per claim. A recreated group starts from the original stream
and rediscovers live work. Missing Redis 7 PEL entries are not reported as
successes; the deadline index remains responsible for unresolved jobs.
Consumer names include process identity. Slow inference runs in a thread while
the consumer checks and refreshes its pending lease before half the configured
reclaim idle interval. A lost lease or deadline makes its late output inert.
Cancelling the await cannot stop native model code already running in a thread.

Success, permanent input failure, exhausted retries and expiry use one conditional
finish operation. A stale consumer cannot publish over a replacement attempt. The
first terminal outcome wins. Publication precedes payload removal, ACK/deletion
and count/byte release. A failed publication leaves the entry/reservation intact.
Interrupted cleanup is resumable without a second release, result overwrite or
failure diagnostic. Redis scripting provides isolation, not automatic rollback;
admission compensates only its own checked writes. An ambiguous client reply never
triggers speculative deletion.

Known `Invalid image data`, `Invalid audio data` and `payload expired` messages stay
public. Other model failures become fixed `Inference failed`/`Invalid input`
messages, with safe internal categories rather than raw exception text. Metrics
are best effort after a winning transition and capacity cleanup. A lost reply can
omit telemetry; telemetry failure cannot undo a result or keep capacity reserved.

## Deadlines, missing workers and polling

The gateway lifespan starts a bounded expiry task, selecting at most 100 due jobs
per pass and yielding between passes. It resumes after Redis reconnection and
rotates past unsuccessful cleanups. A restart discovers overdue jobs; no worker
needs to be alive. Only expiry may resolve overdue work independently of its
current consumer. A late model completion cannot turn an expired job into success.
Owner polling also rechecks overdue active work.

Overdue jobs become `failed` with `Job deadline exceeded`; they do not silently
become 404. Sweeping is bounded rather than instantaneous under a large overdue
backlog. If all gateways/workers are down, resolution resumes when one returns.
Gateway expiry does not emit a worker metric. After terminal retention expires,
unknown, genuinely expired and foreign-owned IDs share the same 404 response.

New records read owner and state together. Retained pre-cutover results/statuses
use one legacy owner/result/status snapshot. A new-record owner mismatch never
falls back to legacy keys. Existing legacy owner expiry is not extended, and
already-trimmed legacy work is not reconstructed.

`/health` stays cheap. `/ready` checks Postgres, Redis connectivity and measured
write headroom with bounded timeouts. A full job-count boundary does not remove the
only gateway from service: it can still serve polls. Memory pressure can make
readiness 503 while PING and retained-result polling continue to work. Readiness
does not establish worker availability or model health.

## Cutover and rollback

This procedure is for an operator's later deployment; it is never run automatically
against a shared stack.

1. Quiesce old submissions and let old workers drain the legacy `inference_jobs`.
2. Reconcile every known accepted ID, intended-group unread work and XPENDING.
   XLEN alone includes history and is not proof of draining. Compare stranded
   payload/owner/status keys against the retained stream and terminal results.
3. Preserve evidence, report irrecoverable old loss separately and stop if any
   legacy accepted job remains unresolved. Do not copy unknown jobs or delete the
   old stream to make a check pass.
4. Switch both consumers and gateway together to this namespace, then resume.
   Mixed old/new admission and workers are unsupported. Retained legacy results
   remain owner-readable through the new gateway.
5. Rollback also requires quiescing and draining both new worker streams, checking
   pending entries, active count and reserved bytes. Preserve retained hashes;
   an old gateway does not understand new-format results. Keep the new polling
   reader available until their retention expires before a full rollback.

Repeated model execution can still happen after crashes or lease loss, though
stale output cannot overwrite a newer terminal result. The four-start limit
counts reserved begins, so it can end a job after four processes die before
producing a model result. Metrics are best effort and may be absent after an
ambiguous write reply. Redis persistence remains a separate limitation; this
does not establish exactly-once inference or unlimited durability.

### Verified local recovery behavior

The focused command is `python -m pytest -q
tests/test_consumer_reliability.py tests/test_crash_recovery.py
tests/test_queue_lifecycle.py` inside the isolated test helper environment.
The crash tests use disposable Python children and a separate, owned Redis 7
service; inference is deterministic stub logic. One elapsed test observed
2.012, 4.063 and 8.029 seconds between model starts for the 2/4/8-second
schedule (test tolerance: 0.5 seconds beyond each due interval). A two-job
probe on the same 1-byte inputs observed healthy B finish 14.054 seconds
after failing A began before this change, and 0.037 seconds afterward, ahead
of A's first retry at 2.242 seconds. These are individual local observations,
not throughput estimates.

The guarded command `python scripts/verify_backlog.py --jobs 12000
--redis-url redis://127.0.0.1:16380/9 --redis-container modelmesh-p04-redis
--output <private-evidence-directory>` ran against an empty dedicated DB in
Redis 7.4.12 with a 256-byte fixture. It admitted 10,000 jobs, refused 2,000
at the count cap, and reconciled exactly 10,000 terminal successes with zero
missing IDs, pending entries, live entries, payload leftovers, active
reservations or reserved bytes. The actual consumer used stub inference here;
separate real smoke checks exercised both default OCR and ASR models.

## The workers

Both workers expose the same three interfaces and share the same consumer and metrics code. They differ only in the model.

|                                 | `doc-ocr`                                                                           | `asr`                                                                                    |
| ------------------------------- | ----------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------- |
| Model                           | EasyOCR, English only, CPU                                                          | OpenAI Whisper `tiny` (`WHISPER_MODEL`), CPU                                             |
| Input                           | Image bytes (decoded with OpenCV)                                                   | Audio bytes (decoded by `ffmpeg` through Whisper)                                        |
| Result                          | `{ "text": "<lines joined by \n>", "avg_confidence": 0.0 to 1.0, "line_count": n }` | `{ "text": "…" }` only (no confidence, segments or language)                             |
| Invalid input                   | `ValueError("Invalid image data")`                                                  | `RuntimeError` "Failed to load audio" is converted to `ValueError("Invalid audio data")` |
| HTTP port                       | 8001                                                                                | 8002                                                                                     |
| gRPC                            | `Predict` only                                                                      | `Predict` and `PredictStream`                                                            |
| Registry seed                   | `supports_streaming = false`                                                        | `supports_streaming = true`                                                              |
| Model loading                   | At **import** of `inference.py`                                                     | Lazily, under a lock, preloaded at start-up                                              |
| Reported memory (idle, Compose) | 1.185 GiB                                                                           | 1.084 GiB                                                                                |

Neither worker limits image dimensions or audio duration; only the byte cap applies. A small compressed upload can still decode to something large.

### HTTP interface

`POST /infer` with a multipart `file`. It reads the whole file and returns JSON; invalid input is `400`. The ASR worker also checks the content type against an allow-list (audio types and `application/octet-stream`, which is what the gateway sends). `GET /health` always returns `{"status": "ok"}`: it does not check the model, Redis or ClickHouse.

The workers do not enforce a size limit; the gateway does.

### gRPC servers

The service is `InferenceWorker`. The `.proto` file was not in the reviewed export, so this is the contract **inferred from how the code uses it**:

| RPC                                       | Request                                                                    | Response                                                                                |
| ----------------------------------------- | -------------------------------------------------------------------------- | --------------------------------------------------------------------------------------- |
| `Predict` (unary)                         | `InferenceRequest { payload: bytes, model_name: string }`                  | `InferenceResponse { result_json: string, latency_ms: float }`                          |
| `PredictStream` (bidirectional, ASR only) | stream of `InferenceChunk { chunk: bytes, sequence: int, is_final: bool }` | stream of `InferenceResult { partial_text: string, is_final: bool, confidence: float }` |

Behaviour to be aware of:

- **`PredictStream` transcribes each chunk independently** as a complete audio file. It is not incremental transcription. The gateway sends exactly **one** final chunk, so in practice it is whole-file transcription.
- **`confidence` is always `0.0`**, because `transcribe()` returns only text.
- A per-chunk failure is returned as a normal result whose `partial_text` is `[Error: <message>]`, indistinguishable from a transcript except by that prefix.
- `Predict` reports failures with gRPC status `INTERNAL` and the raw exception text in the details.
- The OCR worker has no `PredictStream`; calling it returns `UNIMPLEMENTED`.
- Insecure channels, no TLS. The gateway opens a **new channel per call** (30 s timeout for `Predict`, 60 s for `PredictStream`). Message limit is `MAX_UPLOAD_BYTES + 1 MiB` on both sides.
- Server threads: `GRPC_MAX_WORKERS` (10 locally, 3 in the Kubernetes manifests). Concurrent calls share one model instance without a lock around inference.

### Supervision

Protobuf bindings are built into the images. `entrypoint.sh` starts the HTTP server, the gRPC server and the consumer in the background. If **any** exits, it stops the others and exits with code 1, so the container restarts (`restart: on-failure` in Compose; the Kubernetes container restart policy). On `SIGTERM` or `SIGINT` it stops the children and exits 0. Kubernetes also probes `/health` on each worker.

## Throughput and scaling

- One consumer process handles one job at a time; replicas of the same worker share the consumer group, so each entry goes to one of them.
- `kubectl scale deployment doc-ocr-worker --replicas=3` is the documented way to add capacity. Each replica loads its own three model copies.
- Compose runs one container per worker.
- No autoscaling exists.

## Metrics

Each worker writes one ClickHouse row per finished job when `CLICKHOUSE_HOST` is set. See [Data stores](data-stores.md#clickhouse).

## Queue implementation

The active path uses Redis, `queue_store.py` and the shared worker consumer/metric
writer. The retired Kafka alternative is not provided.

### Submission bindings

Optional REST idempotency uses `inference:idempotency:<sha256>` hashes scoped
by authenticated user and client key. Each stores the request fingerprint,
original queued response and job ID. The job hash links its binding. The
fingerprint distinguishes model names, explicit pins and unpinned selection,
and hashes exact payload bytes; filename and multipart encoding do not matter.
Raw client keys and upload contents are not logged.

The gateway validates the bytes and checks replay before selecting a new
canary. Admission atomically checks the binding again before allocating a
payload, stream entry or capacity. Concurrent winners therefore return the
same original metadata. A matching binding is returned before capacity checks;
a mismatch is a 409. Definite admission refusal rolls back only its own writes
and leaves no binding. After an ambiguous Redis reply, repeating the same
key resolves the retained binding once the service is available.

Active bindings have no TTL. Terminal cleanup sets the binding expiry to the
same absolute time as the job's 7,200-second terminal retention, including
failed/deadline outcomes. Subsequent cleanup never extends retention. An
expired binding permits a new job. Replays consume normal per-key request
quota, including those delayed by 429, but do not consume new queue capacity.
This is submission idempotency, not exactly-once inference or Redis durability.

For rollback, stop new submissions, drain and reconcile active and delayed
jobs using the matching gateway/worker helper, and preserve retained bindings
and results. A rolled-back gateway without idempotency support will create
fresh jobs for retries; clients must stop automatic keyed retries during such
a rollback. Do not delete live binding, payload or reservation keys manually.
