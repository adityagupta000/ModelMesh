import secrets

import pytest
import registry
from conftest import auth_header

pytestmark = pytest.mark.asyncio(scope="session")


async def test_lookup_known_model(db):
    model = await registry.get_model(db, "doc-ocr")
    assert model is not None
    assert model.status == "active"
    assert model.protocol == "http"


async def test_lookup_unknown_model(db):
    model = await registry.get_model(db, "does-not-exist")
    assert model is None


async def test_list_models_returns_seeded(db):
    models = await registry.list_models(db)
    names = [m.name for m in models]
    assert "doc-ocr" in names
    assert "asr" in names


async def test_disabled_model_returns_503(client, db, regular_key, doc_ocr_model_id):
    model = await registry.get_model(db, "doc-ocr")
    assert model is not None
    try:
        await registry.disable_model(db, doc_ocr_model_id)
        resp = await client.post(
            "/v1/infer/doc-ocr",
            headers=auth_header(regular_key),
            files={"file": ("x.jpg", b"\xff\xd8\xff", "image/jpeg")},
        )
        assert resp.status_code == 503
    finally:
        await registry.update_model(db, doc_ocr_model_id, status=model.status)


async def test_unknown_model_returns_404(client, regular_key):
    resp = await client.post(
        "/v1/infer/no-such-model",
        headers=auth_header(regular_key),
        files={"file": ("x.jpg", b"\xff\xd8\xff", "image/jpeg")},
    )
    assert resp.status_code == 404


async def test_register_rejects_invalid_version(client, admin_key):
    resp = await client.post(
        "/v1/models",
        json={
            "name": f"invalid-version-{secrets.token_hex(4)}",
            "version": "2024-10",
            "worker_name": "test-worker",
            "protocol": "http",
            "endpoint": "http://test-worker:8003/infer",
        },
        headers=auth_header(admin_key),
    )
    assert resp.status_code == 422


@pytest.mark.parametrize(
    ("payload",),
    [
        ({"protocol": "gprc"},),
        ({"status": "deleted"},),
        ({"canary_percent": 150},),
        ({"canary_percent": -1},),
    ],
)
async def test_patch_rejects_invalid_registry_values(
    client, admin_key, doc_ocr_model_id, payload
):
    resp = await client.patch(
        f"/v1/models/{doc_ocr_model_id}",
        json=payload,
        headers=auth_header(admin_key),
    )
    assert resp.status_code == 422


async def test_duplicate_registration_rejected(db, admin_key, client):
    resp = await client.post(
        "/v1/models",
        json={
            "name": "doc-ocr",
            "version": "v1",
            "worker_name": "doc-ocr-worker",
            "protocol": "http",
            "endpoint": "http://doc-ocr-worker:8001/infer",
        },
        headers=auth_header(admin_key),
    )
    assert resp.status_code == 409


async def test_admin_only_can_register(client, regular_key):
    resp = await client.post(
        "/v1/models",
        json={
            "name": "ocr-v2",
            "version": "v1",
            "worker_name": "ocr-v2-worker",
            "protocol": "http",
            "endpoint": "http://ocr-v2-worker:8003/infer",
        },
        headers=auth_header(regular_key),
    )
    assert resp.status_code == 403


async def test_register_and_disable_new_model(client, db, admin_key, monkeypatch):
    monkeypatch.setenv('MODEL_MESH_WORKER_ENDPOINTS', 'http://test-ocr-worker:8003/infer')
    model_name = f"test-ocr-{secrets.token_hex(4)}"
    resp = await client.post(
        "/v1/models",
        json={
            "name": model_name,
            "version": "v1",
            "worker_name": "test-ocr-worker",
            "protocol": "http",
            "endpoint": "http://test-ocr-worker:8003/infer",
            "description": "Test OCR model",
        },
        headers=auth_header(admin_key),
    )
    assert resp.status_code == 200
    model_id = resp.json()["id"]

    # Disable it
    resp = await client.delete(f"/v1/models/{model_id}", headers=auth_header(admin_key))
    assert resp.status_code == 200
    assert resp.json()["status"] == "disabled"


