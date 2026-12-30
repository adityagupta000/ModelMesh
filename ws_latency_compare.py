#!/usr/bin/env python3
"""Compare whole-file WebSockets using run-owned rows on modelmesh-smoke only.

Set MODEL_MESH_BENCH_KEY privately to a disposable admin key. This tool never
changes an existing model. Cleanup uses bound SQL against the verified smoke
DB, because the public DELETE only disables rows. No credential is printed.
"""
import argparse
import asyncio
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import secrets
import subprocess
import time
from urllib.parse import urlsplit, urlunsplit

import httpx
import websockets


def socket_origin(base):
    parts = urlsplit(base)
    if parts.scheme not in ('http', 'https') or parts.username or parts.password or parts.query or parts.fragment:
        raise ValueError('invalid gateway origin')
    return urlunsplit(('wss' if parts.scheme == 'https' else 'ws', parts.netloc, '', '', ''))


def verify_smoke(base):
    socket_origin(base)
    parts = urlsplit(base)
    if parts.hostname not in ('localhost', '127.0.0.1') or parts.path not in ('', '/'):
        raise ValueError('isolated loopback smoke origin required')
    container = json.loads(subprocess.check_output(['docker', 'inspect', 'modelmesh-smoke-gateway-1'], text=True))[0]
    labels = container['Config']['Labels']
    ports = container['NetworkSettings']['Ports']['8000/tcp']
    if (labels.get('com.docker.compose.project') != 'modelmesh-smoke' or not container['State']['Running']
            or len(ports) != 1 or ports[0]['HostIp'] != '127.0.0.1' or int(ports[0]['HostPort']) != parts.port):
        raise ValueError('gateway does not match isolated smoke project')
    config = dict(v.split('=', 1) for v in container['Config']['Env'])
    return set(config['MODEL_MESH_WORKER_ENDPOINTS'].split(','))


DB_CLEANUP = r'''
import asyncio,asyncpg,json,os,sys,re,uuid
async def main():
    rows=json.load(sys.stdin)
    if not 1<=len(rows)<=2 or not all(re.fullmatch(r'test-bench-[a-f0-9]{24}-(http|grpc)',r['name']) for r in rows):
        raise RuntimeError('invalid scratch names')
    c=await asyncpg.connect(os.environ['DATABASE_URL'])
    try:
        if await c.fetchval('SELECT current_database()')!='modelmesh': raise RuntimeError('wrong database')
        for row in rows:
            identity=uuid.UUID(row['id'])
            await c.execute('DELETE FROM models WHERE id=$1 AND name=$2 AND version=$3',identity,row['name'],'v1')
            if await c.fetchval('SELECT count(*) FROM models WHERE id=$1',identity): raise RuntimeError('scratch row remains')
    finally: await c.close()
asyncio.run(main())
'''


def cleanup(rows):
    if not rows:
        return
    result = subprocess.run(['docker', 'exec', '-i', 'modelmesh-smoke-gateway-1', 'python', '-c', DB_CLEANUP],
                            input=json.dumps(rows), text=True, capture_output=True, timeout=60)
    if result.returncode:
        raise RuntimeError('scratch cleanup failed; inspect smoke database privately')


async def attempt(base, key, name, payload, model, protocol, sequence, warmup, mode):
    started = time.monotonic()
    row = {'sequence': sequence, 'protocol': protocol, 'model': model, 'warmup': warmup, 'mode': mode,
           'fixture_sha256': hashlib.sha256(payload).hexdigest(), 'fixture_bytes': len(payload),
           'outcome': 'failed', 'failure_category': None, 'connection_seconds': None,
           'ready_seconds': None, 'inference_seconds': None, 'total_seconds': None}
    try:
        async with asyncio.timeout(90):
            async with websockets.connect(socket_origin(base) + '/v1/ws/infer/' + name + '?version=v1',
                                          open_timeout=5, close_timeout=2, max_size=12 * 1024 * 1024) as socket:
                row['connection_seconds'] = time.monotonic() - started
                await socket.send(json.dumps({'api_key': key}))
                ready = json.loads(await socket.recv())
                if not isinstance(ready, dict) or ready.get('status') != 'ready' or ready.get('protocol') != protocol:
                    raise ValueError('invalid_ready')
                row['ready_seconds'] = time.monotonic() - started
                sent = time.monotonic()
                await socket.send(payload)
                result = json.loads(await socket.recv())
                if not isinstance(result, dict) or result.get('is_final') is not True or 'error' in result:
                    raise ValueError('invalid_final')
                text = (result.get('result') or {}).get('text') if mode == 'unary' else result.get('partial')
                if not isinstance(text, str) or (model == 'doc-ocr' and 'HELLO' not in text) or (model == 'asr' and text.strip()):
                    raise ValueError('invalid_output')
                row.update(outcome='success', inference_seconds=time.monotonic() - sent)
    except TimeoutError:
        row['failure_category'] = 'timeout'
    except ValueError:
        row['failure_category'] = 'invalid_response'
    except Exception:
        row['failure_category'] = 'transport_or_server_error'
    row['total_seconds'] = time.monotonic() - started
    return row


