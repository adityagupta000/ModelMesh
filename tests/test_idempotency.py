"""Submission replay contracts through authenticated API calls and real Redis."""
import asyncio
import json
import uuid
from unittest.mock import AsyncMock

import pytest
import main
import auth
import queue_store
from conftest import auth_header
from job_queue import request_identity, enqueue_idempotent
from queue_store import DEADLINES, PAYLOAD_BYTES, stream_key, group_name, begin_job, finish_job
from registry import ModelRecord
from shared.consumer import Consumer
from redis.asyncio import Redis

pytestmark = pytest.mark.asyncio(scope="session")


async def post(client, key, token="same-key", data=b"payload", path="doc-ocr", version="", filename="x"):
    headers = auth_header(key)
    if token is not None:
        headers["Idempotency-Key"] = token
    return await client.post('/v1/infer/' + path + version, headers=headers,
                             files={'file': (filename, data)})


async def test_twenty_concurrent_requests_two_keys_one_owner(client, db, regular_user, regular_key, redis_client):
    other = await auth.create_api_key(db, regular_user['id'], 1000)
    responses = await asyncio.gather(*(post(client, regular_key if i % 2 else other) for i in range(20)))
    assert [r.status_code for r in responses] == [200] * 20
    values = [r.json() for r in responses]
    ids = {v['job_id'] for v in values}
    assert len(ids) == 1 and len({v['version'] for v in values}) == 1
    entries = await redis_client.xrange(stream_key('doc-ocr-worker'))
    assert {v[b'job_id'].decode() for _, v in entries} == ids and len(entries) == 1
    payloads = [k async for k in redis_client.scan_iter('payload:*')]
    assert {k.decode().removeprefix('payload:') for k in payloads} == ids
    assert {v.decode() for v in await redis_client.zrange(DEADLINES, 0, -1)} == ids
    assert int(await redis_client.get(PAYLOAD_BYTES)) == len(b'payload')
    consumer = Consumer('doc-ocr-worker', lambda data: {'text': 'done'}, lambda *args: None)
    group = group_name(consumer.WORKER_NAME)
    await redis_client.xgroup_create(consumer.STREAM, group, id='0')
    entry, fields = (await redis_client.xreadgroup(group, consumer.CONSUMER, {consumer.STREAM: '>'}, count=1))[0][1][0]
    await consumer.process_entry(redis_client, group, entry, fields)
    result = await client.get('/v1/jobs/' + next(iter(ids)), headers=auth_header(other))
    assert result.json()['result'] == {'text': 'done'}
    assert await redis_client.zcard(DEADLINES) == int(await redis_client.get(PAYLOAD_BYTES)) == 0
    print('CONCURRENT', {'submitted': 20, 'success': 20, 'unique_ids': sorted(ids), 'entries': 1,
                         'payloads': 1, 'reservations': 1, 'conflicts': 0, 'unexpected': 0, 'results': 1})


async def test_sequential_filename_and_lost_http_response_replay(client, regular_key, redis_client):
    first = await post(client, regular_key)
    assert first.status_code == 200
    # Discard the first response as a client would after losing its HTTP reply.
    repeated = await post(client, regular_key, filename='different-name-and-boundary')
    assert repeated.json() == first.json()
    assert await redis_client.xlen(stream_key('doc-ocr-worker')) == 1


@pytest.mark.parametrize('change', ['bytes', 'pin', 'model'])
async def test_changed_request_conflicts(client, regular_key, change):
    first = await post(client, regular_key)
    assert first.status_code == 200
    kwargs = {'data': b'changed'} if change == 'bytes' else {'version': '?version=v1'} if change == 'pin' else {'path': 'asr'}
    assert (await post(client, regular_key, **kwargs)).status_code == 409


async def test_owner_isolation_and_unkeyed_compatibility(client, regular_key, admin_key, redis_client):
    first = await post(client, regular_key)
    second = await post(client, admin_key)
    assert first.status_code == second.status_code == 200
    assert first.json()['job_id'] != second.json()['job_id']
    assert (await client.get('/v1/jobs/' + first.json()['job_id'], headers=auth_header(admin_key))).status_code == 404
    unkeyed = [await post(client, regular_key, token=None) for _ in range(2)]
    assert len({r.json()['job_id'] for r in unkeyed}) == 2
    assert await redis_client.zcard(DEADLINES) == 4


