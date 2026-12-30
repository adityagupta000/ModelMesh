# Getting started

From a fresh clone to a first inference, with Docker Compose (the main path) or minikube. Configuration, monitoring and troubleshooting are in [Operations](operations.md).

## Prerequisites

| Need                                 | For                                                                                                                           |
| ------------------------------------ | ----------------------------------------------------------------------------------------------------------------------------- |
| Docker with the Compose plugin       | Running the stack                                                                                                             |
| About 10 GB of free disk             | Images: PyTorch (CPU) plus the EasyOCR and Whisper weights, which are **downloaded at image build time**                      |
| `curl` and `jq`                      | The manual HTTP examples                                                                                               |
| Several GiB of free memory           | The OCR and ASR containers each reported about 1.1 to 1.2 GiB at rest (see [Operations](operations.md#resource-sizing))       |
| Python 3.11 with Bash (including Git Bash) | Tests and smoke client; reuse the environment from [Testing](testing.md#running-the-tests) |
| minikube and `kubectl`               | The Kubernetes path only                                                                                                      |

**Expect the first build on a new builder to be slow.** On the author's Windows laptop the first `docker compose up --build` took about **51 minutes**. Later starts take seconds.

## Run with Docker Compose

For an existing RDB-only Redis volume, first follow the [verified backup, separate restore and live AOF transition](operations.md#existing-rdb-only-installations). Do not recreate it with changed AOF flags or delete its data.

For a new local installation, create private configuration without printing values:

```bash
umask 077
python - <<'PY'
from pathlib import Path
import os, secrets
path = Path('.env')
if not path.exists():
    path.write_text(Path('.env.example').read_text())
text = path.read_text()
for name in ('JWT_SECRET', 'POSTGRES_PASSWORD'):
    if name + '=\n' in text:
        text = text.replace(name + '=\n', name + '=' + secrets.token_urlsafe(48) + '\n')
path.write_text(text)
os.chmod(path, 0o600)
PY
docker compose config --quiet
docker compose build gateway doc-ocr-worker asr-worker
docker compose up -d --no-build --wait
curl -s http://127.0.0.1:8000/ready
```

`JWT_SECRET` and `POSTGRES_PASSWORD` are required; the signing value must contain
at least 32 UTF-8 bytes and must not be a placeholder. The same URL-safe password
feeds PostgreSQL and the gateway URL. For an existing volume, supply the current
role password first: generating a new environment value does not rotate a database
role. Never delete a volume to resolve a credential mismatch. Keep `.env` variants
private; `.env.example` contains empty required values only.

| Task                           | Command                                                                                       |
| ------------------------------ | --------------------------------------------------------------------------------------------- |
| Start again later              | `docker compose up -d`                                                                        |
| Stop, keep data                | `docker compose stop` / `docker compose start`                                                |
| Remove containers, keep data   | `docker compose down`                                                                         |
| Remove containers **and data** | `docker compose down -v` (deletes the Postgres and Redis volumes; do not do this by accident) |
| Logs                           | `docker compose logs -f gateway`                                                              |

What starts:

| Service             | Host ports                |
| ------------------- | ------------------------- |
| `gateway`           | 127.0.0.1:8000            |
| `doc-ocr-worker`    | 127.0.0.1:8001 (HTTP), 127.0.0.1:50051 (gRPC) |
| `asr-worker`        | 127.0.0.1:8002 (HTTP), 127.0.0.1:50052 (gRPC) |
| `postgres`, `redis` | not published             |

The loopback worker ports are published for local debugging and are **unauthenticated**; see [Security](security.md). `db/init.sql` runs only when the Postgres volume is **empty**; if you had an older volume, apply `migrations/*.sql` by hand ([Data stores](data-stores.md#when-the-schema-is-applied)). The ClickHouse metrics store is not part of Compose, so metrics are off.

## Cached images and local worker execution

BuildKit keeps pip downloads in an architecture-specific cache and apt lists and
archives in locked caches. Model downloads are cached separately, then copied into
regular image files under the non-root runtime home before any proto or application
source is copied. A new builder still needs dependencies and weights; a base-tag
metadata lookup alone does not mean image bytes were downloaded again. Keep caches
and compatible volumes. Routine starts use `docker compose up -d --no-build --wait`;
a source change needs a normal cached build of the affected service first.

All application images run as UID 10001. Generated `inference_pb2.py`,
`inference_pb2_grpc.py` and the type stub are built into each image; startup does not
compile protobuf. The default Whisper `tiny` model and English EasyOCR files load
offline from `/home/modelmesh/.cache/whisper` and
`/home/modelmesh/.EasyOCR/model`, respectively. Other explicit `WHISPER_MODEL`
values retain normal behavior and need separate provisioning or a network download;
the offline guarantee applies only to the default model.

For explicit host development in a worker-specific environment with its model
requirements installed, run adapters from the repository root with the workers
namespace on the import path (ordinary pytest does not install model libraries):

```bash
PYTHONPATH="$PWD:$PWD/workers" python workers/asr/consumer.py
PYTHONPATH="$PWD:$PWD/workers" python workers/doc_ocr/consumer.py
```

These worker host commands need the repository root and workers directory on the import path, plus FFmpeg/ffprobe for ASR. They require the appropriate `REDIS_URL` and worker configuration. Both
adapters import `shared.consumer` and `shared.metrics`; `WORKER_NAME` overrides
remain supported. The unused Kafka alternative and aiokafka dependency are retired.

## Create sample files

The smoke test and load test expect two files in `fixtures/`, which is git-ignored and not shipped. This creates them (needs Pillow 10.1 or newer, tested with 10.3):

```bash
mkdir -p fixtures
python - <<'EOF'
from PIL import Image, ImageDraw, ImageFont
img = Image.new("RGB", (900, 200), "white")
ImageDraw.Draw(img).text((30, 60), "HELLO MODELMESH 12345", fill="black",
                         font=ImageFont.load_default(size=56))
img.save("fixtures/sample_document.jpg")
import wave
with wave.open("fixtures/sample_audio.wav", "wb") as w:
    w.setnchannels(1); w.setsampwidth(2); w.setframerate(16000)
    w.writeframes(b"\x00\x00" * 16000 * 2)      # 2 s of silence
EOF
```

The audio is silence, so ASR returns empty text: it tests the plumbing, not transcription quality. Use a short real speech `.wav` if you want to see a transcript.

## Your first requests

```bash
BASE=http://localhost:8000

# Register and log in
curl -s -X POST $BASE/v1/auth/register -H 'Content-Type: application/json' \
  -d '{"email":"me@example.com","password":"a-long-password"}'
JWT=$(curl -s -X POST $BASE/v1/auth/login -H 'Content-Type: application/json' \
  -d '{"email":"me@example.com","password":"a-long-password"}' | jq -r .access_token)

# Create an API key (shown once; keep it)
API_KEY=$(curl -s -X POST $BASE/v1/auth/api-keys -H "Authorization: Bearer $JWT" \
  -H 'Content-Type: application/json' -d '{"rate_limit_per_min":100}' | jq -r .key)

# See the models (no auth needed)
curl -s $BASE/v1/models | jq

# Submit a document, then poll the job
JOB=$(curl -s -X POST $BASE/v1/infer/doc-ocr -H "Authorization: Bearer $API_KEY" \
  -F "file=@fixtures/sample_document.jpg" | jq -r .job_id)
sleep 3
curl -s $BASE/v1/jobs/$JOB -H "Authorization: Bearer $API_KEY" | jq
```

Expected shape of the finished job: `{"job_id": "…", "status": "success", "result": {"text": "HELLO MODELMESH 12345", "avg_confidence": …, "line_count": 1}}` (the exact text depends on OCR). Full contract: [API](api.md).

### The same over a WebSocket

```bash
pip install websockets
export BASE API_KEY
python test_ws_client.py asr fixtures/sample_audio.wav
python test_ws_client.py doc-ocr fixtures/sample_document.jpg
```

The client requires ready before sending one whole binary file, allows 70 seconds for the result, prints the final result and `FINAL_RESULT=yes` on success, and exits non-zero on any error or timeout. It uses `BASE` (default `http://localhost:8000`) and maps HTTP/HTTPS to WS/WSS and authenticates in the first JSON frame, without a credential-bearing URL.

## Becoming an admin

Registering, updating or disabling models needs an admin API key. There is **no API** to create one; promote a key in the database. With Compose:

```bash
docker compose exec -T postgres psql -U user -d modelmesh -c \
  "UPDATE api_keys SET is_admin = TRUE WHERE key_hash = encode(digest('$API_KEY','sha256'),'hex');"
```

Then `Authorization: Bearer $API_KEY` works on `POST/PATCH/DELETE /v1/models`. Keep admin keys out of shell history, shared logs and command-line arguments.

## Smoke test

Use the isolated `modelmesh-smoke` Compose project, never the normal application
or pytest project. Create a separate private environment file with the same
required names as `.env.example`, fresh generated credentials, and distinct ports
(for example gateway 18000, OCR HTTP 18001, ASR HTTP 18002 and gRPC 55051/55052).
The private-file generator above can be applied to that file; never copy real
application credentials. Set its path explicitly for every smoke Compose command.

```bash
export MODEL_MESH_SMOKE_PROJECT=modelmesh-smoke
export MODEL_MESH_SMOKE_ENV_FILE="$HOME/.config/modelmesh-smoke/.env"
# Build once on the first run; later starts reuse the existing images and volumes.
docker compose --env-file "$MODEL_MESH_SMOKE_ENV_FILE" -p modelmesh-smoke -f docker-compose.yml build gateway doc-ocr-worker asr-worker
docker compose --env-file "$MODEL_MESH_SMOKE_ENV_FILE" -p modelmesh-smoke -f docker-compose.yml up -d --no-build --wait
export BASE=http://127.0.0.1:18000
bash scripts/smoke_test.sh
bash scripts/smoke_test.sh                 # repeated-run cleanup and reuse proof
```

Generate the sample files above first and activate the existing Python 3.11 test
environment (`tests/requirements.txt` supplies httpx, websockets and Pillow).
`MODEL_MESH_PYTHON` may select that interpreter explicitly. The script verifies
BASE against the actual loopback gateway binding and checks project/volume
ownership before creating a random disposable account. It preserves health,
models, auth, OCR, ASR, both sockets, 429, admin PATCH and mandatory invalid-upload
checks. It restores the exact model description (including NULL), verifies the
original model state, and removes only that run's account and keys on exit or
signals. Cleanup failure makes the run fail; raw client output is withheld.
`--latency N` retains optional client-observed timings, not a throughput measure.

## Run on Kubernetes (minikube)

These manifests target an isolated local minikube profile and trusted local networking. They provide one persistent Redis replica, not high availability. There is no Ingress, TLS, autoscaling or durable ClickHouse. Existing ephemeral Redis data must be drained or backed up/restored before adopting the claim.

Create private input files without printing values, once for a fresh installation (for an existing PVC use its current credentials or a planned rotation):

```bash
umask 077
python - <<'PY'
from pathlib import Path
import os, secrets
folder = Path.home() / '.config' / 'modelmesh-k8s'
folder.mkdir(parents=True, exist_ok=True)
os.chmod(folder, 0o700)
names = ('url', 'postgres-password', 'secret')
if any((folder / name).exists() for name in names):
    raise SystemExit('Private inputs exist; verify them instead of overwriting')
password = secrets.token_urlsafe(48)
values = (f'postgresql://user:{password}@postgres:5432/modelmesh', password, secrets.token_urlsafe(48))
for name, value in zip(names, values):
    path = folder / name
    path.write_text(value)
    os.chmod(path, 0o600)
PY
```

```bash
# Keep credentials/context state private and separate from sanitized evidence.
export MINIKUBE_HOME="$HOME/.config/modelmesh-local-k8s"
export KUBECONFIG="$MINIKUBE_HOME/kubeconfig"
mkdir -p "$MINIKUBE_HOME"
# Reserve this profile for the isolated example; do not reuse an unrelated profile.
minikube start -p modelmesh-p10 --driver=docker --cpus=4 --memory=5120 --keep-context

# Only if matching current images are missing, build once with ordinary caches.
# Do not switch Docker contexts or rebuild already verified images.
docker build -t modelmesh-gateway:latest -f gateway/Dockerfile .
docker build -t modelmesh-doc-ocr:latest -f workers/doc_ocr/Dockerfile .
docker build -t modelmesh-asr:latest -f workers/asr/Dockerfile .
# Existing Compose images may instead be tagged to these same local names.
minikube -p modelmesh-p10 image load modelmesh-gateway:latest modelmesh-doc-ocr:latest modelmesh-asr:latest

kubectl --context=modelmesh-p10 apply -f k8s/namespace.yaml
kubectl --context=modelmesh-p10 label namespace modelmesh modelmesh.phase=P10 --overwrite
kubectl --context=modelmesh-p10 create secret generic db-secret -n modelmesh \
  --from-file=url="$HOME/.config/modelmesh-k8s/url" \
  --from-file=postgres-password="$HOME/.config/modelmesh-k8s/postgres-password"
kubectl --context=modelmesh-p10 create secret generic jwt-secret -n modelmesh \
  --from-file=secret="$HOME/.config/modelmesh-k8s/secret"
# Apply the claim first; Redis uses Recreate and one RWO data path.
kubectl --context=modelmesh-p10 apply -f k8s/redis/pvc.yaml
kubectl --context=modelmesh-p10 apply -f k8s/redis/service.yaml -f k8s/redis/deployment.yaml
kubectl --context=modelmesh-p10 apply -f k8s/postgres/
kubectl --context=modelmesh-p10 apply -f k8s/gateway/deployment.yaml -f k8s/gateway/service.yaml
kubectl --context=modelmesh-p10 apply -f k8s/clickhouse/
kubectl --context=modelmesh-p10 apply -f k8s/workers/
kubectl --context=modelmesh-p10 -n modelmesh rollout status deployment/redis --timeout=180s
kubectl --context=modelmesh-p10 -n modelmesh rollout status deployment/doc-ocr-worker --timeout=360s
kubectl --context=modelmesh-p10 -n modelmesh rollout status deployment/asr-worker --timeout=360s
kubectl --context=modelmesh-p10 -n modelmesh get pods,pvc
kubectl --context=modelmesh-p10 -n modelmesh exec deployment/redis -- redis-cli CONFIG GET appendonly appendfsync maxmemory maxmemory-policy dir
kubectl --context=modelmesh-p10 -n modelmesh exec deployment/redis -- redis-cli INFO persistence
# Verify the actual table after initialization; deployment availability is insufficient.
kubectl --context=modelmesh-p10 -n modelmesh exec deployment/clickhouse -- clickhouse-client --query 'SHOW CREATE TABLE request_metrics'
kubectl --context=modelmesh-p10 -n modelmesh port-forward svc/gateway 8000:8000 --address=127.0.0.1
```

Notes:

- `db-secret` must contain `url` (gateway DATABASE_URL) and `postgres-password` (PostgreSQL role password); `jwt-secret` must contain `secret` (gateway JWT_SECRET), all in namespace `modelmesh`. Private copies at `k8s/secrets.yaml` and `k8s/gateway/jwt-secret.yaml` are ignored and must not be reapplied accidentally. The commands above avoid those files and never place values in argv.

- Application images use `imagePullPolicy: Never`; load the actual current images into this exact profile. Tagging an existing verified image does not rebuild it or switch weights.
- The current isolated verification measured 4GiB node-limit saturation and API stalls. A 5GiB effective node limit allowed rollout with unchanged worker resource limits. Budget additional host/backend memory for other stacks; this is not a universal sizing guarantee. Startup probes separate up to 300 seconds of model initialization from liveness.
- PostgreSQL and Redis each request a 1Gi local claim. Redis pod replacement retains its claim; deleting the profile, PVC or underlying node storage can still destroy data. ClickHouse has no persistent data volume.
- The first worker pods take a while: readiness probes begin after 30 s, and model loading is slow on 2 CPUs.
- Admin promotion on Kubernetes uses `kubectl --context=modelmesh-p10 exec` into the Postgres pod with the same SQL as above.

Scale a worker with `kubectl --context=modelmesh-p10 scale deployment doc-ocr-worker -n modelmesh --replicas=3`; replicas share the consumer group.

## Run the tests

See [Testing](testing.md#running-the-tests). Reuse the isolated test environment and run `bash scripts/test_stack.sh prepare`, then `source scripts/test_stack.sh env` inside a test subshell before `python -m pytest -q`. This supplies explicit test-only signing and database configuration without using the operator's `.env`.

## Load test

`load-test.yml` is an Artillery scenario (5, 20 then 100 requests per second against OCR, ASR and `GET /v1/models`). It reads API keys from `load-test-vars.csv`, which is git-ignored and was not exported; create it with a header `apiKey` and one key per row. With the default rate limit of 60 per minute per key, a run at these rates will mostly measure `429` responses unless the keys have high limits. The only recorded baseline measured gateway **enqueue** latency (p50 2 ms, p95 4 ms) for accepted requests, not end-to-end inference.


## Direct input policies

Compose and the three application deployment manifests use the same defaults:
`MAX_UPLOAD_BYTES=10485760`, OCR `MAX_IMAGE_PIXELS=16000000`, ASR
`MAX_AUDIO_SECONDS=300`, and `MAX_STREAM_CHUNKS=64`. Multipart requests allow
64 KiB overhead beyond the file cap, including extra fields. `ALLOW_WS_QUERY_KEY`
starts true for old clients; migrate to first-frame authentication before setting
it false. See [API](api.md#websocket-v1wsinfermodel_name) for closes, deadlines,
full-file semantics and cancellation limits. No TLS layer is supplied.

Rebuild the affected application images after source/configuration changes; keep
compatible database containers, model files and build caches. This phase has no
schema migration. Rollback switches matching prior images after direct requests
finish and queued work is drained/reconciled; preserve volumes and credentials.
Older socket clients remain compatible while the query switch is enabled, but
older servers cannot accept first-frame-only credentials. Each worker still has
separate HTTP, gRPC and consumer processes and can hold three model copies.
