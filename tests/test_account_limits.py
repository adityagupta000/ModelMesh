"""Real PostgreSQL/Redis account policy, ownership and migration checks."""
import asyncio
import hashlib
import json
import secrets
import uuid
from pathlib import Path
from unittest.mock import AsyncMock

import asyncpg
import pytest
import auth
import main
from conftest import auth_header
from rate_limit import check_rate_limit, positive_policy

pytestmark = pytest.mark.asyncio(scope='session')


async def owner(db):
    return str(await db.fetch_val('INSERT INTO users(email,password_hash) VALUES(:e,:p) RETURNING id',
                                 {'e': 'test_' + secrets.token_hex(4) + '@example.com', 'p': auth.hash_password('testpass')}))


def jwt_header(ident):
    return {'Authorization': 'Bearer ' + auth.create_access_token(ident)}


async def test_same_email_registration_race(client, db):
    email = 'test_' + secrets.token_hex(4) + '@example.com'
    responses = await asyncio.gather(*(client.post('/v1/auth/register', json={'email': email, 'password': 'testpass'}) for _ in range(10)))
    statuses = [r.status_code for r in responses]
    assert statuses.count(200) == 1 and statuses.count(400) == 9
    count = await db.fetch_val('SELECT count(*) FROM users WHERE email=:e', {'e': email})
    assert count == 1
    print('REGISTER RACE', {'requests': 10, 'success': 1, 'duplicates': 9, 'unexpected': 0, 'rows': count})


async def test_ten_key_creations_compete_for_one_slot(client, db):
    ident = await owner(db)
    for _ in range(4):
        await auth.create_api_key(db, ident)
    responses = await asyncio.gather(*(client.post('/v1/auth/api-keys', headers=jwt_header(ident), json={}) for _ in range(10)))
    statuses = [r.status_code for r in responses]
    assert statuses.count(200) == 1 and statuses.count(409) == 9
    count = await db.fetch_val('SELECT count(*) FROM api_keys WHERE user_id=:u AND revoked=FALSE', {'u': ident})
    assert count == 5
    listed = await client.get('/v1/auth/api-keys', headers=jwt_header(ident))
    assert len(listed.json()) == 5
    assert all(set(row) == {'id', 'created_at', 'rate_limit_per_min', 'revoked'} for row in listed.json())
    assert len({row['id'] for row in listed.json()}) == count
    print('KEY RACE', {'users': 1, 'initial_keys': 4, 'limit': 5, 'requests': 10, 'success': 1, 'rejected': 9, 'unexpected': 0, 'rows': count})


async def test_owner_revoke_replacement_and_admin_protection(client, db):
    ident, foreign = await owner(db), await owner(db)
    raw = await auth.create_api_key(db, ident)
    record = await auth.lookup_key(db, raw)
    path = '/v1/auth/api-keys/' + record.id
    assert (await client.delete(path, headers=jwt_header(foreign))).status_code == 404
    assert (await client.delete('/v1/auth/api-keys/' + str(uuid.uuid4()), headers=jwt_header(foreign))).status_code == 404
    assert (await client.delete(path)).status_code == 401
    assert (await client.get('/v1/auth/api-keys', headers=jwt_header(foreign))).json() == []
    for _ in range(2):
        assert (await client.delete(path, headers=jwt_header(ident))).status_code == 200
    assert await auth.lookup_key(db, raw) is None
    replacement = await auth.create_api_key(db, ident)
    assert await auth.lookup_key(db, replacement)
    admin = await auth.create_api_key(db, ident, is_admin=True)
    admin_record = await auth.lookup_key(db, admin)
    assert (await client.delete('/v1/auth/api-keys/' + admin_record.id, headers=jwt_header(ident))).status_code == 404
    assert await auth.lookup_key(db, admin)