async def test_get_model_endpoint(client):
    resp = await client.get("/v1/models/doc-ocr")
    assert resp.status_code == 200
    data = resp.json()
    assert data["name"] == "doc-ocr"


async def test_get_unknown_model_endpoint(client):
    resp = await client.get("/v1/models/nonexistent")
    assert resp.status_code == 404


def registration(**overrides):
    return dict(name='test-ocr-' + secrets.token_hex(4), version='v1', worker_name='doc-ocr-worker',
                protocol='http', endpoint='http://doc-ocr-worker:8001/infer') | overrides


@pytest.mark.parametrize('version', ['v0', 'v1', 'v2', 'v9', 'v10', 'v' + '9' * 31])
async def test_canonical_versions(client, admin_key, version):
    response = await client.post('/v1/models', json=registration(version=version), headers=auth_header(admin_key))
    assert response.status_code == 200


@pytest.mark.parametrize('version', ['v01', 'v00', 'v-1', 'v+1', 'v١', 'v1\n', 'V1', '', 'v' + '9' * 32])
async def test_noncanonical_versions(client, admin_key, version):
    response = await client.post('/v1/models', json=registration(version=version), headers=auth_header(admin_key))
    assert response.status_code == 422


async def test_concurrent_duplicate_registration(client, admin_key, db):
    import asyncio
    payload = registration()
    replies = await asyncio.gather(*(client.post('/v1/models', json=payload, headers=auth_header(admin_key)) for _ in range(10)))
    assert sorted(r.status_code for r in replies) == [200] + [409] * 9
    assert await db.fetch_val('SELECT count(*) FROM models WHERE name=:name', {'name': payload['name']}) == 1


async def test_disabled_only_v2_and_exact_pins(client, admin_key, regular_key):
    payload = registration(version='v2')
    created = await client.post('/v1/models', json=payload, headers=auth_header(admin_key))
    assert created.status_code == 200
    assert (await client.delete('/v1/models/' + created.json()['id'], headers=auth_header(admin_key))).status_code == 200
    for query, status in [('', 503), ('?version=v2', 503), ('?version=v1', 404)]:
        response = await client.post('/v1/infer/' + payload['name'] + query, headers=auth_header(regular_key), files={'file': ('x', b'x')})
        assert response.status_code == status


async def test_legacy_alias_pins_and_fail_closed(client, db, admin_key, regular_key):
    payload = registration()
    name = payload['name']
    # Representative legacy data, inserted outside new registration validation.
    for version in ('v1', 'v01'):
        await db.execute("INSERT INTO models(name,version,worker_name,protocol,endpoint) VALUES(:name,:version,'doc-ocr-worker','http','http://doc-ocr-worker:8001/infer')", {'name': name, 'version': version})
    for version in ('v1', 'v01'):
        result = await client.post('/v1/infer/' + name + '?version=' + version, headers=auth_header(regular_key), files={'file': ('x', b'x')})
        assert result.status_code == 200 and result.json()['version'] == version
    result = await client.post('/v1/infer/' + name, headers=auth_header(regular_key), files={'file': ('x', b'x')})
    assert result.status_code == 503
    assert await db.fetch_val('SELECT count(*) FROM models WHERE name=:name', {'name': name}) == 2


async def test_legacy_alias_blocks_canonical_registration(client, db, admin_key):
    payload = registration()
    await db.execute("INSERT INTO models(name,version,worker_name,protocol,endpoint) VALUES(:name,'v01','doc-ocr-worker','http','http://doc-ocr-worker:8001/infer')", {'name': payload['name']})
    assert (await client.post('/v1/models', json=payload, headers=auth_header(admin_key))).status_code == 409


