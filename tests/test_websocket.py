import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
import main

pytestmark = pytest.mark.asyncio(scope='session')


class Socket:
    def __init__(self, messages, query=None):
        self.messages = list(messages)
        self.query_params = query or {}
        self.sent = []
        self.closes = []

    async def accept(self): pass

    async def receive(self):
        if self.messages:
            return self.messages.pop(0)
        await asyncio.Event().wait()

    async def send_json(self, value): self.sent.append(value)

    async def close(self, code=1000): self.closes.append(code)


def auth_frame(key='test-key'):
    return {'type': 'websocket.receive', 'text': json.dumps({'api_key': key})}


def binary(data=b'valid'):
    return {'type': 'websocket.receive', 'bytes': data}


@pytest.fixture
def direct(monkeypatch):
    monkeypatch.setattr(main, 'lookup_key', AsyncMock(return_value=SimpleNamespace(
        id='key', user_id='owner', rate_limit_per_min=100)))
    monkeypatch.setattr(main, '_rate_limit', AsyncMock())
    monkeypatch.setattr(main.registry, 'get_model', AsyncMock(return_value=SimpleNamespace(
        name='doc-ocr', status='active', protocol='http', endpoint='http://private/infer',
        supports_streaming=False)))
    monkeypatch.setattr(main.app.state, 'http_client', object(), raising=False)
    route = AsyncMock(return_value={'text': 'ok'})
    monkeypatch.setattr(main, 'route_request', route)
    return route


async def test_first_frame_one_file_one_final(direct):
    socket = Socket([auth_frame(), binary()])
    await main.ws_infer(socket, 'doc-ocr')
    assert socket.sent == [
        {'status': 'ready', 'model': 'doc-ocr', 'protocol': 'http'},
        {'result': {'text': 'ok'}, 'is_final': True},
    ]
    assert socket.closes == [1000]
    direct.assert_awaited_once()
    assert main.registry.get_model.await_args.args[2] == 'v1'
    assert 'test-key' not in json.dumps(socket.sent)


@pytest.mark.parametrize('frame', [binary(), {'type': 'websocket.receive', 'text': 'bad'},
    {'type': 'websocket.receive', 'text': '{}'}, auth_frame(''), auth_frame('x' * 4097)])
async def test_invalid_auth_never_uploads(direct, frame):
    socket = Socket([frame, binary()])
    await main.ws_infer(socket, 'doc-ocr')
    assert socket.closes == [4401]
    assert socket.sent == [{'error': 'Authentication failed'}]
    direct.assert_not_awaited()


@pytest.mark.parametrize(('status', 'code'), [(400,1007),(413,1009),(503,4503),(504,1011),(502,1011)])
async def test_worker_failures_are_sanitized(direct, status, code):
    direct.side_effect = HTTPException(status, 'password=PRIVATE http://private/infer C:/private')
    socket = Socket([auth_frame(), binary()])
    await main.ws_infer(socket, 'doc-ocr')
    assert socket.closes == [code]
    assert 'error' in socket.sent[-1]
    assert all(value not in json.dumps(socket.sent) for value in ['PRIVATE', 'http://', 'C:/'])


async def test_quota_has_retry_and_no_upload(direct, monkeypatch):
    monkeypatch.setattr(main, '_rate_limit', AsyncMock(side_effect=HTTPException(
        429, 'private', headers={'Retry-After': '17'})))
    socket = Socket([auth_frame(), binary()])
    await main.ws_infer(socket, 'doc-ocr')
    assert socket.sent == [{'error': 'Rate limit exceeded', 'retry_after': 17}]
    assert socket.closes == [4429]
    direct.assert_not_awaited()


@pytest.mark.parametrize('enabled', ['true', 'false'])
async def test_query_key_compatibility(direct, monkeypatch, enabled):
    monkeypatch.setenv('ALLOW_WS_QUERY_KEY', enabled)
    socket = Socket([binary()], {'api_key': 'legacy'})
    await main.ws_infer(socket, 'doc-ocr')
    assert socket.closes == ([1000] if enabled == 'true' else [4401])
    assert direct.await_count == (1 if enabled == 'true' else 0)