async def test_legacy_overcap_and_missing_owner(db, monkeypatch):
    ident = await owner(db)
    monkeypatch.setenv('MAX_ACTIVE_KEYS_PER_USER', '6')
    raw = [await auth.create_api_key(db, ident) for _ in range(6)]
    monkeypatch.setenv('MAX_ACTIVE_KEYS_PER_USER', '5')
    with pytest.raises(main.HTTPException) as caught:
        await auth.create_api_key(db, ident)
    assert caught.value.status_code == 409
    assert all([await auth.lookup_key(db, key) is not None for key in raw])
    with pytest.raises(main.HTTPException) as missing:
        await auth.create_api_key(db, str(uuid.uuid4()))
    assert missing.value.status_code == 401


async def test_configured_key_boundary_and_user_isolation(db, monkeypatch):
    monkeypatch.setenv('MAX_ACTIVE_KEYS_PER_USER', '1')
    first, second = await owner(db), await owner(db)
    await auth.create_api_key(db, first)
    with pytest.raises(main.HTTPException) as rejected:
        await auth.create_api_key(db, first)
    assert rejected.value.status_code == 409
    assert await auth.create_api_key(db, second)


async def test_listing_preserves_legacy_missing_creation_date(client, db):
    ident = await owner(db)
    raw = await auth.create_api_key(db, ident)
    await db.execute('UPDATE api_keys SET created_at=NULL WHERE user_id=:id', {'id': ident})
    response = await client.get('/v1/auth/api-keys', headers=jwt_header(ident))
    assert response.status_code == 200 and response.json()[0]['created_at'] is None


async def test_bcrypt_work_runs_in_bounded_threads(client, monkeypatch):
    import threading
    thread_id = threading.get_ident()
    lock, release = threading.Lock(), threading.Event()
    seen, active, peak = [], 0, 0
    hashed = auth.hash_password('testpass')
    def slow_hash(value):
        nonlocal active, peak
        with lock:
            seen.append(threading.get_ident())
            active += 1
            peak = max(peak, active)
        try:
            assert release.wait(3)
            return hashed
        finally:
            with lock: active -= 1
    monkeypatch.setattr(main, 'hash_password', slow_hash)
    requests = [asyncio.create_task(client.post('/v1/auth/register', json={'email': 'test_'+secrets.token_hex(4)+'@example.com', 'password': 'testpass'})) for _ in range(8)]
    try:
        async with asyncio.timeout(2):
            while len(seen) < 4:
                await asyncio.sleep(.01)
        assert peak == 4
    finally:
        release.set()
        responses = await asyncio.gather(*requests)
    assert all(r.status_code == 200 for r in responses)
    assert all(ident != thread_id for ident in seen) and len(seen) == 8 and peak == 4


async def test_cancelled_bcrypt_keeps_slot_until_native_work_finishes():
    import threading
    entered, release = threading.Event(), threading.Event()
    def work():
        entered.set()
        assert release.wait(3)
    initial = main._bcrypt_slots._value
    task = asyncio.create_task(main._bcrypt(work))
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        task.cancel()
        await asyncio.sleep(.02)
        assert not task.done() and main._bcrypt_slots._value == initial - 1
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert main._bcrypt_slots._value == initial


@pytest.mark.parametrize('value', ['0', '-1', '', '1.5', ' 5', 'five'])
async def test_policy_rejects_nonpositive_or_malformed(value, monkeypatch):
    for name in ['MAX_ACTIVE_KEYS_PER_USER', 'USER_INFER_RPM', 'REGISTER_RPM', 'LOGIN_RPM']:
        monkeypatch.setenv(name, value)
        with pytest.raises(ValueError):
            positive_policy(name, 5)


async def test_account_limit_across_two_keys_atomic(client, db, redis_client, monkeypatch):
    monkeypatch.setenv('USER_INFER_RPM', '3')
    ident = await owner(db)
    raw = [await auth.create_api_key(db, ident, 1000) for _ in range(2)]
    records = [await auth.lookup_key(db, key) for key in raw]
    responses = await asyncio.gather(*(client.post('/v1/infer/doc-ocr', headers=auth_header(raw[i % 2]), files={'file': ('x', b'payload')}) for i in range(10)))
    statuses = [r.status_code for r in responses]
    assert statuses.count(200) == 3 and statuses.count(429) == 7
    assert int(await redis_client.get('rl:user:' + ident)) == 10
    counters = [int(await redis_client.get('rl:' + row.id)) for row in records]
    assert counters == [5, 5]
    assert all(1 <= int(r.headers['Retry-After']) <= 60 for r in responses if r.status_code == 429)
    print('ACCOUNT QUOTA', {'users': 1, 'keys': 2, 'user_limit': 3, 'key_limit': 1000, 'requests': 10,
                            'success': 3, 'rejected': 7, 'unexpected': 0, 'user_counter': 10, 'key_counters': counters})