async def test_null_description_partial_routes_and_deleted(client, db, admin_key):
    created = await client.post('/v1/models', json=registration(description='clear me'), headers=auth_header(admin_key))
    ident = created.json()['id']
    path = '/v1/models/' + ident
    assert (await client.patch(path, json={'description': None}, headers=auth_header(admin_key))).status_code == 200
    model = await registry.get_model_by_id(db, ident)
    assert model.description is None and model.protocol == 'http'
    for change in ({'protocol': 'grpc'}, {'endpoint': 'doc-ocr-worker:50051'}, {'worker_name': None}, {'status': None}):
        assert (await client.patch(path, json=change, headers=auth_header(admin_key))).status_code == 422
    assert (await registry.get_model_by_id(db, ident)).protocol == 'http'
    assert (await client.patch(path, json={'protocol': 'grpc', 'endpoint': 'doc-ocr-worker:50051'}, headers=auth_header(admin_key))).status_code == 200
    assert (await client.patch(path, json={'supports_streaming': True}, headers=auth_header(admin_key))).status_code == 422
    await db.execute("UPDATE models SET status='deleted' WHERE id=:id", {'id': ident})
    assert await registry.get_model_by_id(db, ident) is None
    for method, data in [('patch', {'status': 'active'}), ('delete', None)]:
        result = await client.request(method, path, json=data, headers=auth_header(admin_key))
        assert result.status_code == 404


@pytest.mark.parametrize('method', ['patch', 'delete'])
async def test_malformed_model_uuid(client, admin_key, method):
    result = await client.request(method, '/v1/models/not-a-uuid', json={} if method == 'patch' else None, headers=auth_header(admin_key))
    assert result.status_code == 422


@pytest.mark.parametrize('endpoint', ['http://evil:8001/infer', 'http://doc-ocr-worker.evil:8001/infer',
    'http://doc-ocr-worker:8002/infer', 'http://doc-ocr-worker:8001/other', 'http://user:pass@doc-ocr-worker:8001/infer',
    'http://doc-ocr-worker:8001/infer#x', 'http://doc-ocr-worker:8001/infer?x=1', 'file:///infer', 'doc-ocr-worker:50051'])
async def test_invalid_destinations(client, admin_key, endpoint):
    response = await client.post('/v1/models', json=registration(endpoint=endpoint), headers=auth_header(admin_key))
    assert response.status_code == 422


async def test_combined_asr_http_and_custom_route(client, admin_key, monkeypatch):
    assert (await client.post('/v1/models', json=registration(worker_name='asr-worker', endpoint='http://asr-worker:8002/infer', supports_streaming=True), headers=auth_header(admin_key))).status_code == 200
    monkeypatch.setenv('MODEL_MESH_WORKER_ENDPOINTS', 'https://custom-worker:8443/infer')
    assert (await client.post('/v1/models', json=registration(worker_name='custom-worker', endpoint='https://custom-worker:8443/infer'), headers=auth_header(admin_key))).status_code == 200


async def test_registry_database_failure_sanitized(client, admin_key, monkeypatch):
    from asyncpg import PostgresError
    async def unavailable(*args, **kwargs):
        raise PostgresError('password=private internal-host')
    monkeypatch.setattr(registry, 'register_model', unavailable)
    result = await client.post('/v1/models', json=registration(), headers=auth_header(admin_key))
    assert result.status_code == 503 and result.json()['detail'] == 'Registry service unavailable'


async def test_concurrent_partial_updates_preserve_merged_record(client, db, admin_key):
    import asyncio
    created = await client.post('/v1/models', json=registration(), headers=auth_header(admin_key))
    ident = created.json()['id']
    replies = await asyncio.gather(*(client.patch('/v1/models/'+ident, json=change, headers=auth_header(admin_key))
        for change in [{'description': 'concurrent'}, {'canary_percent': 99}]))
    assert [r.status_code for r in replies] == [200, 200]
    record = await registry.get_model_by_id(db, ident)
    assert record.description == 'concurrent' and record.canary_percent == 99
    replies = await asyncio.gather(*(client.patch('/v1/models/'+ident, json=change, headers=auth_header(admin_key))
        for change in [{'protocol': 'grpc'}, {'endpoint': 'doc-ocr-worker:50051'}]))
    assert [r.status_code for r in replies] == [422, 422]
    assert (await registry.get_model_by_id(db, ident)).protocol == 'http'


