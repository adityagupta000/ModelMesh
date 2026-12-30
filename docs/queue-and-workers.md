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
    [*] --> refused: admission or quota refusal
    refused --> [*]
    [*] --> queued: atomic acceptance
    queued --> processing: verified pending owner and entry
    processing --> delayed: schedule same pending entry
    delayed --> processing: due transfer and new reserved start
    delayed --> failed: deadline reached
    processing --> success: first conditional completion
    processing --> failed: invalid input or retries exhausted
    queued --> failed: deadline reached
    processing --> failed: deadline reached
    success --> expired: completion retention elapsed
    failed --> expired: completion retention elapsed
    expired --> [*]
```

| Key                        | Meaning and lifetime                                                                                                                           |
| -------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------- |
| `payload:<id>`             | Binary bytes, absent from streams and public responses; expires at the admission deadline and is deleted on terminal publication/cleanup       |
| `job:<id>`                 | One hash containing owner and serialized public state together, exact worker/entry, model identity, deadline, payload size and current attempt |
| `inference:deadlines`      | One active membership per queued/processing job; also retains an interrupted terminal cleanup until it can release capacity                    |
| `inference:payload_bytes`  | Exact reserved payload-byte sum, including pending retries; release uses the size stored in the hash even if the raw payload expired           |
| `inference_jobs:<worker>`  | One live entry per accepted job until terminal cleanup ACKs/deletes that matching entry; no MAXLEN                                             |
| `inference:retry:<worker>` | Due time by original stream entry ID for a durable delayed retry; removed on a due transfer or terminal cleanup                                |
| `inference_jobs_dlq`       | Safe failure category and identifying model/job metadata; approximate 1,000-entry diagnostic history, not a complete failure ledger            |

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
by that refused attempt. Quota-write availability failures also produce a sanitized 503. Existing 404, upload 413 and quota 429 behavior remains. A lost admission reply
is different: `Job acceptance could not be confirmed; do not assume rejection`.
That response has no retry header. Automatically repeating a POST can create a new
job; preserve and retry the same Idempotency-Key and exact request to resolve a retained binding. Unkeyed requests have no replay protection.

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

### Reproduction and evidence

Use `python -m pytest -q tests/test_consumer_reliability.py tests/test_crash_recovery.py tests/test_queue_lifecycle.py` inside the isolated [test environment](testing.md#running-the-tests). Inference is substituted in crash/high-volume tests. Historical and current results, exact sample counts and limits are centralized in the [measured ledger](local-verification-results.md).

## The workers

Both workers expose the same three interfaces and share the same consumer and metrics code. They differ only in the model.

|               | `doc-ocr`                                                                           | `asr`                                                                                    |
| ------------- | ----------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------- |
| Model         | EasyOCR, English only, CPU                                                          | OpenAI Whisper `tiny` (`WHISPER_MODEL`), CPU                                             |
| Input         | Image bytes (decoded with OpenCV)                                                   | Audio bytes (decoded by `ffmpeg` through Whisper)                                        |
| Result        | `{ "text": "<lines joined by \n>", "avg_confidence": 0.0 to 1.0, "line_count": n }` | `{ "text": "…" }` only (no confidence, segments or language)                             |
| Invalid input | `ValueError("Invalid image data")`                                                  | `RuntimeError` "Failed to load audio" is converted to `ValueError("Invalid audio data")` |
| HTTP port     | 8001                                                                                | 8002                                                                                     |
| gRPC          | `Predict` only                                                                      | `Predict` and `PredictStream`                                                            |
| Registry seed | `supports_streaming = false`                                                        | `supports_streaming = true`                                                              |
| Model loading | At **import** of `inference.py`                                                     | Lazily, under a lock, preloaded at start-up                                              |

OCR checks image pixels and ASR bounds duration/decoded work in addition to byte limits; see [API input policy](api.md#upload-and-decoded-input-policy). Compressed size alone does not predict memory use.

### HTTP interface

`POST /infer` with a multipart `file`. It reads the whole file and returns JSON; invalid input is `400`. The ASR worker also checks the content type against an allow-list (audio types and `application/octet-stream`, which is what the gateway sends). `GET /health` always returns `{"status": "ok"}`: it does not check the model, Redis or ClickHouse.

Workers independently enforce file/envelope and decoded-input limits, even when a caller bypasses the gateway.

### gRPC servers

The service is `modelmesh.InferenceWorker`, defined by the tracked [inference.proto](../inference.proto):

| RPC                                       | Request                                                                    | Response                                                                                |
| ----------------------------------------- | -------------------------------------------------------------------------- | --------------------------------------------------------------------------------------- |
| `Predict` (unary)                         | `InferenceRequest { payload: bytes, model_name: string }`                  | `InferenceResponse { result_json: string, latency_ms: float }`                          |
| `PredictStream` (bidirectional, ASR only) | stream of `InferenceChunk { chunk: bytes, sequence: int, is_final: bool }` | stream of `InferenceResult { partial_text: string, is_final: bool, confidence: float }` |

Behaviour to be aware of:

- **`PredictStream` transcribes each chunk independently** as a complete audio file. It is not incremental transcription. The gateway sends exactly **one** final chunk, so in practice it is whole-file transcription.
- **`confidence` is always `0.0`**, because `transcribe()` returns only text.
- A per-chunk failure terminates with a sanitized RPC status; it is not transcript text.
- `Predict` maps invalid input to INVALID_ARGUMENT, input limits to RESOURCE_EXHAUSTED and unexpected errors to a fixed INTERNAL message.
- The OCR worker has no `PredictStream`; calling it returns `UNIMPLEMENTED`.
- Insecure channels, no TLS. The gateway opens a **new channel per call** (30 s timeout for `Predict`, 60 s for `PredictStream`). Message limit is `MAX_UPLOAD_BYTES + 1 MiB` on both sides.
- Server threads: `GRPC_MAX_WORKERS` (10 locally, 3 in the Kubernetes manifests). Concurrent calls share one model instance with a per-process lock; waiting handlers check cancellation before starting.

### Supervision

Protobuf bindings are built into the images. `entrypoint.sh` starts the HTTP server, the gRPC server and the consumer in the background. If **any** exits, it stops the others and exits with code 1, so the container restarts (`restart: on-failure` in Compose; the Kubernetes container restart policy). On `SIGTERM` or `SIGINT` it stops the children and exits 0. Kubernetes also probes `/health` on each worker.

## Throughput and scaling

- One consumer process handles one job at a time; replicas of the same worker share the consumer group, so each entry goes to one of them.
- `kubectl scale deployment doc-ocr-worker --replicas=3` is the documented way to add capacity. Each replica loads its own three model copies.
- Compose runs one container per worker.
- No autoscaling exists.

## Metrics

Each winning consumer completion may attempt one best-effort ClickHouse insert when `CLICKHOUSE_HOST` is set. Cooldown, process failure and ambiguous transition replies can omit rows; delivery is not guaranteed. See [Data stores](data-stores.md#clickhouse).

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

## Worked timeline and critical regression edges

Schematic timeline: job A is admitted, its original stream entry is claimed and `begin_job` reserves start 1. A transient failure schedules that same entry for Redis time plus 2 seconds. The consumer can finish unrelated B while A stays publicly processing. At due time ownership transfers, start 2 is reserved and succeeds. `finish_job` first publishes success, then removes payload/retry entry, ACKs/deletes the live entry, assigns absolute terminal retention and releases byte/count capacity. Repeating cleanup resumes from checkpoints; it does not decrement twice. Timings here are configured delays, not measured observations.

| Edge                        | Regression in tracked source                                                                                                                                         | Expected invariant                                                                             |
| --------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------- |
| Admission race / bytes      | [test_queue_lifecycle.py](../tests/test_queue_lifecycle.py) `test_concurrent_admission_count_and_binary_boundary`, `test_payload_byte_boundary_with_spare_job_count` | Count and byte boundaries checked atomically; no live-job trimming                             |
| Lost reply / server refusal | same file `test_lost_admission_reply_is_unknown_and_never_compensated`, `test_admission_rolls_back_only_its_writes_on_server_failure`                                | Unknown outcome never causes speculative deletion; definite refusal rolls back only its writes |
| Ownership / terminal race   | same file `test_stale_attempt_worker_entry_and_consumer_cannot_publish`, `test_owner_read_racing_finish_never_has_a_gap`                                             | Wrong attempt/entry/worker cannot publish; coherent owner/state                                |
| Deadline / missing worker   | same file `test_deadline_expiry_with_missing_worker_or_late_completion`, `test_late_success_itself_enforces_deadline`                                                | Deadline wins; accepted work becomes failed rather than silently disappearing                  |
| Cleanup interruption        | same file `test_interrupted_terminal_cleanup_resumes_without_double_release_or_dlq`, `test_capacity_release_checkpoint_is_resumable`                                 | Resumable cleanup without repeated release/diagnostic                                          |
| Read before begin crash     | [test_crash_recovery.py](../tests/test_crash_recovery.py) `test_child_exits_after_read_before_begin`                                                                 | PEL recovery without spending an unreserved start                                              |
| Crash after begin           | same file `test_child_exit_after_begin_consumes_attempt_budget`                                                                                                      | Reserved start survives child exit; bounded total                                              |
| Crash after schedule        | same file `test_child_exit_after_scheduling_preserves_one_due_member`                                                                                                | Exactly one delayed member for original entry                                                  |
| Crash after due transfer    | same file `test_child_exit_after_due_transfer_is_reclaimable`                                                                                                        | Entry remains recoverable through PEL                                                          |
| Crash after terminal        | same file `test_child_exit_after_terminal_write_does_not_duplicate_effects`                                                                                          | Terminal state wins; no repeated final effect                                                  |
| Stale slow worker           | same file `test_slow_child_cannot_overwrite_new_owner_result`                                                                                                        | Replacement owner's result protected                                                           |
| Heartbeat / group loss      | same file `test_heartbeat_keeps_slow_job_from_second_consumer`, `test_recreated_group_reads_unresolved_live_entry`                                                   | Slow live job not stolen; group can rediscover unresolved work                                 |
| Keyed replay races          | [test_idempotency.py](../tests/test_idempotency.py) `test_twenty_concurrent_requests_two_keys_one_owner`                                                             | Same user/key/fingerprint yields original job through either API key                           |

A stream entry is the delivery record; a pending entry is group delivery ownership, not another payload. Delayed membership stores the original entry ID. Admission capacity includes queued, processing, delayed and interrupted terminal cleanup. No separate heartbeat key is created: attempt identity is in the job hash and pending-entry idle time is refreshed through validated ownership. Unknown worker names can admit work with no consumer; deadlines provide eventual terminal resolution while maintenance is running. Diagnostic DLQ entries have a bounded history, not a redrive API or complete audit log.

## Retry, crash and replay boundaries

```mermaid
sequenceDiagram
    participant W as Consumer A
    participant R as Redis lifecycle
    participant B as Consumer B
    W->>R: begin_job reserves attempt before model start
    alt transient model failure
        W->>R: schedule_retry keeps same pending entry
        W->>W: select other work while delay is durable
        B->>R: take_due_retry validates due and transfers PEL owner
        B->>R: begin_job reserves next attempt
    else process exits
        B->>R: reclaim stale pending entry
        B->>R: begin_job validates owner and start budget
    end
    B->>R: finish_job with current attempt token
    R->>R: first terminal state then resumable cleanup
    W->>R: late finish from stale attempt
    R-->>W: no terminal overwrite
```

```mermaid
sequenceDiagram
    participant C as Same user through either API key
    participant G as Gateway
    participant R as Redis
    C->>G: same Idempotency-Key and exact request
    G->>R: normal quota then lookup binding
    alt fingerprint matches
        R-->>G: original response and selected version
        G-->>C: HTTP 200 original job ID
    else fingerprint conflicts
        G-->>C: HTTP 409
    else binding absent
        G->>G: resolve model and generate candidate UUID
        G->>R: atomic recheck and admission
        R-->>G: accepted winner or concurrent replay
        G-->>C: HTTP 200 winner metadata
    end
```

Source: lifecycle scripts and `job_queue.request_identity`. Replay does not allocate capacity; it does consume normal quota. If quota refuses, the lookup path is not reached. Recovery can repeat native execution even though stale terminal writes are fenced.
