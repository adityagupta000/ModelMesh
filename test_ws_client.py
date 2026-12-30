#!/usr/bin/env python3
"""Whole-file client. Prefer API_KEY in the environment; legacy positional key remains accepted."""
import asyncio
import sys
import websockets
import json
import os
from urllib.parse import urlencode, urlsplit, urlunsplit, quote

MAX_UPLOAD_BYTES = int(os.getenv('MAX_UPLOAD_BYTES', '10485760'))


async def test_streaming(api_key: str, model_name: str, audio_file: str):
    base = urlsplit(os.getenv('BASE', 'http://localhost:8000'))
    if base.scheme not in {'http', 'https'} or not base.hostname or base.username or base.password:
        raise ValueError('BASE must be an HTTP or HTTPS origin')
    uri = urlunsplit(('wss' if base.scheme == 'https' else 'ws', base.netloc,
                      '/v1/ws/infer/' + quote(model_name, safe=''), urlencode({'version': 'v1'}), ''))
    print('Connecting to inference socket...')
    try:
        async with websockets.connect(uri, open_timeout=10, close_timeout=5,
                                      max_size=MAX_UPLOAD_BYTES + 1048576) as websocket:
            await asyncio.wait_for(websocket.send(json.dumps({'api_key': api_key})), 5)
            ready = json.loads(await asyncio.wait_for(websocket.recv(), 10))
            if not isinstance(ready, dict) or ready.get('status') != 'ready' or 'error' in ready:
                print('ERROR: inference socket did not become ready')
                return 1
            with open(audio_file, 'rb') as file:
                payload = file.read(MAX_UPLOAD_BYTES + 1)
            if not payload or len(payload) > MAX_UPLOAD_BYTES:
                print('ERROR: invalid file size')
                return 1
            await asyncio.wait_for(websocket.send(payload), 30)
            result = json.loads(await asyncio.wait_for(websocket.recv(), 70))
            if (not isinstance(result, dict) or 'error' in result or result.get('is_final') is not True
                    or not (isinstance(result.get('result'), dict)
                            or isinstance(result.get('partial'), str))):
                print('ERROR: missing or invalid final result')
                return 1
            print('Result:', json.dumps(result))
            print('FINAL_RESULT=yes')
            return 0
    except (TimeoutError, ValueError, OSError, IndexError, websockets.exceptions.WebSocketException):
        print('ERROR: inference socket failed')
        return 1


if __name__ == '__main__':
    if len(sys.argv) == 3 and os.getenv('API_KEY'):
        key, model, path = os.environ['API_KEY'], *sys.argv[1:]
    elif len(sys.argv) == 4:
        key, model, path = sys.argv[1:]
    else:
        print('Usage: API_KEY=<key> python test_ws_client.py <model_name> <file>')
        print('Legacy: python test_ws_client.py <api_key> <model_name> <file>')
        sys.exit(1)
    sys.exit(asyncio.run(test_streaming(key, model, path)))
