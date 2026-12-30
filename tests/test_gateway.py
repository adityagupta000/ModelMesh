import logging
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import main
import registry
from conftest import auth_header
from registry import ModelRecord
from rate_limit import check_rate_limit
import queue_store
from queue_store import QueueConfig, UnknownOutcome, DEADLINES, PAYLOAD_BYTES


pytestmark = pytest.mark.asyncio(scope="session")


async def test_keyed_replay_requires_authentication(client, regular_key):
    first = await client.post('/v1/infer/doc-ocr', headers={**auth_header(regular_key), 'Idempotency-Key': 'auth-check'},
                              files={'file': ('x', b'payload')})
    assert first.status_code == 200
    missing = await client.post('/v1/infer/doc-ocr', headers={'Idempotency-Key': 'auth-check'},
                                files={'file': ('x', b'payload')})
    assert missing.status_code == 401


async def test_account_quota_shared_between_rest_and_websocket(client, db, redis_client, monkeypatch):
    import auth
    import secrets
    ident = str(await db.fetch_val('INSERT INTO users(email,password_hash) VALUES(:e,:p) RETURNING id',
                                  {'e': 'test_'+secrets.token_hex(4)+'@example.com', 'p': auth.hash_password('testpass')}))
    raw = [await auth.create_api_key(db, ident) for _ in range(2)]
    monkeypatch.setenv('USER_INFER_RPM', '2')
    first = await client.post('/v1/infer/doc-ocr', headers=auth_header(raw[0]), files={'file': ('x', b'payload')})
    assert first.status_code == 200
    class Socket:
        query_params = {'api_key': raw[1]}
        def __init__(self): self.sent = []
        async def accept(self): pass
        async def send_json(self, value): self.sent.append(value)
        async def receive(self):
            if getattr(self, 'uploaded', False):
                await asyncio.Event().wait()
            self.uploaded = True
            return {'type': 'websocket.receive', 'bytes': b'payload'}
        async def close(self, **kwargs): pass
    monkeypatch.setattr(main, 'route_request', AsyncMock(return_value={'text': 'stub'}))
    socket = Socket()
    await main.ws_infer(socket, 'doc-ocr')
    assert socket.sent[-1] == {'result': {'text': 'stub'}, 'is_final': True}
    third = await client.post('/v1/infer/doc-ocr', headers=auth_header(raw[1]), files={'file': ('x', b'payload')})
    assert third.status_code == 429
    assert int(await redis_client.get('rl:user:'+ident)) == 3
    from redis.exceptions import ConnectionError
    monkeypatch.setattr(main, 'check_rate_limit', AsyncMock(side_effect=ConnectionError('private')))
    failed = Socket()
    await main.ws_infer(failed, 'doc-ocr')
    assert failed.sent == [{'error': 'Inference service unavailable'}]


class _StubResponse:
    def raise_for_status(self):
        return None

    def json(self):
        return {"ok": True}


class _StubAsyncClient:
    def __init__(self, timeout):
        self.files = None

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def post(self, endpoint, files):
        self.files = files
        return _StubResponse()


@pytest.mark.parametrize("model_name", ["doc-ocr", "asr", "custom-model"])
async def test_route_request_uses_octet_stream(monkeypatch, model_name):
    worker_client = _StubAsyncClient(timeout=30.0)
    monkeypatch.setattr(main.httpx, 'AsyncClient', lambda **kwargs: pytest.fail('per-request client created'))
    result = await main.route_request(
        'http://worker/infer', 'http', b'payload', model_name=model_name, client=worker_client,
    )
    again = await main.route_request(
        'http://worker/infer', 'http', b'payload', model_name=model_name, client=worker_client,
    )
    assert result == again == {'ok': True}
    assert worker_client.files['file'][2] == 'application/octet-stream'



async def test_rate_limit_is_atomic_and_ttl_bounded(redis_client):
    key_id = "phase8-atomic-rate-limit"

    await check_rate_limit(key_id, 2, redis_client)
    ttl = await redis_client.ttl(f"rl:{key_id}")
    assert 0 < ttl <= 60

    await check_rate_limit(key_id, 2, redis_client)
    with pytest.raises(Exception) as exc:
        await check_rate_limit(key_id, 2, redis_client)
    assert getattr(exc.value, "status_code", None) == 429


def _model(version, percent=50, status="active"):
    return ModelRecord(
        id=f"id-{version}",
        name="custom",
        version=version,
        worker_name="custom-worker",
        protocol="http",
        endpoint="http://custom-worker/infer",
        status=status,
        supports_streaming=False,
        canary_percent=percent,
    )


