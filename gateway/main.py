import asyncio
from contextlib import asynccontextmanager, suppress, aclosing
import json
import logging
import os
import time
import random
import re
from uuid import UUID
from asyncpg import PostgresError

import httpx
from fastapi import FastAPI, Depends, HTTPException, UploadFile, File, Header, WebSocket, WebSocketDisconnect, Request

from db import database, redis, connect, disconnect
from auth import (
    hash_password,
    verify_password,
    create_access_token,
    create_api_key,
    decode_token,
    verify_api_key,
    verify_admin_key,
    lookup_key,
    ApiKeyRecord,
    list_api_keys,
    revoke_api_key,
)
from rate_limit import check_rate_limit, check_auth_limit, positive_policy
import registry
from versioning import select_stable_and_canary, AmbiguousVersions, version_number
from job_queue import enqueue_job, enqueue_idempotent, replay_job, request_identity, get_job_status as _get_job_status
from grpc_client import call_worker_grpc
from upload_limits import UploadBodyLimit
from redis.exceptions import ConnectionError as RedisConnectionError, TimeoutError as RedisTimeoutError, ResponseError
from queue_store import QueueConfig, QueueError, QueueFull, CapacityRisk, UnknownOutcome, IdempotencyConflict, expected_redis_error, memory_headroom, sweep_expired
from schemas import (
    UserCreate,
    LoginRequest,
    TokenResponse,
    ApiKeyCreate,
    ApiKeyResponse,
    ApiKeyListItem,
    ModelRegistration,
    ModelUpdate,
)

async def expiry_loop(client):
    offset = 0
    while True:
        try:
            async with asyncio.timeout(5):
                offset = await sweep_expired(client, offset)
        except QueueError:
            logger.warning("Queue expiry unavailable")
        except (RedisConnectionError, RedisTimeoutError, ResponseError) as exc:
            if not expected_redis_error(exc):
                raise
            logger.warning("Queue expiry unavailable")
        except TimeoutError:
            logger.warning("Queue expiry pass timed out")
        await asyncio.sleep(1)


@asynccontextmanager
async def lifespan(application):
    application.state.queue_config = QueueConfig.from_env()
    for name, default in [('MAX_ACTIVE_KEYS_PER_USER', 5), ('USER_INFER_RPM', 1000), ('REGISTER_RPM', 10), ('LOGIN_RPM', 30)]:
        positive_policy(name, default)
    task = None
    client = httpx.AsyncClient(timeout=30.0, follow_redirects=False)
    application.state.http_client = client
    try:
        await connect()
        task = asyncio.create_task(expiry_loop(redis))
        application.state.expiry_task = task
        yield
    finally:
        try:
            if task is not None:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
        finally:
            try:
                await client.aclose()
            finally:
                await disconnect()


app = FastAPI(title="ModelMesh Gateway", version="1.0.0", lifespan=lifespan)
MAX_UPLOAD_BYTES = int(os.getenv("MAX_UPLOAD_BYTES", "10485760"))
app.add_middleware(UploadBodyLimit, max_file_bytes=MAX_UPLOAD_BYTES, paths=('/v1/infer/',))
WS_AUTH_TIMEOUT = 5.0
WS_UPLOAD_TIMEOUT = 30.0
WS_RESULT_TIMEOUT = 65.0
logger = logging.getLogger(__name__)
_bcrypt_slots = asyncio.Semaphore(4)


async def _bcrypt(function, *args):
    async with _bcrypt_slots:
        task = asyncio.create_task(asyncio.to_thread(function, *args))
        try:
            return await asyncio.shield(task)
        finally:
            if not task.done():
                try:
                    await asyncio.shield(task)
                except Exception:
                    pass


async def _auth_db(operation):
    try:
        return await operation
    except (PostgresError, OSError):
        raise HTTPException(503, 'Authentication service unavailable') from None


async def _auth_throttle(request, operation):
    peer = request.client.host if request.client else 'unknown'
    try:
        await check_auth_limit(redis, operation, peer)
    except (RedisConnectionError, RedisTimeoutError, ResponseError) as exc:
        if not expected_redis_error(exc):
            raise
        raise HTTPException(503, 'Authentication service unavailable', headers={'Retry-After': '1'}) from None


