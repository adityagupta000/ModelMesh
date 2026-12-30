#!/usr/bin/env bash
set -euo pipefail
umask 077
export BASE="${BASE:-http://127.0.0.1:8000}"
[[ "${MODEL_MESH_SMOKE_PROJECT:-}" == modelmesh-smoke ]] || {
  echo 'SMOKE: FAIL require MODEL_MESH_SMOKE_PROJECT=modelmesh-smoke' >&2; exit 1;
}
[[ -n "${MODEL_MESH_SMOKE_ENV_FILE:-}" && -f "$MODEL_MESH_SMOKE_ENV_FILE" ]] || {
  echo 'SMOKE: FAIL require the private smoke environment file' >&2; exit 1;
}
PYTHON_BIN="${MODEL_MESH_PYTHON:-python}"
exec "$PYTHON_BIN" - "$@" <<'PY'
import argparse
import asyncio
import contextlib
import hashlib
import importlib.util
import io
import json
import math
import os
import re
from pathlib import Path
import secrets
import signal
import statistics
import subprocess
import sys
import time
from urllib.parse import urlsplit

import httpx

os.umask(0o077)
parser = argparse.ArgumentParser()
parser.add_argument('--latency', type=int, default=0)
args = parser.parse_args()
if args.latency < 0 or ('--latency' in sys.argv and args.latency < 1):
    parser.error('latency must be positive when supplied')

class SmokeFailure(Exception):
    pass

def require(condition, message):
    if not condition:
        raise SmokeFailure(message)

def docker(*arguments, payload=None):
    result = subprocess.run(['docker', *arguments], env=compose_environment,
                            input=payload, capture_output=True, text=True, timeout=60)
    require(result.returncode == 0, 'Docker operation failed; inspect the dedicated smoke project')
    return result.stdout.strip()

# Explicit file and a fixed project/file pair; never use an operator's normal .env.
private_file = Path(os.environ['MODEL_MESH_SMOKE_ENV_FILE']).resolve()
settings = {}
for line in private_file.read_text().splitlines():
    if line.strip() and not line.lstrip().startswith('#'):
        key, value = line.split('=', 1)
        settings[key.strip()] = value.strip()
configuration_names = set(re.findall(r'\$\{([A-Z_][A-Z0-9_]*)', Path('docker-compose.yml').read_text()))
compose_environment = {key: value for key, value in os.environ.items()
                       if key not in configuration_names | {'COMPOSE_ENV_FILES'}}
compose_environment.update(settings)
compose_environment['MSYS_NO_PATHCONV'] = '1'
compose = ['compose', '--env-file', str(private_file), '-p', 'modelmesh-smoke', '-f', 'docker-compose.yml']

# All SQL runs in the verified gateway, using its own database configuration.
# Values arrive on stdin as JSON and are bound parameters, never SQL/argv text.
DB_PROGRAM = r'''
import asyncio, json, os, re, sys, uuid
import asyncpg
async def main():
    data = json.load(sys.stdin)
    connection = await asyncpg.connect(os.environ['DATABASE_URL'])
    try:
        if await connection.fetchval('SELECT current_database()') != 'modelmesh':
            raise RuntimeError('wrong smoke database')
        action = data['action']
        email = data['email']
        if not re.fullmatch(r'smoke-[0-9a-f]{32}@example\.com', email):
            raise RuntimeError('invalid smoke identity')
        identity = await connection.fetchval('SELECT id FROM users WHERE email=$1', email)
        if data.get('user_id') and identity not in (None, uuid.UUID(data['user_id'])):
            raise RuntimeError('smoke identity mismatch')
        if action == 'before':
            if identity is not None:
                raise RuntimeError('smoke identity exists')
            model = await connection.fetchrow("SELECT * FROM models WHERE name='doc-ocr' AND version='v1'")
            if model is None:
                raise RuntimeError('seed model missing')
            counts = [await connection.fetchval(query) for query in (
                'SELECT count(*) FROM users', 'SELECT count(*) FROM api_keys',
                'SELECT count(*) FROM api_keys WHERE is_admin AND NOT revoked')]
            result = {'model': dict(model), 'counts': counts}
        elif action == 'identity':
            if identity is None:
                raise RuntimeError('new identity missing')
            result = {'user_id': str(identity)}
        elif action == 'elevate':
            rows = await connection.fetch(
                'UPDATE api_keys SET is_admin=TRUE WHERE user_id=$1 AND key_hash=$2 AND NOT is_admin AND NOT revoked RETURNING id',
                identity, data['key_hash'])
            if len(rows) != 1:
                raise RuntimeError('expected exactly one new key')
            result = {'key_id': str(rows[0]['id'])}
        elif action in {'restore', 'check_mutation'}:
            original = dict(data['before']['model'])
            row = await connection.fetchrow('SELECT * FROM models WHERE id=$1', uuid.UUID(original['id']))
            if row is None:
                raise RuntimeError('original model missing')
            if action == 'check_mutation':
                original['description'] = data['description']
            elif row['description'] != original['description']:
                await connection.execute('UPDATE models SET description=$1 WHERE id=$2',
                                         original['description'], uuid.UUID(original['id']))
            restored = await connection.fetchrow('SELECT * FROM models WHERE id=$1', uuid.UUID(original['id']))
            if json.loads(json.dumps(dict(restored), default=str)) != original:
                raise RuntimeError('original model state changed')
            result = {}
        elif action == 'remove':
            if identity is not None:
                async with connection.transaction():
                    await connection.execute('DELETE FROM api_keys WHERE user_id=$1', identity)
                    await connection.execute('DELETE FROM users WHERE id=$1 AND email=$2', identity, email)
            counts = [await connection.fetchval(query) for query in (
                'SELECT count(*) FROM users', 'SELECT count(*) FROM api_keys',
                'SELECT count(*) FROM api_keys WHERE is_admin AND NOT revoked')]
            if counts != data['before']['counts']:
                raise RuntimeError('temporary credential counts not restored')
            result = {}
        else:
            raise RuntimeError('unknown smoke operation')
        print(json.dumps(result, default=str))
    finally:
        await connection.close()
asyncio.run(main())
'''