async def test_canary_uses_numeric_highest_and_lowest(monkeypatch, db):
    versions = [_model("v9", 100), _model("v10", 100)]
    monkeypatch.setattr(
        main.registry,
        "list_versions",
        lambda *args, **kwargs: _async_result(versions),
    )
    monkeypatch.setattr(main.random, "randint", lambda start, end: 100)

    result = await main.get_model_with_canary(db, "custom")
    assert result.version == "v10"


async def test_canary_percent_zero_routes_stable(monkeypatch, db):
    versions = [_model("v9", 0), _model("v10", 0)]
    monkeypatch.setattr(
        main.registry,
        "list_versions",
        lambda *args, **kwargs: _async_result(versions),
    )
    monkeypatch.setattr(main.random, "randint", lambda start, end: 100)

    result = await main.get_model_with_canary(db, "custom")
    assert result.version == "v9"


@pytest.mark.parametrize('percent', [0, 1, 99, 100])
async def test_all_inclusive_routing_boundaries(monkeypatch, db, percent):
    versions = [_model('v1', 100), _model('v2', 100), _model('v9', 100), _model('v10', percent)]
    monkeypatch.setattr(main.registry, 'list_versions', lambda *args: _async_result(versions))
    counts = {'v1': 0, 'v10': 0}
    for roll in range(1, 101):
        monkeypatch.setattr(main.random, 'randint', lambda a, b, value=roll: value)
        selected = await main.get_model_with_canary(db, 'custom')
        assert selected.version in counts
        counts[selected.version] += 1
    assert counts == {'v1': 100-percent, 'v10': percent}
    print('P09_ROUTING', {'stable': 'v1', 'canary': 'v10', 'configured_percent': percent,
                        'decisions': sum(counts.values()), 'stable_selections': counts['v1'],
                        'canary_selections': counts['v10'], 'unexpected': 0,
                        'observed_percent': counts['v10'] / sum(counts.values()) * 100,
                        'deviation_percentage_points': abs(counts['v10'] - percent),
                        'method': 'exhaustive deterministic rolls 1..100', 'seed': None,
                        'tolerance_percentage_points': 0, 'result': 'pass',
                        'accepted_jobs': 0, 'completed_jobs': 0, 'successful_executions': 0})


async def test_canary_roll_at_boundary_is_canary(monkeypatch, db):
    versions = [_model("v9", 50), _model("v10", 50)]
    monkeypatch.setattr(
        main.registry,
        "list_versions",
        lambda *args, **kwargs: _async_result(versions),
    )
    monkeypatch.setattr(main.random, "randint", lambda start, end: 50)

    result = await main.get_model_with_canary(db, "custom")
    assert result.version == "v10"


async def test_one_active_canary_version_always_routes_it(monkeypatch, db):
    versions = [_model("v7", 0)]
    monkeypatch.setattr(
        main.registry,
        "list_versions",
        lambda *args, **kwargs: _async_result(versions),
    )

    result = await main.get_model_with_canary(db, "custom")
    assert result.version == "v7"


async def test_explicit_version_bypasses_canary(monkeypatch, client, regular_key):
    calls = []

    async def fake_get_model(db, model_name, version="v1"):
        calls.append((model_name, version))
        return _model(version)

    monkeypatch.setattr(main.registry, "get_model", fake_get_model)

    await client.post(
        "/v1/infer/custom?version=v9",
        headers=auth_header(regular_key),
        files={"file": ("x.jpg", b"\xff\xd8\xff", "image/jpeg")},
    )
    assert calls[-1] == ("custom", "v9")


async def test_disabled_model_name_returns_503(monkeypatch, db):
    async def no_active_versions(db, model_name):
        return []

    async def existing_disabled(db, model_name, version="v1"):
        return _model("v1", status="disabled")

    monkeypatch.setattr(main.registry, "list_versions", no_active_versions)
    monkeypatch.setattr(main.registry, "get_model", existing_disabled)
    monkeypatch.setattr(main.registry, 'model_exists', lambda *args: _async_result(True))

    with pytest.raises(main.HTTPException) as exc:
        await main.get_model_with_canary(db, "custom")
    assert exc.value.status_code == 503
    assert "disabled" in str(exc.value.detail).lower()


async def test_ready_returns_503_when_redis_is_down(monkeypatch, client):
    async def ping_down():
        raise RuntimeError("redis unavailable at internal-host")

    monkeypatch.setattr(main.redis, "ping", ping_down)
    resp = await client.get("/ready")
    assert resp.status_code == 503
    assert "redis" in resp.json()["detail"].lower()
    assert "internal-host" not in resp.json()["detail"]


