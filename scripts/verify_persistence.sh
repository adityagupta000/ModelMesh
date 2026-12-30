#!/usr/bin/env bash
# Dedicated P10 fixtures only. Never point this at retained test/smoke Redis.
set -euo pipefail
export MSYS_NO_PATHCONV=1
root=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
cd "$root"
"${MODEL_MESH_PYTHON:-python}" - "$@" <<'PY'
import argparse
import asyncio
from contextlib import suppress
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
import time
from urllib.parse import urlsplit
import uuid

ROOT = Path.cwd().resolve()
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'workers'))

from redis.asyncio import Redis
from queue_store import (admit_job, begin_job, finish_job, schedule_retry, read_job,
                         lookup_idempotency, IdempotencyConflict, DEADLINES, PAYLOAD_BYTES,
                         DLQ, stream_key, group_name, retry_key)
from shared.consumer import Consumer

WORKERS = ('doc-ocr-worker', 'asr-worker')


def command(*args):
    result = subprocess.run(args, capture_output=True, text=True, timeout=180)
    if result.returncode:
        raise RuntimeError('Owned persistence operation failed: ' + args[0])
    return result.stdout.strip()


def require(condition, message):
    if not condition:
        raise ValueError(message)


def guard(args):
    parsed = urlsplit(args.redis_url)
    require(parsed.scheme == 'redis' and parsed.hostname == '127.0.0.1'
            and parsed.port and parsed.port not in (6379, 16379)
            and parsed.path in {f'/{n}' for n in range(3, 16)}
            and not parsed.username and not parsed.password and not parsed.query and not parsed.fragment,
            'Refusing non-isolated Redis URL')
    if args.context:
        # Reject an unrelated context before even reading its kubeconfig or contacting it.
        require(args.context == 'modelmesh-p10' and args.namespace == 'modelmesh'
                and args.operation == 'pod-replace' and args.kubeconfig,
                'Refusing unrelated Kubernetes context or namespace')
        kubectl = ['kubectl', '--kubeconfig', args.kubeconfig, '--context', args.context]
        config = json.loads(command(*kubectl, 'config', 'view', '--minify', '-o', 'json'))
        server = urlsplit(config['clusters'][0]['cluster']['server'])
        require(server.scheme == 'https' and server.hostname == '127.0.0.1', 'Local API required')
        node = json.loads(command(*kubectl, 'get', 'node', 'modelmesh-p10', '-o', 'json'))
        require(node['metadata']['labels'].get('minikube.k8s.io/name') == args.context, 'Wrong minikube node')
        namespace = json.loads(command(*kubectl, 'get', 'namespace', args.namespace, '-o', 'json'))
        require(namespace['metadata'].get('labels', {}).get('modelmesh.phase') == 'P10', 'Namespace not P10-owned')
        k = kubectl + ['-n', args.namespace]
        pods = json.loads(command(*k, 'get', 'pods', '-l', 'app=redis', '-o', 'json'))['items']
        require(len(pods) == 1, 'Exactly one Redis pod required')
        pod = pods[0]
        require(any(v.get('persistentVolumeClaim', {}).get('claimName') == 'redisdata'
                    for v in pod['spec']['volumes']), 'Redis PVC required')
        pvc = json.loads(command(*k, 'get', 'pvc', 'redisdata', '-o', 'json'))
        require(pvc['status']['phase'] == 'Bound', 'Bound PVC required')
        return {'kind': 'kubernetes', 'pod': pod['metadata']['name'], 'pod_uid': pod['metadata']['uid'],
                'pvc_uid': pvc['metadata']['uid'], 'volume': pvc['spec']['volumeName'], 'kubectl': k}
    require(args.operation in ('restart', 'recreate', 'abrupt') and args.container and args.project
            and re.fullmatch(r'modelmesh-p10-[a-z0-9-]+', args.project), 'Dedicated P10 project required')
    item = json.loads(command('docker', 'inspect', args.container))[0]
    labels = item['Config'].get('Labels') or {}
    require(labels.get('modelmesh.phase') == 'P10'
            and labels.get('modelmesh.purpose') == 'persistence-verification'
            and labels.get('com.docker.compose.project') == args.project, 'Container ownership mismatch')
    volume, network = args.project + '_redisdata', args.project + '_default'
    require(item['Config']['Image'] == 'redis:7-alpine'
            and len(item['Mounts']) == 1 and item['Mounts'][0].get('Name') == volume
            and item['Mounts'][0]['Destination'] == '/data'
            and list(item['NetworkSettings']['Networks']) == [network]
            and item['NetworkSettings']['Ports'].get('6379/tcp') ==
                [{'HostIp': '127.0.0.1', 'HostPort': str(parsed.port)}], 'Target mount/network/endpoint mismatch')
    for kind, name in [('volume', volume), ('network', network)]:
        resource = json.loads(command('docker', kind, 'inspect', name))[0]
        require(resource.get('Labels', {}).get('com.docker.compose.project') == args.project,
                'Storage/network ownership mismatch')
    require(command('docker', 'ps', '-aq', '--no-trunc', '--filter', 'volume=' + volume).split() == [item['Id']],
            'Volume must have exactly one writer')
    return {'kind': 'docker', 'container': item['Id'], 'volume': volume, 'network': network, 'item': item}