class _ApiKeyAccessLogFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if record.name.startswith("uvicorn.") and isinstance(args, tuple):
            record.args = tuple(
                re.sub(r"([?&]api_key=)[^&\s]+", r"\1[REDACTED]", value)
                if isinstance(value, str)
                else value
                for value in args
            )
        return True


for _logger_name in ("uvicorn.access", "uvicorn.error"):
    _access_logger = logging.getLogger(_logger_name)
    if not any(
        isinstance(f, _ApiKeyAccessLogFilter) for f in _access_logger.filters
    ):
        _access_logger.addFilter(_ApiKeyAccessLogFilter())


# ── helpers ──────────────────────────────────────────────────────────────────


def _jwt_dep():
    """Verify JWT token and return user_id — used for issuing API keys."""
    async def inner(authorization: str | None = Header(None)) -> str:
        if not authorization or not authorization.startswith("Bearer "):
            raise HTTPException(401, "Missing or invalid Authorization header")
        token = authorization.removeprefix("Bearer ").strip()
        user_id = decode_token(token)
        if not user_id:
            raise HTTPException(401, "Invalid or expired token")
        return user_id
    return Depends(inner)


def _queue_http_error(exc):
    if isinstance(exc, IdempotencyConflict):
        return HTTPException(409, "Idempotency key is already bound to a different request")
    if isinstance(exc, UnknownOutcome):
        return HTTPException(503, "Job acceptance could not be confirmed; do not assume rejection")
    if isinstance(exc, QueueFull):
        detail = "Queue capacity reached; try again later"
    elif isinstance(exc, CapacityRisk):
        detail = "Queue temporarily unavailable: insufficient safe capacity"
    else:
        detail = "Queue service unavailable"
    return HTTPException(503, detail, headers={"Retry-After": "1"})


async def _rate_limit(key):
    try:
        await check_rate_limit(key.id, key.rate_limit_per_min, redis, key.user_id)
    except (RedisConnectionError, RedisTimeoutError, ResponseError) as exc:
        if not expected_redis_error(exc):
            raise
        raise HTTPException(503, "Queue service unavailable", headers={"Retry-After": "1"}) from None


async def route_request(endpoint: str, protocol: str, payload: bytes, filename: str = "file", model_name: str = "", client=None):
    if protocol == "http":
        try:
            client = client if client is not None else app.state.http_client
            files = {"file": (filename, payload, "application/octet-stream")}
            resp = await client.post(endpoint, files=files)
            resp.raise_for_status()
            result = resp.json()
            if not isinstance(result, dict):
                raise ValueError
            return result
        except httpx.TimeoutException:
            raise HTTPException(504, 'Inference timed out') from None
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code in {400, 413, 422}:
                raise HTTPException(413 if exc.response.status_code == 413 else 400, 'Invalid input data') from None
            raise HTTPException(502, 'Inference failed') from None
        except httpx.RequestError:
            raise HTTPException(503, 'Inference service unavailable') from None
        except (ValueError, TypeError):
            raise HTTPException(502, 'Invalid worker response') from None
    elif protocol == "grpc":
        return await call_worker_grpc(endpoint, model_name, payload)
    else:
        raise ValueError(f"Unsupported protocol: {protocol}")


async def get_model_with_canary(db, model_name: str):
    """
    Registry-driven canary routing. With two or more active versions, the
    highest numeric version is the canary and the lowest numeric version is
    stable; versions in between receive no traffic. A model with no active
    version is disabled.
    """
    versions = await registry.list_versions(db, model_name)
    if not versions:
        if await registry.model_exists(db, model_name):
            raise HTTPException(503, "Model is currently disabled")
        return None
    if len(versions) == 1:
        return versions[0]
    try:
        stable, canary = select_stable_and_canary(versions)
    except AmbiguousVersions:
        logger.warning('Registry versions require remediation for model %s', model_name)
        raise HTTPException(503, 'Model versions require operator remediation') from None
    roll = random.randint(1, 100)
    return canary if roll <= canary.canary_percent else stable


def _vnum(model) -> int:
    return version_number(model.version)


# ── auth endpoints ────────────────────────────────────────────────────────────