async def test_ready_does_not_expose_postgres_exception(monkeypatch, client):
    async def database_down(query):
        raise RuntimeError("connection password=private")

    monkeypatch.setattr(main.database, "fetch_one", database_down)
    resp = await client.get("/ready")

    assert resp.status_code == 503
    assert resp.json()["detail"] == "Not ready: Postgres unavailable"
    assert "private" not in resp.json()["detail"]


async def test_ready_returns_200_when_services_are_up(client):
    resp = await client.get("/ready")
    assert resp.status_code == 200


@pytest.mark.parametrize(
    ("logger_name", "message", "args"),
    [
        (
            "uvicorn.access",
            '%s - "%s %s HTTP/%s" %d',
            (
                "127.0.0.1:1234",
                "GET",
                "/v1/infer/asr?api_key=secret-key&version=v1",
                "1.1",
                200,
            ),
        ),
        (
            "uvicorn.error",
            '%s - "WebSocket %s" [accepted]',
            (
                "127.0.0.1:1234",
                "/v1/ws/infer/asr?api_key=secret-key&version=v1",
            ),
        ),
    ],
)
async def test_uvicorn_logs_redact_query_api_keys(logger_name, message, args):
    record = logging.LogRecord(
        logger_name,
        logging.INFO,
        __file__,
        1,
        message,
        args,
        None,
    )
    access_filter = main._ApiKeyAccessLogFilter()

    assert access_filter.filter(record)
    assert "secret-key" not in record.getMessage()
    assert "api_key=[REDACTED]" in record.getMessage()


async def test_upload_over_limit_returns_413(client, regular_key):
    resp = await client.post(
        "/v1/infer/doc-ocr",
        headers=auth_header(regular_key),
        files={"file": ("large.jpg", b"x" * (main.MAX_UPLOAD_BYTES + 1), "image/jpeg")},
    )
    assert resp.status_code == 413


async def test_upload_at_limit_is_accepted(monkeypatch, client, regular_key):
    monkeypatch.setattr(
        main,
        "get_model_with_canary",
        lambda db, name: _async_result(_model("v1")),
    )
    monkeypatch.setattr(
        main,
        "enqueue_job",
        lambda redis, model, payload, api_key_id, owner_id: _async_result("job-limit"),
    )

    resp = await client.post(
        "/v1/infer/doc-ocr",
        headers=auth_header(regular_key),
        files={"file": ("limit.jpg", b"x" * main.MAX_UPLOAD_BYTES, "image/jpeg")},
    )
    assert resp.status_code == 200


async def test_websocket_http_path_closes_on_oversized_payload(monkeypatch):
    monkeypatch.setattr(main, "MAX_UPLOAD_BYTES", 16)
    monkeypatch.setattr(
        main,
        "lookup_key",
        AsyncMock(
            return_value=main.ApiKeyRecord(
                id="key-id",
                user_id="owner-id",
                rate_limit_per_min=100,
            )
        ),
    )
    monkeypatch.setattr(main, "check_rate_limit", AsyncMock())
    monkeypatch.setattr(
        main.registry, "get_model", AsyncMock(return_value=_model("v1"))
    )
    route_request = AsyncMock()
    monkeypatch.setattr(main, "route_request", route_request)

    class WebSocketStub:
        query_params = {"api_key": "test-key", "version": "v1"}

        def __init__(self):
            self.close_code = None

        async def accept(self):
            pass

        async def send_json(self, message):
            pass

        async def receive(self):
            return {"type": "websocket.receive", "bytes": b"x" * 17}

        async def close(self, code):
            self.close_code = code

    websocket = WebSocketStub()
    await main.ws_infer(websocket, "custom")

    assert websocket.close_code == 1009
    route_request.assert_not_awaited()


async def test_public_model_reads_hide_internal_worker_routing(client):
    list_response = await client.get("/v1/models")
    detail_response = await client.get("/v1/models/doc-ocr")

    assert list_response.status_code == 200
    assert detail_response.status_code == 200
    assert all(
        "endpoint" not in model and "worker_name" not in model
        for model in list_response.json()
    )
    assert "endpoint" not in detail_response.json()
    assert "worker_name" not in detail_response.json()


