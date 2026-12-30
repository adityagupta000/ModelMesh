# Testing

Current commands and evidence, followed by explicitly historical review records.

## Current Phase 11 procedure

The current local gate collected and passed **472 tests**, with **38 benchmark
tooling cases** also run separately; no failures, skips or warnings. Tests use
real PostgreSQL/Redis and substitute model inference. Two complete real-worker
smokes, interrupted cleanup, authenticated Artillery, isolated WebSocket
comparisons and the real consumer campaign passed separately. See the
[current record](local-verification-results.md#phase-11-current-evidence),
[environment](evidence/environment.json), [raw sample rows](evidence/requests.jsonl)
and [calculated summary](evidence/summary.json). Counts describe cases, not coverage.

Create fixtures in a **new** private directory; existing directories are refused:

```bash
python scripts/make_fixtures.py --output "$HOME/modelmesh-p11-fixtures-new"
```

Pillow 10.3.0 produced the published hashes: a 900×200 HELLO JPEG (5,207 bytes),
a 1240×1754 page PNG (51,934 bytes), and two seconds of mono 16 kHz 16-bit PCM
silence (64,044 bytes). Other Pillow versions may encode different bytes. The
manifest records generator/version/hashes. Silence is not speech accuracy;
HELLO containment is not an OCR accuracy benchmark.

Verify the separate, loopback-only `modelmesh-smoke` stack and its current images
before recording. Create a disposable account/key using the normal API; load it
privately into `MODEL_MESH_BENCH_KEY`. Remove that account/key in your own finally
cleanup. Neither recorder command creates credentials or deletes queue state.

```bash
python scripts/benchmark_inference.py record \
  --base http://127.0.0.1:18000 --model doc-ocr \
  --fixture "$HOME/modelmesh-p11-fixtures-new/sample_document.jpg" \
  --run ocr-one-r1 --output "$HOME/ocr-one-r1.jsonl" \
  --count 6 --concurrency 3 --deadline-seconds 120 --poll-interval 0.1 --consumers 1
python scripts/benchmark_inference.py summarize \
  --requests docs/evidence/requests.jsonl --output "$HOME/modelmesh-summary-new.json"
```

The second command runs independently and reproduces exactly the
`submission_measurements` member of the published summary. Output files must be
new. Use `--model asr` with the WAV for ASR. `--consumers` is metadata: it does not
start or verify workers. Record real warmup jobs separately with `--warmup`.
Closed-loop slots submit again after observing a terminal outcome; scheduled
offsets are unavailable because this is not an open-loop arrival schedule.

The recorded comparison used six warmup jobs and six measured jobs with three
client slots in **both** arms, one then three consumers, repeated three times per
model. Each process was warmed and current consumer identity/readiness checked.
The normal service supplies one consumer; two run-owned extras use the **same
prebuilt image**, command `python consumer.py`, and no published ports or extra
HTTP/gRPC processes. Reuse those extras across repetitions and remove only those
owned extras on exit. Do not scale services with fixed host ports. Their 2 GiB
memory / 3 GiB memory-plus-swap ceiling was chosen after a measured tiny-fixture
profile, with other workers, test services and the cluster stopped. This is an
isolated experiment allocation, not deployment sizing. Verify headroom first.
Retain per-job PEL attribution, current process state and final capacity counters;
three-consumer labels require participation by all three. Here each processed two
measured jobs in every three-consumer repetition. The normal service also had idle
HTTP/gRPC siblings; extras were consumer-only, a topology limitation.

Each sample uses a monotonic origin and UTC correlation. Enqueue time is response
minus submit; observed end-to-end time is terminal observation minus submit.
Polling is immediate, then nominally 100 ms, bounded by a fixed deadline. First
observed processing is a polling estimate, not worker-start time or queue delay.
Successful throughput is distinct successful jobs divided by measured wall time
including drain. Unoffered, refused, unknown, failed and unresolved observations
have separate denominators. Warmups never enter successful measured latency.
Quantiles sort raw values and linearly interpolate at `(n−1)p`; empty is unavailable
and one value is explicitly marked. Pooled quantiles are recomputed from rows,
never averaged. Small samples do not establish robust tail latency or capacity.

For socket comparisons use a disposable **admin** key in the same private
`MODEL_MESH_BENCH_KEY` variable:

```bash
python ws_latency_compare.py --base http://127.0.0.1:18000 --model doc-ocr \
  --fixture "$HOME/modelmesh-p11-fixtures-new/sample_document.jpg" \
  --count 6 --warmups 1 --output "$HOME/modelmesh-socket-new.json"
```

The tool checks the smoke gateway, creates two unique scratch v1 rows, alternates
matching HTTP/gRPC unary attempts, validates ready/final/output, and deletes only
successfully created rows in finally. Original model routes remain unchanged.
ASR one-chunk gRPC is a separate series. Connection/ready/total offsets overlap;
inference timing starts when sending the payload. Total also includes closing the
socket. Success counts precede latency comparison. Whole-file messages do not
establish incremental streaming or general gRPC superiority.

Pin **Artillery 2.0.33** (Node 26.15.1 was used). Supply one private **headerless**
CSV row containing one key with `--payload`; do not place credentials in commands
or rotate keys. Use real `formData.file.fromFile`, strict capture and response
assertions. First validate one authenticated upload per model, listing, and an
intentional bad upload that must return a failing CLI exit. Then use a reviewed
safe schedule override:

```bash
artillery run --target http://127.0.0.1:18000 --payload "$HOME/private-key.csv" \
  --overrides '{"config":{"phases":[{"duration":30,"arrivalRate":1}]}}' \
  --output "$HOME/modelmesh-artillery-new.json" load-test.yml
```

This sends submission/listing traffic, not completed inference throughput. The
committed 75-second 5/20/100 arrivals/s schedule offers 2,250 requests and was
**not run** for P11: it can exceed one account/key quota depending on mix/window
and needs a separately isolated, memory-bounded overload protocol. The safe run
used one key/account at 1,000 requests/minute, stopped if Redis used memory reached
350 MiB or Linux available memory fell below 512 MiB, and reconciled accepted IDs
to terminal states. A GET 200 cannot cancel a POST error. Report 401/413/422/429/
500/503 counts separately. Remove the private CSV/key/account after the run.
`load-test.yml` still reads root `fixtures/`; select/copy generated fixtures only
into a new disposable workload location rather than overwriting existing inputs.
The measured Artillery/smoke root JPEG was 13,308 bytes, different from the
5,207-byte scaling JPEG; hashes distinguish these datasets in the environment.



<a id="verification-record"></a>

## Historical export review

Historical review only; the stand-in-proto environment and coverage tables below
are not the current checkout or P11 execution. The current gate uses the tracked
proto and real generated modules. Older coverage omissions require reconciliation
with current tests before reuse.

Reproduced during that review (Ubuntu 24.04, Python 3.12.3, **Postgres 16** and **Redis 7.0.15** installed locally, the pinned `tests/requirements.txt` installed in a fresh virtual environment, schema built from `db/init.sql` plus both migrations, `TEST_DATABASE_URL` pointing at a scratch database and `TEST_REDIS_URL` at Redis database 1):

| Check                                                                                                                                            | Result                                                                                                        |
| ------------------------------------------------------------------------------------------------------------------------------------------------ | ------------------------------------------------------------------------------------------------------------- |
| `pytest -q`, first run                                                                                                                           | **102 passed, 8 warnings** in about 3 s                                                                       |
| `pytest -q`, second run                                                                                                                          | **102 passed, 8 warnings** (the suite is repeatable)                                                          |
| Migrations applied on top of `init.sql`                                                                                                          | Only "already exists, skipping" notices (idempotent)                                                          |
| Kubernetes ConfigMap SQL vs `db/init.sql`                                                                                                        | Identical                                                                                                     |
| All Python files compile; all 14 Kubernetes manifests, both Compose files and the load-test file parse as YAML; all shell scripts pass `bash -n` | Yes                                                                                                           |
| `canary_guard.decide()` exercised with defaults                                                                                                  | Table in [Registry and canary](registry-and-canary.md#what-the-decision-function-does-verified-by-running-it) |

**Caveat.** `inference.proto` was not in the reviewed export, so I wrote a minimal stand-in from how the code uses the messages (field numbers are arbitrary). The tests passed with it, which shows the code and tests are consistent with each other, but the real proto file was not checked.

**Not run:** the Docker images, Docker Compose, Kubernetes, ClickHouse, the real EasyOCR and Whisper models, the smoke test, the load test, and anything needing GPUs. Everything recorded below as "reported" comes from the project's own completion reports, not from this review.

The 8 warnings are FastAPI deprecations for `@app.on_event("startup"/"shutdown")` in the gateway and the ASR worker, plus protobuf deprecation notices.

## Running the tests

The suite needs **real PostgreSQL 16 and Redis 7**, but no gateway or model images.
Run from the repository root in Bash with Python 3.11. Local tests use the dedicated
Compose project `modelmesh-tests`, its own named volumes, `modelmesh_test`, and Redis
DB 1. Database ports bind only to loopback (defaults 15432 and 16379); they are
separate from the normal application and `modelmesh-smoke` stacks.

For an empty Docker environment, start Docker Desktop/the daemon first. Create a
persistent virtual environment outside the checkout and install dependencies once:

```bash
python3.11 -m venv ~/.venvs/modelmesh-tests
source ~/.venvs/modelmesh-tests/bin/activate
python -m pip install -r tests/requirements.txt
python -m pip check
bash scripts/test_stack.sh prepare
```

`prepare` pulls only missing PostgreSQL/Redis images, starts only those two
services with `--no-build --wait`, creates the test database if absent, and applies
`db/init.sql` plus sorted migrations once. It checks labels, ports, private volume
ownership and health. It records SQL hashes in the PostgreSQL test volume, outside
Git. An existing database without that record is refused. Edited SQL is refused;
after reviewing appended forward migrations, explicitly set
`MODEL_MESH_TEST_APPLY_MIGRATIONS=1` for `prepare`. Already applied migrations,
including migration 003's ASR update, are not replayed.

For repeated runs, activate the same environment and reuse the existing stack:

```bash
(
  set -e
  bash scripts/test_stack.sh prepare
  source scripts/test_stack.sh env
  bash scripts/test_stack.sh status
  python -m pytest --collect-only -q
  python -m pytest -q
  bash scripts/test_stack.sh status
  python -m pytest -q
  bash scripts/test_stack.sh status
)
```

On Windows use Git Bash and activate `~/.venvs/modelmesh-tests/Scripts/activate`.
The subshell confines test-only environment variables. Set `TEST_POSTGRES_PORT`
and `TEST_REDIS_PORT` before both helper commands to use other free loopback
ports. Never stop another service to free a port. `status` prints container/image
IDs without credentials; compare them across runs. Pytest never starts Docker,
builds application images, or downloads weights. Reinstall dependencies only when
the requirements change, and retain the pip cache.

`pytest.ini` sets `asyncio_mode = auto` and `testpaths = tests`, so the scripts in the repository root (`test_ws_client.py`, `ws_latency_compare.py`) are not collected.

`tests/conftest.py` generates real protobuf modules into a temporary directory from
the tracked `inference.proto`. Before constructing clients it validates explicit
test opt-in, loopback host, explicit test port, exact database name/number and no
query overrides. Local mode also verifies the dedicated Compose services. These
guards remain active under optimized Python. Redis DB 1 is reset around each test;
never substitute a development service. The GitHub Actions workflow uses fresh
PostgreSQL/Redis service containers, Python 3.11 and the same requirements/schema,
without Compose or model images. It runs on pushes to `dev`/`mm/**` and PRs into
`dev`; push checks and later PR checks are distinct.

<a id="what-the-suite-covers"></a>

## Historical suite snapshot (141-case checkpoint)

| File                           |   Tests | Focus                                                                                                                                                                                                                                                                                                                                                      |
| ------------------------------ | ------: | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `test_consumer_reliability.py` |      21 | Parametrized over both workers. Permanent vs transient errors, retry then success, real error in the failed status, expired payload, exactly one metric per job, reclaim of stale entries, maintenance driven by elapsed time, and one test with a **real Redis**: a pending job from a "ghost" consumer is reclaimed                                      |
| `test_gateway.py`              |      20 | Atomic rate limit, canary selection (numeric highest and lowest, 0% routes stable, boundary roll, single active version, explicit version bypass), `/ready` behaviour, upload at and over the limit, log redaction of `api_key=`, public model reads hide routing, job lookup by authenticated user, octet-stream worker call, one WebSocket oversize test |
| `test_registry.py`             |      15 | Real-database registry: lookup, listing, disabled and unknown models, version and value validation, duplicate registration, admin-only registration, disable                                                                                                                                                                                               |
| `test_auth.py`                 |      13 | Register, login, keys, revoked keys, short passwords, rate-limit enforcement, key limit bounds                                                                                                                                                                                                                                                             |
| `test_canary_guard.py`         |      11 | The pure `decide()` function over many cases, numeric version selection, zero-percent pairs                                                                                                                                                                                                                                                                |
| `test_metrics.py`              |       6 | ClickHouse writer: configured host and port, disabled when unset, one warning per back-off window                                                                                                                                                                                                                                                          |
| `test_asr.py`                  |       5 | Transcription, empty audio, invalid audio becomes a permanent input error, HTTP 400                                                                                                                                                                                                                                                                        |
| `test_doc_ocr.py`              |       4 | Text and confidence, invalid bytes, octet-stream accepted, HTTP 400                                                                                                                                                                                                                                                                                        |
| `test_queue.py`                |       3 | Payload stored before the stream entry, job visible only to its owner                                                                                                                                                                                                                                                                                      |
| `test_ws_client.py`            |       3 | The client script exits with the right status                                                                                                                                                                                                                                                                                                              |
| `test_grpc_transport.py`       |       1 | A 6 MiB WAV payload crosses a real gRPC server and client                                                                                                                                                                                                                                                                                                  |
| `test_test_safety.py`          |      39 | Target guards, rejection before clients, optimized Python, exception cleanup and refusal to delete unexpected data |
| **Total**                      | **141** |                                                                                                                                                                                                                                                                                                                                                            |

Counts are the pytest-collected numbers, so parametrized tests count once per case.

### How the tests are built

- **Heavy dependencies are stubbed.** The worker tests load `consumer.py` and the HTTP apps through `tests/helpers.py` (`load_module_from_path`) with stand-ins for `inference` and `metrics`, so no model weights are needed. This is also why the dormant Kafka modules are not touched.
- **Real services where it matters:** registry, auth, rate limiting and the ghost-consumer reclaim use the real Postgres and Redis. Most consumer tests use an `AsyncMock` Redis.
- Test dependency versions were aligned with the worker images (NumPy 1.26.4, OpenCV headless 4.10.0.84) after an earlier mismatch.

<a id="what-is-not-tested"></a>

## Historical coverage limitations

- **No end-to-end test through real workers.** No test sends a file through the gateway, real Redis, a running worker process and back.
- **The WebSocket path is barely covered.** Only the oversized-payload case is tested, with a stub socket. Authentication, the success path, the gRPC streaming path and the error path (including the internal-URL leak described in [Security](security.md)) have no tests.
- **`PredictStream` has no test.** The only gRPC test is a unary 6 MiB call.
- **ClickHouse is never contacted.** Metric tests use fakes.
- **No coverage of the Kafka modules, the Dockerfiles, the entrypoints, the Kubernetes manifests, or the load test.**
- **No test of `GET /v1/jobs` over HTTP**, of JWT issuance of API keys through the endpoint, or of the "full Redis" failure.
- **Real model behaviour** (OCR accuracy, transcript quality) is not tested; the fixtures are a rendered line of text and two seconds of silence.
- No coverage tool, linter, type checker or security scan is configured. The service-backed pytest CI workflow is `.github/workflows/tests.yml`.

An earlier mutation check (reported in Phase 7) confirmed two key tests fail when the behaviour is removed: dropping the admin check broke the admin test, and removing the 429 branch broke the rate-limit test.

## Test hygiene

Session fixtures snapshot the original seed IDs and complete row states. They
refuse pre-existing users, keys, requests or additional models, then remove only
new IDs with recognizable test identities during teardown, including on test
exceptions. Unexpected data or changed original seeds cause a safe failure rather
than a database reset. PostgreSQL and Redis clients close on teardown. The
`test_test_safety.py` cases cover rejected targets before connectors, optimized
Python, exception cleanup and refusal to delete unexpected data. Real models
remain substituted; these tests make no inference-performance claim.

## The other scripts

### `scripts/smoke_test.sh`

Use only the guarded `modelmesh-smoke` environment described in
[Getting started](getting-started.md#smoke-test). All P02 checks and exact-state
cleanup remain enforced, including bad-upload terminal validation and restoration
on interruption. `--latency N` runs N sequential jobs per model, immediately polls,
then waits at most 100 ms between polls until an absolute 180-second job deadline.
It reports successful raw seconds and linear p50/p95/p99, count, min/max/mean/spread;
unsuccessful durations are separate and fail the run. Fixture paths remain under
`fixtures/`; no generated files are committed. The admin check uses the isolated
Compose gateway and is not a Kubernetes smoke command.

### Reported smoke and latency results (author-reported, not reproduced)

| Point                   | OCR p95 (s) | ASR p95 (s) | Notes                                                                                                                          |
| ----------------------- | ----------: | ----------: | ------------------------------------------------------------------------------------------------------------------------------ |
| Baseline (Phase 0 to 6) |      16.665 |       2.142 | Before reliability and metrics fixes; Compose timing included synchronous ClickHouse metric retry logging, removed in Phase 10 |
| Phase 8                 |      18.493 |       2.268 |                                                                                                                                |
| Phase 10                |       2.118 |       2.120 | `--latency 5`                                                                                                                  |
| Phase 11                |       2.154 |       2.118 | `--latency 5`                                                                                                                  |

Do not read the later numbers as a performance improvement: different sample sizes (20 vs 5), one tiny fixture each, a 2-second polling floor, and a baseline that included a since-fixed overhead. They show only that nothing got worse than the 25% regression gate allowed.

Other reported figures: an invalid image failed in about 92 seconds before the reliability work and about 3 seconds after; a successful OCR job took 2.04 s and an ASR job 4.06 s in the first baseline.

### `load-test.yml` and `ws_latency_compare.py`

Use the current procedure above. The historical root `http-report.json` contains
2,250 requests: OCR 376 HTTP 401 + 384 HTTP 422; ASR 392 HTTP 401 + 372 HTTP 422;
listing 726 HTTP 200. **Zero inference requests were accepted.** Its p50 2 ms,
p95 4 ms and p99 29 ms cannot describe accepted inference or model throughput.
The artifact is preserved unchanged. Older positional-key socket commands and
in-place registry mutations are superseded by the private-key scratch-row CLI.

### `test_ws_client.py` and `test_ws_client.html`

Reference WebSocket clients, described in [API](api.md#websocket-v1wsinfermodel_name).

## Original project history (distinct phase numbering)

Full-suite counts reported at the end of each phase: 20 passed and 1 expected failure (Phase 7), 43 (Phase 8), 54 (Phase 9), 64 (Phase 10), 75 (Phase 11), **102** after the review follow-up (reproduced here). The run before any hardening had 20 failing tests and 1 passing, caused by an asyncio loop mismatch, tests assuming a running database backend, and a module-name collision.