async def test_ttl_survival_repair_rollover_and_isolation(redis_client, monkeypatch):
    monkeypatch.setenv('USER_INFER_RPM', '1')
    await check_rate_limit('one', 1, redis_client, 'owner')
    await redis_client.pexpire('rl:one', 1500)
    await redis_client.pexpire('rl:user:owner', 2500)
    with pytest.raises(main.HTTPException) as rejected:
        await check_rate_limit('one', 1, redis_client, 'owner')
    assert rejected.value.headers['Retry-After'] == '3'
    assert await redis_client.pttl('rl:one') <= 1500
    assert await redis_client.pttl('rl:user:owner') <= 2500
    await check_rate_limit('other', 1, redis_client, 'other-owner')
    await redis_client.persist('rl:one')
    with pytest.raises(main.HTTPException):
        await check_rate_limit('one', 1, redis_client, 'owner')
    assert 0 < await redis_client.pttl('rl:one') <= 60000
    await redis_client.pexpire('rl:one', 1)
    await redis_client.pexpire('rl:user:owner', 1)
    await asyncio.sleep(.01)
    await check_rate_limit('one', 1, redis_client, 'owner')
    assert int(await redis_client.get('rl:one')) == int(await redis_client.get('rl:user:owner')) == 1
    print('ROLLOVER', {'after_expiry_key': 1, 'after_expiry_user': 1, 'fixed_window_seconds': 60})


async def test_auth_peer_scopes_ignore_forwarded_headers(client, redis_client, monkeypatch):
    monkeypatch.setenv('REGISTER_RPM', '1')
    monkeypatch.setenv('LOGIN_RPM', '2')
    email = 'test_' + secrets.token_hex(4) + '@example.com'
    first = await client.post('/v1/auth/register', json={'email': email, 'password': 'testpass'})
    assert first.status_code == 200
    second = await client.post('/v1/auth/register', headers={'X-Forwarded-For': '198.51.100.2'}, json={'email': email, 'password': 'testpass'})
    assert second.status_code == 429
    for _ in range(2):
        assert (await client.post('/v1/auth/login', json={'email': 'absent@example.com', 'password': 'wrong'})).status_code == 401
    assert (await client.post('/v1/auth/login', headers={'X-Forwarded-For': '198.51.100.3'}, json={'email': email, 'password': 'wrong'})).status_code == 429
    keys = [k async for k in redis_client.scan_iter('rl:auth:*')]
    assert len(keys) == 2
    assert sorted([int(await redis_client.get(k)) for k in keys]) == [2, 3]


async def test_replay_charged_to_account_but_polling_not(client, db, redis_client, monkeypatch):
    monkeypatch.setenv('USER_INFER_RPM', '2')
    ident = await owner(db)
    raw = [await auth.create_api_key(db, ident) for _ in range(2)]
    async def submit(key):
        return await client.post('/v1/infer/doc-ocr', headers={**auth_header(key), 'Idempotency-Key': 'same'}, files={'file': ('x', b'payload')})
    first, replay = await submit(raw[0]), await submit(raw[1])
    assert first.json() == replay.json() and first.status_code == replay.status_code == 200
    assert (await submit(raw[0])).status_code == 429
    assert (await client.get('/v1/jobs/' + first.json()['job_id'], headers=auth_header(raw[1]))).status_code == 200
    assert int(await redis_client.get('rl:user:' + ident)) == 3