async def test_mutation_authorization_and_revocation(client, db, regular_key, regular_user, admin_key):
    import auth
    created = await client.post('/v1/models', json=registration(), headers=auth_header(admin_key))
    ident = created.json()['id']
    revoked = await auth.create_api_key(db, regular_user['id'], 60)
    await db.execute('UPDATE api_keys SET revoked=true WHERE key_hash=:hash', {'hash': auth._hash_key(revoked)})
    for headers, expected in [({}, 401), (auth_header(regular_key), 403), (auth_header(revoked), 401)]:
        for method, path, payload in [('post', '/v1/models', registration()), ('patch', '/v1/models/'+ident, {'canary_percent': 10}), ('delete', '/v1/models/'+ident, None)]:
            assert (await client.request(method, path, json=payload, headers=headers)).status_code == expected


async def test_replay_during_registry_changes_preserves_execution_metadata(client, db, admin_key, regular_key, redis_client):
    import asyncio
    from queue_store import stream_key, group_name, DEADLINES, PAYLOAD_BYTES
    from shared.consumer import Consumer
    payload = registration()
    stable = await client.post('/v1/models', json=payload, headers=auth_header(admin_key))
    canary = await client.post('/v1/models', json=payload | {'version': 'v2', 'canary_percent': 100}, headers=auth_header(admin_key))
    headers = auth_header(regular_key) | {'Idempotency-Key': 'p09-registry-replay'}
    async def submit():
        return await client.post('/v1/infer/'+payload['name'], headers=headers, files={'file': ('x', b'p09')})
    first = await submit()
    assert first.status_code == 200 and first.json()['version'] == 'v2'
    assert (await client.patch('/v1/models/'+canary.json()['id'], json={'canary_percent': 0}, headers=auth_header(admin_key))).status_code == 200
    assert (await submit()).json() == first.json()
    assert (await client.delete('/v1/models/'+canary.json()['id'], headers=auth_header(admin_key))).status_code == 200
    async def update():
        for percent in (0, 1, 99, 100):
            assert (await client.patch('/v1/models/'+stable.json()['id'], json={'canary_percent': percent}, headers=auth_header(admin_key))).status_code == 200
    replies = await asyncio.gather(*(submit() for _ in range(20)), update())
    assert all(r.status_code == 200 and r.json() == first.json() for r in replies[:-1])
    stream = stream_key('doc-ocr-worker')
    assert await redis_client.xlen(stream) == await redis_client.zcard(DEADLINES) == 1
    assert int(await redis_client.get(PAYLOAD_BYTES)) == 3
    assert len([k async for k in redis_client.scan_iter('payload:*')]) == 1
    metrics = []
    def metric(*args): metrics.append(args)
    consumer = Consumer('doc-ocr-worker', lambda data: {'bytes': len(data)}, metric)
    group = group_name(consumer.WORKER_NAME)
    await redis_client.xgroup_create(stream, group, id='0')
    entry, fields = (await redis_client.xreadgroup(group, consumer.CONSUMER, {stream: '>'}, count=1))[0][1][0]
    await consumer.process_entry(redis_client, group, entry, fields)
    assert len(metrics) == 1 and metrics[0][3] == 'v2'
    assert int(await redis_client.get(PAYLOAD_BYTES)) == await redis_client.zcard(DEADLINES) == 0
    print('P09_REPLAY', {'requests': 22, 'concurrent_replays': 20, 'jobs': 1, 'selected_version': 'v2', 'execution_metric_version': metrics[0][3], 'inference': 'deterministic stub'})