async def compare(args):
    key = os.environ.get('MODEL_MESH_BENCH_KEY')
    if not key:
        raise ValueError('set MODEL_MESH_BENCH_KEY privately')
    allowed = verify_smoke(args.base)
    http_endpoint = f'http://{args.model}-worker:8002/infer' if args.model == 'asr' else 'http://doc-ocr-worker:8001/infer'
    grpc_endpoint = ('asr-worker' if args.model == 'asr' else 'doc-ocr-worker') + ':50051'
    if not {http_endpoint, grpc_endpoint} <= allowed:
        raise ValueError('known worker destinations are not configured')
    prefix = 'test-bench-' + secrets.token_hex(12)
    names = [prefix + '-http', prefix + '-grpc']
    payload = Path(args.fixture).read_bytes()
    rows = []
    created = []
    run_error = None
    cleanup_verified = False
    async with httpx.AsyncClient(base_url=args.base, headers={'Authorization': 'Bearer ' + key}, timeout=10,
                                 follow_redirects=False) as client:
        original = (await client.get('/v1/models')).json()
        try:
            for name, protocol, endpoint in zip(names, ('http', 'grpc'), (http_endpoint, grpc_endpoint)):
                response = await client.post('/v1/models', json={'name': name, 'version': 'v1',
                    'worker_name': 'doc-ocr-worker' if args.model == 'doc-ocr' else 'asr-worker',
                    'protocol': protocol, 'endpoint': endpoint, 'supports_streaming': False})
                if response.status_code != 200:
                    raise RuntimeError('scratch registration failed')
                created.append({'name': name, 'id': response.json()['id']})
            for sequence in range(args.warmups + args.count):
                # Alternate matching unary modes; ASR one-chunk mode is a separate series.
                order = (0, 1) if sequence % 2 == 0 else (1, 0)
                for index in order:
                    rows.append(await attempt(args.base, key, names[index], payload, args.model,
                                              ('http', 'grpc')[index], sequence, sequence < args.warmups, 'unary'))
            if args.model == 'asr':
                response = await client.get('/v1/models/' + names[1])
                model_id = response.json()['id']
                response = await client.patch('/v1/models/' + model_id, json={'supports_streaming': True})
                if response.status_code != 200:
                    raise RuntimeError('scratch streaming configuration failed')
                for sequence in range(args.warmups + args.count):
                    rows.append(await attempt(args.base, key, names[1], payload, args.model, 'grpc', sequence,
                                              sequence < args.warmups, 'one-chunk'))
        except Exception:
            run_error = 'configuration_or_request_failed'
        finally:
            try:
                cleanup(created)
                current = (await client.get('/v1/models')).json()
                if current != original:
                    raise RuntimeError('original model listing changed')
                cleanup_verified = True
            except Exception:
                run_error = 'cleanup_or_original_state_check_failed'
    return {'utc': datetime.now(timezone.utc).isoformat(), 'attempts': rows,
            'cleanup_verified': cleanup_verified, 'run_error': run_error,
            'cleanup': 'delete only successfully created scratch IDs; compare original public listing',
            'comparison': 'success counts first; no general transport speedup claim; connection included in total'}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--base', default='http://127.0.0.1:18000')
    parser.add_argument('--model', choices=('doc-ocr', 'asr'), required=True)
    parser.add_argument('--fixture', required=True)
    parser.add_argument('--count', type=int, default=6)
    parser.add_argument('--warmups', type=int, default=1)
    parser.add_argument('--output', required=True)
    args = parser.parse_args()
    if args.count < 1 or args.warmups < 1:
        parser.error('positive counts and warm-ups required')
    with Path(args.output).open('x', encoding='utf-8') as stream:
        result = asyncio.run(compare(args))
        json.dump(result, stream, indent=2)
        stream.write('\n')
    return 0 if result['attempts'] and not result['run_error'] and result['cleanup_verified'] and all(
        r['outcome'] == 'success' for r in result['attempts']) else 1


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except Exception:
        print('Socket benchmark failed; inspect isolated configuration privately')
        raise SystemExit(1)