async def snapshot(redis, ids, bindings):
    def decoded(values):
        return {k.decode(): v.decode() for k, v in values.items()}
    jobs, payloads, groups = {}, {}, {}
    for ident in ids:
        jobs[ident] = decoded(await redis.hgetall('job:' + ident))
        payload = await redis.get('payload:' + ident)
        payloads[ident] = hashlib.sha256(payload).hexdigest() if payload is not None else None
    for worker in WORKERS:
        pending = await redis.xpending_range(stream_key(worker), group_name(worker), '-', '+', 100)
        groups[worker] = {'pending': [{k: (v.decode() if isinstance(v, bytes) else v)
                                     for k, v in row.items() if k != 'time_since_delivered'} for row in pending],
                          'entries': [(entry.decode(), decoded(fields)) for entry, fields in await redis.xrange(stream_key(worker))],
                          'groups': [{k: (v.decode() if isinstance(v, bytes) else v) for k, v in row.items()
                                      if k in ('name', 'last-delivered-id', 'pending')}
                                     for row in await redis.xinfo_groups(stream_key(worker))]}
    return {'jobs': jobs, 'payload_sha256': payloads, 'groups': groups,
            'deadlines': [(v.decode(), score) for v, score in await redis.zrange(DEADLINES, 0, -1, withscores=True)],
            'bytes': int(await redis.get(PAYLOAD_BYTES) or 0),
            'retries': {w: [(v.decode(), s) for v, s in await redis.zrange(retry_key(w), 0, -1, withscores=True)] for w in WORKERS},
            'bindings': {b: decoded(await redis.hgetall(b)) for b in bindings},
            'dlq': [(entry.decode(), decoded(fields)) for entry, fields in await redis.xrange(DLQ)]}