@pytest.mark.parametrize('token', ['', 'a b', '\t', '\x7f', 'x' * 129])
async def test_invalid_keys_are_422(client, regular_key, token, redis_client):
    assert (await post(client, regular_key, token=token)).status_code == 422
    assert await redis_client.zcard(DEADLINES) == 0


async def test_duplicate_header_rejected(client, regular_key):
    headers = list(auth_header(regular_key).items()) + [('Idempotency-Key', 'a'), ('Idempotency-Key', 'b')]
    response = await client.post('/v1/infer/doc-ocr', headers=headers, files={'file': ('x', b'payload')})
    assert response.status_code == 422


async def test_full_queue_matching_replay_and_refused_fresh_key_retry(client, regular_key, monkeypatch, redis_client):
    monkeypatch.setenv('MAX_ACTIVE_JOBS', '1')
    first = await post(client, regular_key)
    assert first.status_code == 200
    assert (await post(client, regular_key)).json() == first.json()
    refused = await post(client, regular_key, token='fresh')
    assert refused.status_code == 503
    assert len([k async for k in redis_client.scan_iter('inference:idempotency:*')]) == 1
    ident = first.json()['job_id']
    await redis_client.hset('job:' + ident, 'deadline', 1)
    await redis_client.zadd(DEADLINES, {ident: 1})
    await queue_store.expire_job(redis_client, ident)
    assert (await post(client, regular_key, token='fresh')).status_code == 200


@pytest.mark.parametrize('failed', [False, True])
async def test_processing_and_terminal_replay_retention_expiry(client, regular_key, redis_client, failed):
    first = await post(client, regular_key)
    assert first.status_code == 200
    ident = first.json()['job_id']
    binding = (await redis_client.hget('job:' + ident, 'idempotency')).decode()
    assert await redis_client.pttl(binding) == -1
    stream, group = stream_key('doc-ocr-worker'), group_name('doc-ocr-worker')
    await redis_client.xgroup_create(stream, group, id='0')
    entry = (await redis_client.xreadgroup(group, 'owner', {stream: '>'}, count=1))[0][1][0][0]
    active = await begin_job(redis_client, ident, 'doc-ocr-worker', entry, 'owner', '')
    assert (await post(client, regular_key)).json() == first.json()
    won, _ = await finish_job(redis_client, ident, 'doc-ocr-worker', entry, 'owner', str(active['attempt']),
                               result={'ok': True}, error_code='invalid_input' if failed else '')
    assert won
    assert (await post(client, regular_key)).json() == first.json()
    assert 7198000 < await redis_client.pttl(binding) <= 7200000
    assert abs(await redis_client.pttl(binding) - await redis_client.pttl('job:' + ident)) < 50
    await redis_client.pexpire(binding, 1)
    await asyncio.sleep(.01)
    again = await post(client, regular_key)
    assert again.status_code == 200 and again.json()['job_id'] != ident


async def test_replay_survives_canary_change_and_disable(client, regular_key, monkeypatch):
    first = await post(client, regular_key)
    assert first.status_code == 200
    route = AsyncMock(side_effect=main.HTTPException(503, 'disabled'))
    monkeypatch.setattr(main, 'get_model_with_canary', route)
    assert (await post(client, regular_key)).json() == first.json()
    route.assert_not_awaited()


async def test_disable_race_rechecks_concurrent_binding(client, regular_key, monkeypatch):
    original = main.replay_job
    first_lookup = True
    async def miss_once(redis, identity):
        nonlocal first_lookup
        if first_lookup:
            first_lookup = False
            return None
        return await original(redis, identity)
    first = await post(client, regular_key)
    monkeypatch.setattr(main, 'replay_job', miss_once)
    monkeypatch.setattr(main, 'get_model_with_canary', AsyncMock(side_effect=main.HTTPException(503, 'disabled')))
    assert (await post(client, regular_key)).json() == first.json()


async def test_lost_redis_admission_reply_resolves_binding(client, regular_key, redis_client, monkeypatch):
    original = queue_store._eval
    lost = False
    async def lose(redis, script, keys, args, admission=False):
        nonlocal lost
        result = await original(redis, script, keys, args, admission=admission)
        if admission and not lost:
            lost = True
            raise queue_store.UnknownOutcome('injected_reply_loss')
        return result
    monkeypatch.setattr(queue_store, '_eval', lose)
    assert (await post(client, regular_key)).status_code == 503
    retry = await post(client, regular_key)
    assert retry.status_code == 200
    entries = await redis_client.xrange(stream_key('doc-ocr-worker'))
    assert {v[b'job_id'].decode() for _, v in entries} == {retry.json()['job_id']} and len(entries) == 1