@app.post("/v1/auth/register", tags=["auth"])
async def register(payload: UserCreate, request: Request):
    await _auth_throttle(request, 'register')
    password_hash = await _bcrypt(hash_password, payload.password)
    created = await _auth_db(database.fetch_val(
        "INSERT INTO users (email, password_hash) VALUES (:email, :pw) ON CONFLICT (email) DO NOTHING RETURNING id",
        {"email": payload.email, "pw": password_hash},
    ))
    if created is None:
        raise HTTPException(400, "Email already registered")
    return {"message": "User registered"}


@app.post("/v1/auth/login", response_model=TokenResponse, tags=["auth"])
async def login(payload: LoginRequest, request: Request):
    await _auth_throttle(request, 'login')
    row = await _auth_db(database.fetch_one(
        "SELECT id, password_hash FROM users WHERE email = :email", {"email": payload.email}
    ))
    if not row or not await _bcrypt(verify_password, payload.password, row["password_hash"]):
        raise HTTPException(401, "Invalid credentials")
    token = create_access_token(str(row["id"]))
    return {"access_token": token}


@app.post("/v1/auth/api-keys", response_model=ApiKeyResponse, tags=["auth"])
async def issue_api_key(payload: ApiKeyCreate, user_id=_jwt_dep()):
    raw_key = await _auth_db(create_api_key(database, user_id, payload.rate_limit_per_min))
    return {"key": raw_key, "rate_limit_per_min": payload.rate_limit_per_min}


@app.get('/v1/auth/api-keys', response_model=list[ApiKeyListItem], tags=['auth'])
async def owned_api_keys(user_id=_jwt_dep()):
    return [dict(row) for row in await _auth_db(list_api_keys(database, user_id))]


@app.delete('/v1/auth/api-keys/{key_id}', tags=['auth'])
async def revoke_owned_api_key(key_id: str, user_id=_jwt_dep()):
    try:
        ident = str(UUID(key_id))
    except ValueError:
        raise HTTPException(404, 'API key not found') from None
    if await _auth_db(revoke_api_key(database, user_id, ident)) is None:
        raise HTTPException(404, 'API key not found')
    return {'status': 'revoked'}


# ── inference endpoint ────────────────────────────────────────────────────────

@app.post("/v1/infer/{model_name}", tags=["inference"])
async def infer(
    model_name: str,
    file: UploadFile = File(...),
    version: str | None = None,
    key: ApiKeyRecord = Depends(verify_api_key),
    idempotency_key: list[str] | None = Header(None),
):
    await _rate_limit(key)

    identity = None
    if idempotency_key is not None:
        if (len(idempotency_key) != 1 or not 1 <= len(idempotency_key[0]) <= 128
                or any(not 33 <= ord(char) <= 126 for char in idempotency_key[0])):
            raise HTTPException(422, "Idempotency-Key must be one value of 1–128 visible ASCII characters")
    try:
        payload_bytes = await file.read(MAX_UPLOAD_BYTES + 1)
    finally:
        await file.close()
    if len(payload_bytes) > MAX_UPLOAD_BYTES:
        raise HTTPException(413, "Upload exceeds maximum allowed size")
    if idempotency_key is not None:
        identity = request_identity(key.user_id, idempotency_key[0], model_name, version, payload_bytes)
        try:
            replay = await replay_job(redis, identity)
            if replay is not None:
                return replay
        except QueueError as exc:
            raise _queue_http_error(exc) from None

    try:
        if version is None:
            # No version pinned by the caller — apply registry-driven canary routing.
            model = await _registry_db(get_model_with_canary(database, model_name))
        else:
            # Explicit pins bypass canary selection.
            model = await _registry_db(registry.get_model(database, model_name, version))

        if not model:
            raise HTTPException(404, "Unknown model")
        if model.status != "active":
            raise HTTPException(503, "Model is currently disabled")
    except HTTPException:
        if identity:
            try:
                replay = await replay_job(redis, identity)
                if replay is not None:
                    return replay
            except QueueError as exc:
                raise _queue_http_error(exc) from None
        raise

    try:
        if identity:
            return await enqueue_idempotent(redis, model, payload_bytes, key.id, key.user_id, identity)
        job_id = await enqueue_job(redis, model, payload_bytes, key.id, key.user_id)
    except QueueError as exc:
        raise _queue_http_error(exc) from None

    return {
        "job_id": job_id,
        "status": "queued",
        "model": model.name,
        "version": model.version,
    }