@pytest.mark.parametrize('where', ['auth', 'upload', 'inference'])
async def test_disconnect_does_not_send_or_close_again(direct, where):
    frames = [] if where == 'auth' else [auth_frame()]
    if where == 'inference':
        frames.append(binary())
        async def pending(*args, **kwargs): await asyncio.Event().wait()
        direct.side_effect = pending
    frames.append({'type': 'websocket.disconnect', 'code': 1000})
    socket = Socket(frames)
    await main.ws_infer(socket, 'doc-ocr')
    assert socket.closes == []
    assert not any('error' in value or value.get('is_final') for value in socket.sent)


@pytest.mark.parametrize(('where','code'), [('auth',4401), ('upload',1008), ('inference',1008)])
async def test_waits_are_bounded(direct, monkeypatch, where, code):
    for name in ['WS_AUTH_TIMEOUT','WS_UPLOAD_TIMEOUT','WS_RESULT_TIMEOUT']:
        monkeypatch.setattr(main, name, 0.03)
    frames = [] if where == 'auth' else [auth_frame()]
    if where == 'inference':
        frames.append(binary())
        async def pending(*args, **kwargs): await asyncio.Event().wait()
        direct.side_effect = pending
    socket = Socket(frames)
    await asyncio.wait_for(main.ws_infer(socket, 'doc-ocr'), 1)
    assert socket.closes == [code]


@pytest.mark.parametrize(('payload','code'), [(b'',1007),(None,1007),(b'x'*17,1009)])
async def test_binary_boundaries(direct, monkeypatch, payload, code):
    monkeypatch.setattr(main, 'MAX_UPLOAD_BYTES', 16)
    socket = Socket([auth_frame(), binary(payload)])
    await main.ws_infer(socket, 'doc-ocr')
    assert socket.closes == [code]
    direct.assert_not_awaited()


async def test_revoked_credential_rejected_using_real_lookup(client, db, regular_key):
    import auth
    record = await auth.lookup_key(db, regular_key)
    await db.execute('UPDATE api_keys SET revoked=TRUE WHERE id=:id', {'id': record.id})
    socket = Socket([auth_frame(regular_key), binary()])
    await main.ws_infer(socket, 'doc-ocr')
    assert socket.closes == [4401]
    assert socket.sent == [{'error': 'Authentication failed'}]

@pytest.mark.parametrize('condition,code',[('unknown',4404),('disabled',4503),('unexpected',1011),('database',4503)])
async def test_model_and_dependency_rejections(direct,monkeypatch,condition,code):
    if condition=='unknown':main.registry.get_model.return_value=None
    elif condition=='disabled':main.registry.get_model.return_value.status='disabled'
    elif condition=='database':main.lookup_key.side_effect=OSError('PRIVATE')
    else:direct.side_effect=RuntimeError('PRIVATE http://private C:/secret')
    socket=Socket([auth_frame(),binary()])
    await main.ws_infer(socket,'doc-ocr')
    assert socket.closes==[code]
    assert 'error' in socket.sent[-1]
    assert 'PRIVATE' not in json.dumps(socket.sent)


async def test_revocation_after_ready_applies_next_lookup(direct,monkeypatch):
    socket=Socket([auth_frame(),binary()])
    original=socket.send_json
    async def send(value):
        await original(value)
        if value.get('status')=='ready':main.lookup_key.return_value=None
    socket.send_json=send
    await main.ws_infer(socket,'doc-ocr')
    assert socket.sent[-1]=={'result':{'text':'ok'},'is_final':True}
    assert socket.closes==[1000]
    following=Socket([auth_frame(),binary()])
    await main.ws_infer(following,'doc-ocr')
    assert following.closes==[4401]
    assert main.lookup_key.await_count==2

async def test_stream_generator_closed_before_final_send(direct,monkeypatch):
    import grpc_client
    closed=asyncio.Event()
    async def stream(*args):
        try:yield {'text':'ok','is_final':True,'confidence':0.0}
        finally:closed.set()
    monkeypatch.setattr(grpc_client,'stream_worker_grpc',stream)
    main.registry.get_model.return_value.protocol='grpc'
    main.registry.get_model.return_value.supports_streaming=True
    socket=Socket([auth_frame(),binary()])
    send=socket.send_json
    async def check(value):
        if value.get('is_final'):assert closed.is_set()
        await send(value)
    socket.send_json=check
    await main.ws_infer(socket,'doc-ocr')
    assert socket.closes==[1000]
    assert socket.sent[-1]=={'partial':'ok','is_final':True,'confidence':0.0}
    direct.assert_not_awaited()