async def test_database_and_redis_failures_are_safe(client, regular_key, regular_user, monkeypatch):
    from redis.exceptions import ConnectionError
    with monkeypatch.context() as patch:
        patch.setattr(main, 'check_auth_limit', AsyncMock(side_effect=ConnectionError('private')))
        assert (await client.post('/v1/auth/login', json={'email': 'absent@example.com', 'password': 'wrong'})).status_code == 503
    with monkeypatch.context() as patch:
        patch.setattr(main.database, 'fetch_val', AsyncMock(side_effect=asyncpg.PostgresError('private')))
        response = await client.post('/v1/auth/api-keys', headers=jwt_header(regular_user['id']), json={})
        assert response.status_code == 503 and 'private' not in response.text
    with monkeypatch.context() as patch:
        patch.setattr(main, 'check_rate_limit', AsyncMock(side_effect=ConnectionError('private')))
        response = await client.post('/v1/infer/doc-ocr', headers=auth_header(regular_key), files={'file': ('x', b'payload')})
        assert response.status_code == 503 and 'private' not in response.text


async def test_migration_fresh_upgrade_repeat_and_invalid_rows(db):
    root = Path(__file__).resolve().parents[1]
    migration = (root/'migrations/005_api_key_invariants.sql').read_text()
    init = (root/'db/init.sql').read_text()
    configmap = (root/'k8s/postgres/init-configmap.yaml').read_text()
    mirrored = configmap.split('  init.sql: |-\n', 1)[1].split('\nkind: ConfigMap', 1)[0]
    assert '\n'.join(line[4:] for line in mirrored.splitlines()).strip() == init.strip()
    # Scratch schemas contain only this test's disposable rows. No public data changes.
    for fresh, invalid in [(True, False), (False, False), (False, True)]:
        schema = 'p07_' + uuid.uuid4().hex
        async with db.connection() as connection:
            raw = connection.raw_connection
            await connection.execute('CREATE SCHEMA ' + schema)
            await connection.execute('SET search_path TO ' + schema + ',public')
            try:
                if fresh:
                    await raw.execute(init)
                else:
                    await raw.execute('CREATE TABLE users(id uuid PRIMARY KEY, email text, password_hash text); CREATE TABLE api_keys(id uuid PRIMARY KEY, user_id uuid REFERENCES users(id), key_hash text UNIQUE NOT NULL, rate_limit_per_min int DEFAULT 60, is_admin bool DEFAULT FALSE, revoked bool DEFAULT FALSE)')
                ident, key = str(uuid.uuid4()), str(uuid.uuid4())
                await connection.execute("INSERT INTO users(id,email,password_hash) VALUES(:id,'fixture','fixture')", {'id': ident})
                await connection.execute("INSERT INTO api_keys(id,user_id,key_hash) VALUES(:id,:owner,'fixture')", {'id': key, 'owner': ident})
                if invalid:
                    await connection.execute('UPDATE api_keys SET user_id=NULL, revoked=NULL, is_admin=NULL, rate_limit_per_min=0')
                before = [dict(r) for r in await connection.fetch_all('SELECT * FROM api_keys')]
                if invalid:
                    with pytest.raises(asyncpg.RaiseError) as error:
                        await raw.execute(migration)
                    assert 'ownerless=1' in str(error.value) and 'fixture' not in str(error.value)
                    await connection.execute('ROLLBACK')
                else:
                    await raw.execute(migration)
                    await raw.execute(migration)
                    for field, value in [('user_id','NULL'), ('revoked','NULL'), ('is_admin','NULL'), ('rate_limit_per_min','0'), ('rate_limit_per_min','1001')]:
                        with pytest.raises((asyncpg.NotNullViolationError, asyncpg.CheckViolationError)):
                            await connection.execute('UPDATE api_keys SET '+field+'='+value)
                assert [dict(r) for r in await connection.fetch_all('SELECT * FROM api_keys')] == before
                print('MIGRATION', {'fresh': fresh, 'invalid_rows': invalid, 'rows_preserved': len(before), 'applications': 0 if invalid else 2})
            finally:
                await connection.execute('ROLLBACK')
                await connection.execute('SET search_path TO public')
                await connection.execute('DROP SCHEMA ' + schema + ' CASCADE')