async def test_job_status_lookup_uses_authenticated_user(
    monkeypatch, client, regular_key, regular_user
):
    requested_owners = []

    async def status_lookup(redis, job_id, owner_id):
        requested_owners.append(owner_id)
        return {"job_id": job_id, "status": "success"}

    monkeypatch.setattr(main, "_get_job_status", status_lookup)
    response = await client.get(
        "/v1/jobs/job-1", headers=auth_header(regular_key)
    )

    assert response.status_code == 200
    assert requested_owners == [regular_user["id"]]


async def _async_result(value):
    return value


async def test_actual_http_queue_capacity_503_retry_after_and_polling(
    monkeypatch, client, regular_key, admin_key, redis_client
):
    monkeypatch.setenv("MAX_ACTIVE_JOBS", "2")
    responses = [await client.post("/v1/infer/doc-ocr", headers=auth_header(regular_key),
                 files={"file": ("x", b"job", "application/octet-stream")}) for _ in range(3)]
    assert [r.status_code for r in responses] == [200, 200, 503]
    assert responses[2].json() == {"detail": "Queue capacity reached; try again later"}
    assert responses[2].headers["retry-after"] == "1"
    assert await redis_client.zcard(DEADLINES) == 2
    assert int(await redis_client.get(PAYLOAD_BYTES)) == 6
    assert (await client.get("/ready")).status_code == 200
    job = responses[0].json()["job_id"]
    assert responses[0].json()["status"] == "queued"
    assert responses[0].json()["model"] == "doc-ocr" and responses[0].json()["version"] == "v1"
    own = await client.get(f"/v1/jobs/{job}", headers=auth_header(regular_key))
    foreign = await client.get(f"/v1/jobs/{job}", headers=auth_header(admin_key))
    absent = await client.get("/v1/jobs/absent", headers=auth_header(regular_key))
    assert own.status_code == 200 and own.json()["status"] == "queued"
    assert foreign.status_code == absent.status_code == 404
    assert foreign.json() == absent.json()
    assert "payload" not in own.json()


async def test_actual_oom_readiness_and_quota_503_while_polling_still_works(
    monkeypatch, client, regular_key, regular_user, fault_redis
):
    await fault_redis.hset("job:retained", mapping={"owner": regular_user["id"], "phase": "terminal",
                          "state": json.dumps({"job_id": "retained", "status": "success", "result": {}})})
    monkeypatch.setattr(main, "redis", fault_redis)
    await fault_redis.config_set("maxmemory", 1024 * 1024)
    assert await fault_redis.ping()
    assert (await client.get("/health")).status_code == 200
    assert (await client.get("/ready")).status_code == 503
    response = await client.post("/v1/infer/doc-ocr", headers=auth_header(regular_key), files={"file": ("x", b"x")})
    assert response.status_code == 503
    assert response.headers["retry-after"] == "1"
    assert response.json() == {"detail": "Queue service unavailable"}
    retained = await client.get("/v1/jobs/retained", headers=auth_header(regular_key))
    assert retained.status_code == 200 and retained.json()["status"] == "success"
    assert await fault_redis.zcard(DEADLINES) == 0


async def test_unknown_admission_outcome_is_not_reported_as_definite_refusal(monkeypatch, client, regular_key):
    monkeypatch.setattr(main, "enqueue_job", AsyncMock(side_effect=UnknownOutcome("admission_reply_lost")))
    response = await client.post("/v1/infer/doc-ocr", headers=auth_header(regular_key), files={"file": ("x", b"x")})
    assert response.status_code == 503
    assert response.json() == {"detail": "Job acceptance could not be confirmed; do not assume rejection"}
    assert "retry-after" not in response.headers


async def test_programming_failure_is_not_disguised_as_backpressure(monkeypatch, client, regular_key):
    monkeypatch.setattr(main, "enqueue_job", AsyncMock(side_effect=ValueError("programming failure")))
    with pytest.raises(ValueError, match="programming failure"):
        await client.post("/v1/infer/doc-ocr", headers=auth_header(regular_key), files={"file": ("x", b"x")})