@app.get("/v1/jobs/{job_id}", tags=["inference"])
async def get_job_status(job_id: str, key: ApiKeyRecord = Depends(verify_api_key)):
    try:
        result = await _get_job_status(redis, job_id, key.user_id)
    except QueueError as exc:
        raise _queue_http_error(exc) from None
    if not result:
        raise HTTPException(404, "Job not found or expired")
    return result


# ── model registry endpoints ──────────────────────────────────────────────────

def _public_model_dict(model):
    return {
        key: value
        for key, value in vars(model).items()
        if key not in {"endpoint", "worker_name"}
    }


async def _registry_db(operation):
    try:
        return await operation
    except (PostgresError, OSError):
        raise HTTPException(503, 'Registry service unavailable') from None
    except ValueError:
        raise HTTPException(422, 'Invalid combined model configuration') from None


@app.get("/v1/models", tags=["registry"])
async def list_models_endpoint():
    models = await _registry_db(registry.list_models(database))
    return [_public_model_dict(model) for model in models]


@app.get("/v1/models/{name}", tags=["registry"])
async def get_model_endpoint(name: str, version: str = "v1"):
    model = await _registry_db(registry.get_model(database, name, version))
    if not model:
        raise HTTPException(404, "Unknown model")
    return _public_model_dict(model)


@app.post("/v1/models", tags=["registry"])
async def register_model_endpoint(
    payload: ModelRegistration, key: ApiKeyRecord = Depends(verify_admin_key)
):
    try:
        model_id = await registry.register_model(database, **payload.model_dump())
    except registry.RegistryConflict:
        raise HTTPException(409, 'Model version already registered') from None
    except (PostgresError, OSError):
        raise HTTPException(503, 'Registry service unavailable') from None
    return {"id": model_id, "status": "registered"}


@app.patch("/v1/models/{model_id}", tags=["registry"])
async def update_model_endpoint(
    model_id: UUID, payload: ModelUpdate, key: ApiKeyRecord = Depends(verify_admin_key)
):
    updated = await _registry_db(registry.update_model(database, str(model_id), **payload.model_dump(exclude_unset=True)))
    if not updated:
        raise HTTPException(404, "Model not found")
    return {"status": "updated"}


@app.delete("/v1/models/{model_id}", tags=["registry"])
async def disable_model_endpoint(
    model_id: UUID, key: ApiKeyRecord = Depends(verify_admin_key)
):
    if not await _registry_db(registry.disable_model(database, str(model_id))):
        raise HTTPException(404, "Model not found")
    return {"status": "disabled"}


# ── health ────────────────────────────────────────────────────────────────────

@app.get("/health", tags=["ops"])
async def health():
    return {"status": "ok"}


@app.get("/ready", tags=["ops"])
async def ready():
    try:
        async with asyncio.timeout(2):
            await database.fetch_one("SELECT 1")
    except Exception:
        logger.warning("Readiness: Postgres unavailable")
        raise HTTPException(503, "Not ready: Postgres unavailable") from None
    try:
        async with asyncio.timeout(2):
            await redis.ping()
            await memory_headroom(redis, config=getattr(app.state, "queue_config", None))
            task = getattr(app.state, "expiry_task", None)
            if task is not None and task.done():
                raise RuntimeError("expiry task stopped")
        return {"status": "ready"}
    except Exception:
        logger.warning("Readiness: Redis write headroom unavailable")
        raise HTTPException(503, "Not ready: Redis capacity unavailable") from None


# ── WebSocket streaming endpoint ─────────────────────────────────────────────

