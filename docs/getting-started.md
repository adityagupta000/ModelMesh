# Getting started

From a fresh clone to a first inference, with Docker Compose (the main path) or minikube. Configuration, monitoring and troubleshooting are in [Operations](operations.md).

## Prerequisites

| Need                                                      | For                                                                                                      |
| --------------------------------------------------------- | -------------------------------------------------------------------------------------------------------- |
| Docker with the Compose plugin                            | Running the stack                                                                                        |
| Disk for base/dependency/model layers and build caches    | Images: PyTorch (CPU) plus the EasyOCR and Whisper weights, which are **downloaded at image build time** |
| `curl` and `jq`                                           | The manual HTTP examples                                                                                 |
| Memory for simultaneous model processes and data services | Measure actual model peaks and concurrent services (see [Operations](operations.md#resource-sizing))     |
| Python 3.11 with Bash (including Git Bash)                | Tests and smoke client; reuse the environment from [Testing](testing.md#running-the-tests)               |
| minikube and `kubectl`                                    | The Kubernetes path only                                                                                 |

A fresh builder downloads missing layers, dependencies and default model weights. No controlled cold-build duration is established. Repeated starts reuse existing images and compatible volumes. See the [results ledger](local-verification-results.md) for measured environments; cached builds are not cold-build baselines.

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

| Service             | Host ports                                    |
| ------------------- | --------------------------------------------- |
| `gateway`           | 127.0.0.1:8000                                |
| `doc-ocr-worker`    | 127.0.0.1:8001 (HTTP), 127.0.0.1:50051 (gRPC) |
| `asr-worker`        | 127.0.0.1:8002 (HTTP), 127.0.0.1:50052 (gRPC) |
| `postgres`, `redis` | not published                                 |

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

Use [scripts/make_fixtures.py](../scripts/make_fixtures.py) with Pillow from the test environment. The generator requires a **new** output directory and refuses overwrite:

```bash
python scripts/make_fixtures.py --output fixtures
```

If `fixtures/` already exists, preserve it and generate into another new private directory; adjust manual client paths. Smoke and Artillery use root fixture paths, so inspect existing hashes instead of replacing them. The manifest records byte lengths, hashes, Pillow version and generator digest. Silence audio exercises the plumbing and does not establish transcript accuracy.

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

Expected shape of the finished job: `{"job_id": "…", "status": "success", "result": {"text": "HELLO", "avg_confidence": …, "line_count": 1}}` (the exact text depends on OCR). Full contract: [API](api.md).

### The same over a WebSocket

```bash
python -m pip check
export BASE API_KEY
python test_ws_client.py asr fixtures/sample_audio.wav
python test_ws_client.py doc-ocr fixtures/sample_document.jpg
```

The client requires ready before sending one whole binary file, allows 70 seconds for the result, prints the final result and `FINAL_RESULT=yes` on success, and exits non-zero on any error or timeout. It uses `BASE` (default `http://localhost:8000`) and maps HTTP/HTTPS to WS/WSS and authenticates in the first JSON frame, without a credential-bearing URL.

## Becoming an admin

Registering, updating or disabling models needs an admin API key. There is **no API** to create one; promote a key in the database. With Compose:

```bash
# KEY_ID is the nonsecret UUID from your owner key listing, not the raw key.
docker compose exec -T postgres psql -X -v ON_ERROR_STOP=1 -U user -d modelmesh \
  -v key_id="$KEY_ID" <<'SQL'
UPDATE api_keys SET is_admin = TRUE WHERE id = :'key_id'::uuid RETURNING id;
SQL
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

Follow the guarded private-key/preflight and safe override commands in [Testing](testing.md#current-phase-11-procedure). Do not rotate keys to bypass quotas. The default load schedule is an overload workload, not a routine smoke test. The old root Artillery report accepted no inference; its aggregate timings cannot describe accepted enqueue or model latency.

## Direct input policies

Compose and the three application deployment manifests use the same defaults:
`MAX_UPLOAD_BYTES=10485760`, OCR `MAX_IMAGE_PIXELS=16000000`, ASR
`MAX_AUDIO_SECONDS=300`, and `MAX_STREAM_CHUNKS=64`. Multipart requests allow
64 KiB overhead beyond the file cap, including extra fields. `ALLOW_WS_QUERY_KEY`
starts true for old clients; migrate to first-frame authentication before setting
it false. See [API](api.md#websocket-v1wsinfermodel_name) for closes, deadlines,
full-file semantics and cancellation limits. No TLS layer is supplied.

Rebuild affected images after source/build-input changes; restart affected services for environment-only changes; keep
compatible database containers, model files and build caches. This phase has no
schema migration. Rollback switches matching prior images after direct requests
finish and queued work is drained/reconciled; preserve volumes and credentials.
Older socket clients remain compatible while the query switch is enabled, but
older servers cannot accept first-frame-only credentials. Each worker still has
separate HTTP, gRPC and consumer processes and can hold three model copies.

## Tested environment versus prerequisites

The retained CPU campaign records Windows host, Git Bash, Python 3.11.18, Docker Engine 29.10.2, Compose 5.8.1 and PostgreSQL 16.16 / Redis 7.4.12; exact packages/images are in [environment.json](evidence/environment.json). These are tested versions, not minimum supported versions. CI selects Python 3.11, PostgreSQL 16 and Redis 7 from [the workflow](../.github/workflows/tests.yml). There is no independently established minimum Docker/Compose version: the examples require modern Compose health waiting and BuildKit cache mounts. Optional Kubernetes requires kubectl/minikube compatible with the manifests; historical local versions are environment evidence, not a general support promise.

A first installation creates images (if missing), containers, a network and named PostgreSQL/Redis volumes; init SQL applies to empty PostgreSQL only. Existing installations keep their volumes, credentials, image IDs and cached weights. Do not recreate an environment to make it appear fresh. Dependency-only pytest starts PostgreSQL and Redis through the dedicated helper and never builds model images. Safe shutdown is `docker compose stop`; volume deletion is a separate destructive operation, not a troubleshooting step.

### ASR submission and bounded polling

After the account/key commands above, submit audio using the same field:

```bash
JOB=$(curl --fail --silent -X POST "$BASE/v1/infer/asr?version=v1" \
  -H "Authorization: Bearer $API_KEY" -F 'file=@fixtures/sample_audio.wav' | jq -er .job_id)
for attempt in $(seq 1 180); do
  STATE=$(curl --fail --silent "$BASE/v1/jobs/$JOB" -H "Authorization: Bearer $API_KEY") || break
  printf '%s\n' "$STATE" | jq
  STATUS=$(printf '%s' "$STATE" | jq -r .status)
  case "$STATUS" in success|failed) break;; esac
  sleep 1
done
```

The loop is a human walkthrough, not a benchmark. On timeout, preserve the job ID and poll again; do not assume rejection. For retry-safe submission use a stable `Idempotency-Key` with identical bytes/model/pin, as shown in [API](api.md#retrying-a-rest-submission). An empty transcript is valid for silence.

## Verification scope for these instructions

The documentation verification used a detached Git-only clone for private configuration generation, Compose validation, deterministic fixture generation, dependency tests and real guarded smoke against the retained isolated services. Existing application images and weights were reused. The cold-build/new-cluster and destructive backup/restore branches are operator procedures inspected against source/manifests and historical evidence; they were not rerun merely for Markdown changes. No clean-builder timing or new Kubernetes runtime certification is claimed. On Windows, verify file ACLs separately: `chmod` through Python is not a complete Windows private-file ACL policy.

## Restarting a retained isolated profile

Use the existing private `MINIKUBE_HOME`, `KUBECONFIG`, profile, context and Kubernetes version recorded by that installation. Do not substitute the fresh-install paths above, reset the profile or create a replacement cluster to repair management access. First verify the intended profile and preserve PVC identities:

```bash
# PROFILE, CONTEXT and RETAINED_KUBERNETES_VERSION identify your existing installation.
minikube -p "$PROFILE" status
minikube -p "$PROFILE" start --kubernetes-version="$RETAINED_KUBERNETES_VERSION" \
  --wait=all --wait-timeout=180s
kubectl --context="$CONTEXT" -n modelmesh get pods,pvc
# Check original PVC UIDs, workloads, readiness and real requests before use.
minikube -p "$PROFILE" stop
```

These are operator templates, not a newly executed cluster test. A stopped profile can return a nonzero status; distinguish stopped resources from missing credentials. Repair access to the existing profile using the owner's private credential source. Preserve node/PVC identities and stored data, and stop the profile when verification is finished. No deletion or storage reset is part of this procedure.