async def test_redis_failure_before_admission_creates_no_binding(client, regular_key, monkeypatch, redis_client):
    original = queue_store._eval
    async def fail(redis, script, keys, args, admission=False):
        if admission:
            raise queue_store.ServiceUnavailable('injected')
        return await original(redis, script, keys, args, admission=admission)
    with monkeypatch.context() as patch:
        patch.setattr(queue_store, '_eval', fail)
        assert (await post(client, regular_key)).status_code == 503
    assert await redis_client.zcard(DEADLINES) == 0
    assert not [k async for k in redis_client.scan_iter('inference:idempotency:*')]
    assert (await post(client, regular_key)).status_code == 200


async def test_atomic_admission_rechecks_binding_and_selected_metadata(redis_client):
    identity = request_identity('owner', 'token', 'doc-ocr', None, b'payload')
    first = ModelRecord('one', 'doc-ocr', 'v1', 'doc-ocr-worker', 'http', 'unused', 'active')
    second = ModelRecord('two', 'doc-ocr', 'v2', 'doc-ocr-worker', 'http', 'unused', 'active')
    result = await asyncio.gather(*(enqueue_idempotent(redis_client, first if i % 2 else second,
                                      b'payload', 'key', 'owner', identity) for i in range(20)))
    assert all(item == result[0] for item in result)
    assert await redis_client.xlen(stream_key('doc-ocr-worker')) == 1


async def test_replay_still_charges_rate_limit(client, db, regular_user):
    key = await auth.create_api_key(db, regular_user['id'], 1)
    assert (await post(client, key)).status_code == 200
    assert (await post(client, key)).status_code == 429


@pytest.mark.parametrize('token', ['!', 'x' * 128, '~!@#$%^&*()_+,:'])
async def test_valid_key_boundaries(client, regular_key, token):
    first = await post(client, regular_key, token)
    assert first.status_code == 200
    assert (await post(client, regular_key, token)).json() == first.json()


async def test_replay_validates_upload_limit(client, regular_key, monkeypatch):
    assert (await post(client, regular_key)).status_code == 200
    monkeypatch.setattr(main, 'MAX_UPLOAD_BYTES', 3)
    assert (await post(client, regular_key)).status_code == 413


async def test_matching_replay_bypasses_advisory_memory_refusal(client, regular_key, monkeypatch):
    first = await post(client, regular_key)
    monkeypatch.setattr(queue_store, 'memory_headroom', AsyncMock(side_effect=queue_store.CapacityRisk('injected')))
    assert (await post(client, regular_key)).json() == first.json()
    assert (await post(client, regular_key, token='new')).status_code == 503


async def test_real_server_write_refusal_rolls_back_keyed_admission(fault_redis, queue_fault_target):
    name = 'p06-' + uuid.uuid4().hex[:12]
    await fault_redis.acl_setuser(name, enabled=True, nopass=True, commands=['+@all', '-xadd'], keys=['*'])
    restricted = Redis.from_url(queue_fault_target[1], username=name, decode_responses=False)
    identity = request_identity('owner', 'token', 'doc-ocr', None, b'payload')
    model = ModelRecord('one', 'doc-ocr', 'v1', 'doc-ocr-worker', 'http', 'unused', 'active')
    try:
        with pytest.raises(queue_store.ServiceUnavailable, match='write_refused'):
            await enqueue_idempotent(restricted, model, b'payload', 'key', 'owner', identity)
        assert await fault_redis.dbsize() == 0
        accepted = await enqueue_idempotent(fault_redis, model, b'payload', 'key', 'owner', identity)
        assert await fault_redis.hget(identity[0], 'job_id') == accepted['job_id'].encode()
    finally:
        await restricted.aclose()
        await fault_redis.acl_deluser(name)


async def test_non_ascii_header_is_rejected(client, regular_key):
    headers = [(b'authorization', auth_header(regular_key)['Authorization'].encode()),
               (b'idempotency-key', b'\xe9')]
    response = await client.post('/v1/infer/doc-ocr', headers=headers, files={'file': ('x', b'payload')})
    assert response.status_code == 422