state = {'email': 'smoke-' + secrets.token_hex(16) + '@example.com'}
verified = False
before = None

def db(action, **values):
    payload = dict(state, action=action, **values)
    return json.loads(docker(*compose, 'exec', '-T', 'gateway', 'python', '-c', DB_PROGRAM,
                             payload=json.dumps(payload)))

def interrupted(signum, frame):
    raise InterruptedError('smoke interrupted')

for name in ('SIGINT', 'SIGTERM', 'SIGBREAK'):
    if hasattr(signal, name):
        signal.signal(getattr(signal, name), interrupted)

def passed(name):
    print('CHECK ' + name + ': PASS', flush=True)

exit_code = 1
try:
    endpoint = compose_environment.get('DOCKER_HOST') or docker('context', 'inspect', '--format', '{{.Endpoints.docker.Host}}')
    require(endpoint.startswith(('unix://', 'npipe://')), 'a local Docker context is required')
    config = json.loads(docker(*compose, 'config', '--format', 'json'))
    require(config['name'] == 'modelmesh-smoke', 'wrong smoke project')
    base = urlsplit(os.environ['BASE'])
    require(base.scheme == 'http' and base.hostname in {'localhost', '127.0.0.1'}
            and base.path in {'', '/'} and not base.query and not base.fragment
            and base.username is None and base.password is None, 'BASE must be the local smoke gateway origin')
    for service in ('gateway', 'postgres', 'redis'):
        ids = docker(*compose, 'ps', '-q', service).split()
        require(len(ids) == 1, 'smoke service missing')
        container = json.loads(docker('inspect', ids[0]))[0]
        labels = container['Config']['Labels']
        require(labels.get('com.docker.compose.project') == 'modelmesh-smoke'
                and labels.get('com.docker.compose.service') == service
                and container['State']['Running'], 'wrong smoke service ownership')
        if service == 'gateway':
            ports = container['NetworkSettings']['Ports'].get('8000/tcp', [])
            require(len(ports) == 1 and ports[0]['HostIp'] == '127.0.0.1'
                    and int(ports[0]['HostPort']) == base.port, 'BASE does not match the smoke gateway port')
            actual = dict(item.split('=', 1) for item in container['Config']['Env'] if '=' in item)
            expected = config['services']['gateway']['environment']
            require(all(actual.get(key) == expected.get(key) for key in ('DATABASE_URL', 'JWT_SECRET', 'REDIS_URL')),
                    'smoke gateway configuration is stale')
        else:
            expected_volume = 'modelmesh-smoke_' + ('pgdata' if service == 'postgres' else 'redisdata')
            data_target = '/var/lib/postgresql/data' if service == 'postgres' else '/data'
            mounts = [item for item in container['Mounts'] if item['Destination'] == data_target]
            require(len(mounts) == 1 and mounts[0].get('Name') == expected_volume, 'smoke data must be isolated')
            volume = json.loads(docker('volume', 'inspect', expected_volume))[0]
            require(volume.get('Labels', {}).get('com.docker.compose.project') == 'modelmesh-smoke', 'wrong smoke volume ownership')
            attached = docker('ps', '-a', '-q', '--no-trunc', '--filter', 'volume=' + expected_volume).split()
            require(attached == [container['Id']], 'smoke volume unexpectedly shared')
    fixtures = {'doc-ocr': Path('fixtures/sample_document.jpg'), 'asr': Path('fixtures/sample_audio.wav')}
    require(all(path.is_file() and path.stat().st_size for path in fixtures.values()), 'required fixtures missing')
    os.environ['BASE'] = base.geturl().rstrip('/')
    with httpx.Client(base_url=os.environ['BASE'], timeout=httpx.Timeout(60, connect=5), follow_redirects=False) as client:
        def call(method, path, key=None, **options):
            headers = {'Authorization': 'Bearer ' + key} if key else {}
            response = client.request(method, path, headers=headers, **options)
            try:
                value = response.json()
            except ValueError:
                value = None
            return response.status_code, value

        for path in ('/health', '/ready'):
            require(call('GET', path)[0] == 200, 'health/readiness failed')
        passed('health')
        code, models = call('GET', '/v1/models')
        require(code == 200 and isinstance(models, list) and {'doc-ocr','asr'} <= {m['name'] for m in models}, 'model listing failed')
        passed('models')
        before = db('before')
        verified = True
        credentials = {'email': state['email'], 'password': secrets.token_urlsafe(32)}
        code, result = call('POST', '/v1/auth/register', json=credentials)
        require(code == 200 and isinstance(result, dict) and result.get('message') == 'User registered', 'registration failed')
        state.update(db('identity'))
        code, result = call('POST', '/v1/auth/login', json=credentials)
        require(code == 200 and isinstance(result, dict) and isinstance(result.get('access_token'), str) and result['access_token'], 'login failed')
        token = result['access_token']
        def issue(limit):
            code, value = call('POST', '/v1/auth/api-keys', token, json={'rate_limit_per_min':limit})
            require(code == 200 and isinstance(value, dict) and isinstance(value.get('key'), str)
                    and value['key'] and value.get('rate_limit_per_min') == limit, 'key issuance failed')
            return value['key']
        key = issue(100)
        passed('auth')
        def submit(model, payload=None, deadline=None):
            path = fixtures[model]
            data = path.read_bytes() if payload is None else payload
            code, value = call('POST', '/v1/infer/' + model, key,
                               files={'file':(path.name, data, 'application/octet-stream')},
                               timeout=max(.001, deadline-time.monotonic()) if deadline is not None else 60)
            require(code == 200 and isinstance(value, dict) and isinstance(value.get('job_id'), str)
                    and value['job_id'].strip() and value.get('status') == 'queued', 'job submission failed')
            return value['job_id']
        def poll(job_id, deadline=None):
            if deadline is None:
                deadline = time.monotonic() + 180
            while time.monotonic() < deadline:
                code, value = call('GET', '/v1/jobs/' + job_id, key,
                                   timeout=max(.001, deadline - time.monotonic()))
                require(time.monotonic() <= deadline, 'job deadline exceeded')
                require(code == 200 and isinstance(value, dict), 'job polling failed')
                if value.get('status') in {'success','failed'}:
                    return value
                require(value.get('status') in {'queued', 'processing'}, 'invalid job state')
                time.sleep(min(.1, max(0, deadline - time.monotonic())))
            raise SmokeFailure('job deadline exceeded')
        for model in ('doc-ocr','asr'):
            deadline = time.monotonic() + 180
            result = poll(submit(model, deadline=deadline), deadline)
            require(result.get('status') == 'success', 'inference job failed')
            require(isinstance(result.get('result'), dict) and isinstance(result['result'].get('text'), str),
                    'invalid inference result')
            if model == 'doc-ocr':
                require('HELLO' in result.get('result',{}).get('text',''), 'OCR fixture text missing')
            else:
                require(not result['result']['text'].strip(), 'silence fixture output invalid')
            passed(model + '-job')
        spec = importlib.util.spec_from_file_location('smoke_ws_client', 'test_ws_client.py')
        websocket_client = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(websocket_client)
        for model in ('asr','doc-ocr'):
            output = io.StringIO()
            with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
                status = asyncio.run(asyncio.wait_for(websocket_client.test_streaming(api_key=key, model_name=model, audio_file=str(fixtures[model])), 120))
            require(status == 0 and 'FINAL_RESULT=yes' in output.getvalue().splitlines(), 'WebSocket final result missing')
            passed('ws-' + model)
        rate_key = issue(2)
        codes = [call('POST', '/v1/infer/doc-ocr', rate_key,
                      files={'file':('sample.jpg', fixtures['doc-ocr'].read_bytes(), 'image/jpeg')})[0] for _ in range(3)]
        require(codes == [200,200,429], 'rate limit check failed')
        passed('rate-limit')
        state.update(db('elevate', key_hash=hashlib.sha256(key.encode()).hexdigest()))
        code, result = call('PATCH', '/v1/models/' + before['model']['id'], key,
                            json={'description':'temporary smoke check'})
        require(code == 200 and isinstance(result, dict) and result.get('status') == 'updated', 'admin mutation failed')
        db('check_mutation', before=before, description='temporary smoke check')
        if os.getenv('MODEL_MESH_SMOKE_INTERRUPT_AFTER_ADMIN') == '1':
            signal.raise_signal(signal.SIGTERM)
        db('restore', before=before)
        passed('admin-patch')
        result = poll(submit('doc-ocr', b'not an image'))
        require(result.get('status') == 'failed' and result.get('error') == 'Invalid image data', 'invalid upload must fail with the expected input error')
        passed('bad-upload')
        for model in ('doc-ocr','asr') if args.latency else ():
            elapsed = []
            unsuccessful = []
            for _ in range(args.latency):
                started = time.perf_counter()
                try:
                    deadline = time.monotonic() + 180
                    result = poll(submit(model, deadline=deadline), deadline)
                    valid = result.get('status') == 'success' and isinstance(result.get('result'), dict) and isinstance(result['result'].get('text'), str)
                    if model == 'doc-ocr':
                        valid = valid and 'HELLO' in result['result']['text']
                    else:
                        valid = valid and not result['result']['text'].strip()
                    (elapsed if valid else unsuccessful).append(time.perf_counter() - started)
                except (SmokeFailure, httpx.HTTPError):
                    unsuccessful.append(time.perf_counter() - started)
            def quantile(p):
                ordered = sorted(elapsed)
                if not ordered:
                    return None
                r = (len(ordered) - 1) * p
                return ordered[math.floor(r)] + (ordered[math.ceil(r)] - ordered[math.floor(r)]) * (r - math.floor(r))
            print('LATENCY ' + json.dumps({'model': model, 'offered': args.latency, 'successful_seconds': elapsed,
                  'unsuccessful_seconds': unsuccessful, 'p50_seconds': quantile(.5), 'p95_seconds': quantile(.95),
                  'p99_seconds': quantile(.99), 'units': 'seconds', 'clock': 'perf_counter',
                  'success_count': len(elapsed), 'unsuccessful_count': len(unsuccessful),
                  'min_seconds': min(elapsed) if elapsed else None, 'max_seconds': max(elapsed) if elapsed else None,
                  'mean_seconds': statistics.mean(elapsed) if elapsed else None,
                  'spread_seconds': max(elapsed)-min(elapsed) if elapsed else None,
                  'boundary': 'before submission to first observed terminal', 'poll_seconds': .1,
                  'percentile': 'linear r=(n-1)p; small-sample tail estimate'}, allow_nan=False))
            require(not unsuccessful, 'latency samples include unsuccessful outcomes')
    exit_code = 0
except InterruptedError:
    print('SMOKE: interrupted; cleaning temporary access', flush=True)
except SmokeFailure as error:
    print('SMOKE: FAIL ' + str(error), flush=True)
except Exception:
    # Never publish raw HTTP/WebSocket/subprocess exceptions or captured output.
    print('SMOKE: FAIL check or configuration failed; raw output withheld', flush=True)
finally:
    if verified:
        cleanup_failed = False
        try:
            db('restore', before=before)
        except Exception:
            cleanup_failed = True
        try:
            db('remove', before=before)
        except Exception:
            cleanup_failed = True
        if cleanup_failed:
            print('CHECK cleanup: FAIL inspect the dedicated smoke database', flush=True)
            exit_code = 1
        else:
            passed('cleanup')
print('SMOKE: PASS' if exit_code == 0 else 'SMOKE: FAIL', flush=True)
sys.exit(exit_code)
PY