async def test_gateway_restart_resolves_overdue_jobs_and_awaits_shutdown(monkeypatch, fault_redis):
    from fastapi import FastAPI
    monkeypatch.setattr(main, "redis", fault_redis)
    connect, disconnect = AsyncMock(), AsyncMock()
    monkeypatch.setattr(main, "connect", connect)
    monkeypatch.setattr(main, "disconnect", disconnect)
    application = FastAPI(lifespan=main.lifespan)
    async with application.router.lifespan_context(application):
        first_task = application.state.expiry_task
    assert first_task.done()
    await queue_store.admit_job(fault_redis, "restart-overdue", "owner", "absent-worker", "model", "custom", "v1", "key", b"x")
    await fault_redis.hset("job:restart-overdue", "deadline", 1)
    await fault_redis.zadd(DEADLINES, {"restart-overdue": 1})
    observed = asyncio.Event()
    attempts = []
    original = queue_store.sweep_expired
    async def sweep(client, offset=0):
        if client is fault_redis:
            attempts.append(1)
            if len(attempts) == 1:
                raise main.RedisConnectionError("injected availability failure")
        result = await original(client, offset)
        if client is fault_redis and await client.hget("job:restart-overdue", "phase") == b"terminal":
            observed.set()
        return result
    monkeypatch.setattr(main, "sweep_expired", sweep)
    async with application.router.lifespan_context(application):
        async with asyncio.timeout(3):
            await observed.wait()
        assert (await queue_store.read_job(fault_redis, "restart-overdue", "owner"))["error"] == "Job deadline exceeded"
    assert application.state.expiry_task.done()
    assert connect.await_count == disconnect.await_count == 2
    assert len(attempts) >= 2
    assert await fault_redis.zcard(DEADLINES) == 0
    assert int(await fault_redis.get(PAYLOAD_BYTES)) == 0


async def test_disconnect_closes_redis_even_if_postgres_close_fails(monkeypatch):
    import db as database_module
    postgres = SimpleNamespace(is_connected=True, disconnect=AsyncMock(side_effect=RuntimeError("close failure")))
    redis = SimpleNamespace(aclose=AsyncMock())
    monkeypatch.setattr(database_module, "database", postgres)
    monkeypatch.setattr(database_module, "redis", redis)
    with pytest.raises(RuntimeError, match="close failure"):
        await database_module.disconnect()
    postgres.disconnect.assert_awaited_once()
    redis.aclose.assert_awaited_once()


async def test_invalid_queue_config_rejects_startup_before_connecting(monkeypatch):
    monkeypatch.setenv("MAX_ACTIVE_JOBS", "0")
    connect = AsyncMock()
    monkeypatch.setattr(main, "connect", connect)
    with pytest.raises(ValueError, match="MAX_ACTIVE_JOBS"):
        async with main.lifespan(main.app):
            raise AssertionError("invalid config must not start")
    connect.assert_not_awaited()

async def test_lifetime_http_client_reused_closed_once_and_no_redirects(monkeypatch):
    from fastapi import FastAPI
    clients=[]
    def factory(**kwargs):
        assert kwargs=={'timeout':30.0,'follow_redirects':False}
        client=SimpleNamespace(post=AsyncMock(return_value=_StubResponse()),aclose=AsyncMock())
        clients.append(client);return client
    monkeypatch.setattr(main.httpx,'AsyncClient',factory)
    monkeypatch.setattr(main,'connect',AsyncMock())
    monkeypatch.setattr(main,'disconnect',AsyncMock())
    async def expiry(client):await asyncio.Event().wait()
    monkeypatch.setattr(main,'expiry_loop',expiry)
    application=FastAPI()
    async with main.lifespan(application):
        client=application.state.http_client
        assert await main.route_request('http://private/infer','http',b'a',client=client)=={'ok':True}
        assert await main.route_request('http://private/infer','http',b'b',client=client)=={'ok':True}
        client.aclose.assert_not_awaited()
    assert len(clients)==1
    assert clients[0].post.await_count==2
    clients[0].aclose.assert_awaited_once()


@pytest.mark.parametrize('failure,status', [('timeout',504),('connect',503),('invalid',502),('input',400),('large',413),('server',502),('redirect',502)])
async def test_http_worker_errors_never_expose_details(failure,status):
    import httpx
    request=httpx.Request('POST','http://private:8001/infer')
    if failure=='timeout':error=httpx.ReadTimeout('PRIVATE',request=request)
    elif failure=='connect':error=httpx.ConnectError('PRIVATE',request=request)
    elif failure=='invalid':error=ValueError('PRIVATE')
    else:
        code={'input':400,'large':413,'server':500,'redirect':307}[failure]
        response=httpx.Response(code,request=request)
        error=httpx.HTTPStatusError('PRIVATE',request=request,response=response)
    client=SimpleNamespace(post=AsyncMock(side_effect=error))
    with pytest.raises(main.HTTPException) as result:await main.route_request(str(request.url),'http',b'input',client=client)
    assert result.value.status_code==status
    assert all(item not in result.value.detail for item in ['PRIVATE','http://','private:'])