async def verify(args):
    output = Path(args.output).expanduser().resolve()
    require(not output.is_relative_to(ROOT) and not output.exists(), 'New evidence directory outside checkout required')
    target = guard(args)
    output.mkdir(parents=True)
    def save(name, value):
        (output / name).write_text(json.dumps(value, indent=2), encoding='utf-8')
    save('target.json', {k: v for k, v in target.items() if k not in ('item', 'kubectl')})
    redis = Redis.from_url(args.redis_url, socket_connect_timeout=2, socket_timeout=5)
    tasks, scaled = [], []
    forwarding = None
    forward_log = None
    def start_forward():
        nonlocal forwarding, forward_log
        forward_log = (output / 'port-forward.log').open('a', encoding='utf-8')
        forwarding = subprocess.Popen(target['kubectl'] + ['port-forward', 'service/redis',
            str(urlsplit(args.redis_url).port) + ':6379', '--address=127.0.0.1'],
            stdout=forward_log, stderr=subprocess.STDOUT,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    def stop_forward():
        nonlocal forwarding, forward_log
        if forwarding is not None:
            forwarding.terminate()
            try:
                forwarding.wait(timeout=5)
            except subprocess.TimeoutExpired:
                forwarding.kill(); forwarding.wait(timeout=5)
            forwarding = None
        if forward_log is not None:
            forward_log.close(); forward_log = None
    try:
        if target['kind'] == 'kubernetes':
            start_forward()
            async with asyncio.timeout(30):
                while True:
                    try:
                        await redis.ping(); break
                    except Exception:
                        await asyncio.sleep(.1)
        inside = (['docker', 'exec', target['container']] if target['kind'] == 'docker'
                  else target['kubectl'] + ['exec', target['pod'], '--'])
        server = await redis.info('server')
        require('run_id:' + server['run_id'] in command(*inside, 'redis-cli', 'INFO', 'server'), 'Endpoint identity mismatch')
        config = await redis.config_get('appendonly', 'appendfsync', 'maxmemory', 'maxmemory-policy', 'dir', 'save')
        require(config['appendonly'] == 'yes' and config['appendfsync'] == 'everysec'
                and config['maxmemory-policy'] == 'noeviction' and int(config['maxmemory']) > 0
                and config['dir'] == '/data', 'AOF/everysec/bounded noeviction required')
        require(await redis.dbsize() == 0, 'Experiment DB must be empty; nothing will be flushed')
        if target['kind'] == 'kubernetes':
            for worker in WORKERS:
                deployment = json.loads(command(*target['kubectl'], 'get', 'deployment', worker, '-o', 'json'))
                scaled.append((worker, deployment['spec']['replicas']))
                command(*target['kubectl'], 'scale', 'deployment/' + worker, '--replicas=0')
                command(*target['kubectl'], 'rollout', 'status', 'deployment/' + worker, '--timeout=120s')
        ids, bindings, responses = [], [], []
        for worker in WORKERS:
            await redis.xgroup_create(stream_key(worker), group_name(worker), id='0', mkstream=True)
        for n, worker in enumerate([WORKERS[0]] * 4 + [WORKERS[1]] * 3):
            ident = str(uuid.uuid4()); binding = 'inference:idempotency:p10:' + ident
            response = {'job_id': ident, 'status': 'queued', 'model': 'p10-fixture', 'version': 'v1' if n < 4 else 'v10'}
            await admit_job(redis, ident, 'p10-owner', worker, 'p10-model', 'p10-fixture', response['version'],
                            'p10-fixture-key', bytes([n]) * 256, binding_key=binding,
                            fingerprint='fixture-fingerprint', response=response)
            ids.append(ident); bindings.append(binding); responses.append(response)
        last_ack = time.perf_counter()
        for worker, count in [(WORKERS[0], 3), (WORKERS[1], 1)]:
            for n in range(count):
                entry, fields = (await redis.xreadgroup(group_name(worker), 'p10-original', {stream_key(worker): '>'}, count=1))[0][1][0]
                ident = fields[b'job_id'].decode()
                active = await begin_job(redis, ident, worker, entry, 'p10-original', '')
                require(active['attempt'] == 1, 'Initial attempt must be one')
                if worker == WORKERS[1]:
                    await schedule_retry(redis, ident, worker, entry, 'p10-original', 1)
                elif n < 2:
                    await finish_job(redis, ident, worker, entry, 'p10-original', '1',
                                     result={'saved': True} if n == 0 else None,
                                     error_code='' if n == 0 else 'invalid_input')
        await redis.set('p10:rate-counter', 1, px=60000)
        await redis.set('p10:expires', 1, px=3000)
        last_write_ack = time.perf_counter()
        before = await snapshot(redis, ids, bindings)
        save('before.json', {'acknowledged_job_admissions': len(ids), 'acknowledged_job_ids': ids,
                             'snapshot': before, 'config': config, 'version': server['redis_version'],
                             'persistence': await redis.info('persistence'),
                             'expiration_times': {b: await redis.pexpiretime(b) for b in bindings}})
        # This is the deliberate already-synced case; abrupt deliberately omits this wait.
        if args.operation != 'abrupt':
            await asyncio.sleep(1.1)
        save('pre-stop-persistence.json', await redis.info('persistence'))
        again = guard(args)
        require(again['volume'] == target['volume'], 'Storage identity changed')
        elapsed_to_stop = time.perf_counter() - last_ack
        last_write_to_stop = time.perf_counter() - last_write_ack
        started = time.perf_counter()
        if target['kind'] == 'kubernetes':
            stop_forward()
            command(*target['kubectl'], 'delete', 'pod', target['pod'], '--wait=true', '--timeout=120s')
            command(*target['kubectl'], 'rollout', 'status', 'deployment/redis', '--timeout=120s')
            pvc = json.loads(command(*target['kubectl'], 'get', 'pvc', 'redisdata', '-o', 'json'))
            require(pvc['metadata']['uid'] == target['pvc_uid'], 'PVC replaced')
            pods = json.loads(command(*target['kubectl'], 'get', 'pods', '-l', 'app=redis', '-o', 'json'))['items']
            require(len(pods) == 1 and pods[0]['metadata']['uid'] != target['pod_uid'], 'Pod was not replaced')
            save('replacement.json', {'pod_uid': pods[0]['metadata']['uid'], 'pvc_uid': pvc['metadata']['uid'],
                                       'volume': pvc['spec']['volumeName']})
            start_forward()
        else:
            item = target['item']
            if args.operation == 'abrupt':
                command('docker', 'kill', '--signal', 'KILL', target['container'])
                command('docker', 'start', target['container'])
            elif args.operation == 'restart':
                command('docker', 'restart', '--time', '20', target['container'])
            else:
                command('docker', 'stop', '--time', '20', target['container'])
                command('docker', 'rm', target['container'])
                labels = ['--label', 'modelmesh.phase=P10', '--label', 'modelmesh.purpose=persistence-verification',
                          '--label', 'com.docker.compose.project=' + args.project]
                command('docker', 'run', '-d', '--name', args.container, *labels, '--network', target['network'],
                        '--memory', str(item['HostConfig']['Memory']), '-p', '127.0.0.1:' + str(urlsplit(args.redis_url).port) + ':6379',
                        '--mount', 'type=volume,source=' + target['volume'] + ',target=/data', 'redis:7-alpine', *item['Config']['Cmd'])
        await redis.aclose()
        redis = Redis.from_url(args.redis_url, socket_connect_timeout=2, socket_timeout=5)
        async with asyncio.timeout(60):
            while True:
                try:
                    await redis.ping(); break
                except Exception:
                    await asyncio.sleep(.1)
        recovered = await snapshot(redis, ids, bindings)
        save('recovered.json', recovered)
        recovered_ids = {ident for ident, values in recovered['jobs'].items() if values}
        unexpected = {key.decode()[4:] async for key in redis.scan_iter('job:*')} - set(ids)
        reconciliation = {'accepted_ids': ids, 'recovered_ids': sorted(recovered_ids), 'missing_ids': sorted(set(ids) - recovered_ids),
                          'unexpected_ids': sorted(unexpected), 'recovered_percent': len(recovered_ids) / len(ids) * 100,
                          'loss_percent': len(set(ids) - recovered_ids) / len(ids) * 100,
                          'snapshot_equal': before == recovered, 'restart_seconds': time.perf_counter() - started,
                          'last_admission_ack_to_stop_seconds': elapsed_to_stop,
                          'last_write_ack_to_stop_command_seconds': last_write_to_stop,
                          'operation': args.operation, 'scope': 'Process/container/pod failure only; not host, power or disk failure'}
        save('reconciliation.json', reconciliation)
        require(before == recovered and recovered_ids == set(ids) and not unexpected, 'Recovered state differs; evidence retained')
        for binding, response in zip(bindings, responses):
            require(await lookup_idempotency(redis, binding, 'fixture-fingerprint') == response, 'Original replay metadata lost')
        try:
            await lookup_idempotency(redis, bindings[-1], 'conflicting-fingerprint')
        except IdempotencyConflict:
            pass
        else:
            raise ValueError('Conflicting replay accepted')
        for worker in WORKERS:
            consumer = Consumer(worker, lambda payload: {'bytes': len(payload), 'inference': 'stub'}, lambda *args: None)
            consumer.REDIS_URL = args.redis_url; consumer.RECLAIM_IDLE_MS = 100
            tasks.append(asyncio.create_task(consumer.consume_loop()))
        async with asyncio.timeout(30):
            while await redis.zcard(DEADLINES):
                for task in tasks:
                    if task.done(): task.result()
                await asyncio.sleep(.05)
        results = {ident: await read_job(redis, ident, 'p10-owner') for ident in ids}
        starts = {ident: int(await redis.hget('job:' + ident, 'starts')) for ident in ids}
        require(all(result['status'] in ('success', 'failed') for result in results.values())
                and all(1 <= count <= 4 for count in starts.values())
                and int(await redis.get(PAYLOAD_BYTES)) == 0, 'Terminal/capacity reconciliation failed')
        require(results[ids[0]]['result'] == {'saved': True} and results[ids[1]]['status'] == 'failed', 'Saved terminal result changed')
        require(await read_job(redis, ids[0], 'foreign-owner') is None, 'Owner boundary lost')
        async with asyncio.timeout(5):
            while await redis.exists('p10:expires'): await asyncio.sleep(.05)
        require(0 < await redis.pttl('p10:rate-counter') <= 60000, 'Rate counter expiration lost')
        require(all([0 < await redis.pttl(binding) <= 7200000 for binding in bindings]), 'Terminal replay TTL lost')
        for worker in WORKERS:
            require((await redis.xpending(stream_key(worker), group_name(worker)))['pending'] == 0
                    and await redis.zcard(retry_key(worker)) == 0 and await redis.xlen(stream_key(worker)) == 0,
                    'Pending/delayed work remains')
        save('final.json', {'results': results, 'starts': starts, 'active': await redis.zcard(DEADLINES),
                            'reserved_bytes': int(await redis.get(PAYLOAD_BYTES)), 'dlq_count': await redis.xlen(DLQ),
                            'persistence': await redis.info('persistence'), 'inference': 'deterministic stub', 'exit_code': 0})
        print(json.dumps(reconciliation)); print('PERSISTENCE VERIFICATION PASSED')
    finally:
        for task in tasks: task.cancel()
        for task in tasks:
            with suppress(asyncio.CancelledError): await task
        await redis.aclose()
        stop_forward()
        for worker, replicas in scaled:
            command(*target['kubectl'], 'scale', 'deployment/' + worker, '--replicas=' + str(replicas))


parser = argparse.ArgumentParser(description='Verify only dedicated P10 Redis persistence fixtures; never flushes Redis.')
parser.add_argument('--redis-url', required=True)
parser.add_argument('--output', required=True)
parser.add_argument('--project')
parser.add_argument('--container')
parser.add_argument('--context')
parser.add_argument('--kubeconfig')
parser.add_argument('--namespace', default='modelmesh')
parser.add_argument('--operation', choices=['restart', 'recreate', 'abrupt', 'pod-replace'], default='restart')
try:
    asyncio.run(verify(parser.parse_args()))
except ValueError as exc:
    print('REFUSED: ' + str(exc), file=sys.stderr)
    raise SystemExit(2)
PY