@app.websocket('/v1/ws/infer/{model_name}')
async def ws_infer(websocket: WebSocket, model_name: str):
    """Authenticate once, accept one complete binary file, return one final result."""
    await websocket.accept()
    disconnected = False
    close_code = 1000
    error = None
    retry_after = None

    async def receive(timeout):
        message = await asyncio.wait_for(websocket.receive(), timeout)
        if message['type'] == 'websocket.disconnect':
            raise WebSocketDisconnect(message.get('code', 1000))
        return message

    async def execute(model, data):
        if model.protocol == 'grpc' and model.supports_streaming:
            from grpc_client import stream_worker_grpc
            async def chunks():
                yield data, 1, True
            async with aclosing(stream_worker_grpc(model.endpoint, model.name, chunks())) as results:
                async for result in results:
                    if result.get('is_final') is True and isinstance(result.get('text'), str):
                        return {'partial': result['text'], 'confidence': 0.0, 'is_final': True}
                    raise HTTPException(502, 'Invalid worker response')
            raise HTTPException(502, 'Missing final worker response')
        result = await route_request(model.endpoint, model.protocol, data,
                                     model_name=model.name, client=app.state.http_client)
        return {'result': result, 'is_final': True}

    try:
        api_key = websocket.query_params.get('api_key')
        if api_key is not None:
            if os.getenv('ALLOW_WS_QUERY_KEY', 'true').lower() not in {'1', 'true', 'yes'}:
                raise HTTPException(401, 'First-frame authentication required')
        else:
            try:
                message = await receive(WS_AUTH_TIMEOUT)
                text = message.get('text', '')
                if not isinstance(text, str) or len(text.encode('utf-8')) > 4096:
                    raise ValueError
                auth = json.loads(text)
                api_key = auth.get('api_key') if isinstance(auth, dict) else None
            except (TimeoutError, ValueError, TypeError):
                raise HTTPException(401, 'Invalid authentication message') from None
        if not isinstance(api_key, str) or not api_key or len(api_key) > 4096:
            raise HTTPException(401, 'Missing or invalid API key')
        key = await _auth_db(lookup_key(database, api_key))
        if key is None:
            raise HTTPException(401, 'Invalid API key')
        await _rate_limit(key)
        model = await _auth_db(registry.get_model(
            database, model_name, websocket.query_params.get('version', 'v1')))
        if model is None:
            raise HTTPException(404, 'Unknown model')
        if model.status != 'active':
            raise HTTPException(503, 'Model is currently disabled')
        await asyncio.wait_for(websocket.send_json(
            {'status': 'ready', 'model': model.name, 'protocol': model.protocol}), WS_AUTH_TIMEOUT)
        message = await receive(WS_UPLOAD_TIMEOUT)
        data = message.get('bytes')
        if data is None or not data:
            raise HTTPException(400, 'Invalid input data')
        if len(data) > MAX_UPLOAD_BYTES:
            raise HTTPException(413, 'File too large')
        inference = asyncio.create_task(execute(model, data))
        following = asyncio.create_task(receive(WS_RESULT_TIMEOUT))
        try:
            done, _ = await asyncio.wait({inference, following}, timeout=WS_RESULT_TIMEOUT,
                                         return_when=asyncio.FIRST_COMPLETED)
            if following in done:
                await following
                raise HTTPException(400, 'Only one binary file is accepted')
            if inference not in done:
                raise TimeoutError
            await asyncio.wait_for(websocket.send_json(await inference), WS_AUTH_TIMEOUT)
        finally:
            inference.cancel()
            following.cancel()
            for task in (inference, following):
                with suppress(asyncio.CancelledError, WebSocketDisconnect, HTTPException, TimeoutError):
                    await task
    except WebSocketDisconnect:
        disconnected = True
    except HTTPException as exc:
        close_code = {401: 4401, 404: 4404, 429: 4429, 503: 4503,
                      413: 1009, 400: 1007, 422: 1007}.get(exc.status_code, 1011)
        error = {401: 'Authentication failed', 404: 'Unknown model',
                 429: 'Rate limit exceeded', 503: 'Inference service unavailable',
                 413: 'Input limit exceeded', 400: 'Invalid input data',
                 422: 'Invalid input data', 504: 'Inference timed out'}.get(
                     exc.status_code, 'Inference failed')
        if exc.status_code == 429:
            retry_after = max(1, int((exc.headers or {}).get('Retry-After', '1')))
    except TimeoutError:
        close_code, error = 1008, 'Inference connection timed out'
    except Exception:
        close_code, error = 1011, 'Inference failed'
    finally:
        if not disconnected:
            try:
                if error is not None:
                    response = {'error': error}
                    if retry_after is not None:
                        response['retry_after'] = retry_after
                    await asyncio.wait_for(websocket.send_json(response), WS_AUTH_TIMEOUT)
                await asyncio.wait_for(websocket.close(code=close_code), WS_AUTH_TIMEOUT)
            except (WebSocketDisconnect, RuntimeError, OSError, TimeoutError):
                pass
