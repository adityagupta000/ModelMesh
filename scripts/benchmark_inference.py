#!/usr/bin/env python3
"""Small submit-to-terminal recorder and independently runnable row summarizer.

Credentials come from MODEL_MESH_BENCH_KEY, never command arguments or output.
Record mode is closed-loop: each slot submits again after observing a terminal
outcome. Offsets use one monotonic origin and include draining up to the cutoff.
The caller owns disposable credentials and run-state cleanup; no Redis deletion
or account mutation is performed by this client.
"""
import argparse
import asyncio
from collections import Counter, defaultdict
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import statistics
import time
from urllib.parse import urlsplit

import httpx


def percentile(values, p):
    if not 0 <= p <= 1 or any(not math.isfinite(v) or v < 0 for v in values):
        raise ValueError('invalid distribution')
    values = sorted(values)
    if not values:
        return None
    rank = (len(values) - 1) * p
    low, high = math.floor(rank), math.ceil(rank)
    return values[low] + (values[high] - values[low]) * (rank - low)


def distribution(values):
    return {'n': len(values), 'units': 'seconds', 'single_observation': len(values) == 1,
            'min': min(values) if values else None, 'max': max(values) if values else None,
            'mean': statistics.mean(values) if values else None,
            'spread': max(values) - min(values) if values else None,
            **{label: percentile(values, p) for label, p in (('p50', .5), ('p95', .95), ('p99', .99))}}


def summarize(rows):
    """Reconcile each run, then recompute pooled distributions from raw rows."""
    groups = defaultdict(list)
    seen = set()
    for row in rows:
        identity = (row['run'], row['sequence'])
        if identity in seen:
            raise ValueError('duplicate request record')
        seen.add(identity)
        for name in ('submit_offset', 'response_offset'):
            if not math.isfinite(row[name]) or row[name] < 0:
                raise ValueError('invalid timestamp')
        if row['response_offset'] < row['submit_offset']:
            raise ValueError('negative enqueue duration')
        terminal = row['terminal_offset']
        if terminal is not None and (not math.isfinite(terminal) or terminal < row['response_offset']):
            raise ValueError('invalid terminal timestamp')
        if row['outcome'] == 'success' and (not row['accepted'] or not row['job_ref'] or terminal is None):
            raise ValueError('success without accepted terminal observation')
        groups[row['run']].append(row)
    for samples in groups.values():
        for field in ('scenario', 'model', 'fixture_id', 'target_concurrency', 'warmup', 'run_elapsed_seconds'):
            if len({r[field] for r in samples}) != 1:
                raise ValueError('mixed run metadata')

    def calculate(samples, wall=None):
        planned = [r for r in samples if not r['warmup']]
        measured = [r for r in planned if r.get('attempted', True)]
        accepted = [r for r in measured if r['accepted']]
        jobs = defaultdict(list)
        for row in accepted:
            if not row['job_ref']:
                raise ValueError('accepted response missing pseudonymous ID')
            jobs[row['job_ref']].append(row)
        # Conflicting observations are invalid rather than silently pooled.
        for records in jobs.values():
            outcomes = {r['outcome'] for r in records if r['outcome'] in ('success', 'failed')}
            if len(outcomes) > 1:
                raise ValueError('conflicting terminal observations')
        successes = [next(r for r in records if r['outcome'] == 'success')
                     for records in jobs.values() if any(r['outcome'] == 'success' for r in records)]
        failed = sum(any(r['outcome'] == 'failed' for r in records) for records in jobs.values())
        refused = sum(r['classification'] == 'explicit_rejection' for r in measured)
        seconds = wall if wall is not None else (max((r['run_elapsed_seconds'] for r in measured), default=0))
        n = len(measured)
        return {'planned_requests': len(planned), 'not_submitted': len(planned) - n,
                'offered_requests': n, 'warmup_requests': sum(r['warmup'] for r in samples),
                'accepted_responses': len(accepted), 'unique_accepted_jobs': len(jobs),
                'replayed_responses': len(accepted) - len(jobs), 'explicit_rejections': refused,
                'unknown_submission_outcomes': n - len(accepted) - refused,
                'successful_jobs': len(successes), 'failed_jobs': failed,
                'unresolved_jobs': len(jobs) - len(successes) - failed,
                'poll_errors': sum(r['poll_errors'] for r in measured),
                'missing_observations': sum(r['missing_polls'] for r in measured),
                'http_codes': dict(sorted(Counter(str(r['http_code']) for r in measured).items())),
                'observed_wall_seconds_including_drain': seconds,
                'offered_requests_per_second': n / seconds if seconds else None,
                'accepted_responses_per_second': len(accepted) / seconds if seconds else None,
                'successful_jobs_per_second': len(successes) / seconds if seconds else None,
                'admission_percent': 100 * len(accepted) / n if n else None,
                'explicit_refusal_percent': 100 * refused / n if n else None,
                'accepted_job_success_percent': 100 * len(successes) / len(jobs) if jobs else None,
                'enqueue_success': distribution([r['response_offset'] - r['submit_offset'] for r in successes]),
                'end_to_end_success': distribution([r['terminal_offset'] - r['submit_offset'] for r in successes]),
                'end_to_end_failed': distribution([r['terminal_offset'] - r['submit_offset'] for r in measured
                                                  if r['outcome'] == 'failed' and r['terminal_offset'] is not None]),
                'duplicate_execution': None, 'duplicate_final_effects': None, 'dlq_membership': None}

    runs = {name: calculate(samples) for name, samples in sorted(groups.items())}
    pooled = defaultdict(list)
    for samples in groups.values():
        first = samples[0]
        pooled[(first['scenario'], first['model'], first['fixture_id'], first['target_concurrency'],
                first.get('consumer_count'))].extend(samples)
    return {'schema_version': 1, 'percentile_method': 'linear r=(n-1)p; interpolate floor/ceil',
            'rounding': 'unrounded JSON numbers; presentation only may round to 3 decimals',
            'latency_boundary': 'monotonic submission to first observed terminal; polling estimate, not worker duration',
            'tail_limit': 'small samples do not establish a robust p99 or capacity bound',
            'formulas': {'successful_jobs_per_second': 'distinct successful jobs / wall seconds including drain',
                         'offered_requests_per_second': 'offered requests / wall seconds including drain',
                         'admission_percent': '100 * accepted responses / offered requests',
                         'accepted_job_success_percent': '100 * unique successful jobs / unique accepted jobs'},
            'runs': runs,
            'pooled': [{'scenario': k[0], 'model': k[1], 'fixture_id': k[2], 'target_concurrency': k[3],
                        'consumer_count': k[4],
                        'repetitions': len({r['run'] for r in v if not r['warmup']}),
                        **calculate(v, math.fsum(runs[name]['observed_wall_seconds_including_drain']
                                                 for name in sorted({r['run'] for r in v})))}
                       for k, v in sorted(pooled.items())]}


def output_valid(model, result):
    return isinstance(result, dict) and isinstance(result.get('text'), str) and (
        ('HELLO' in result['text']) if model == 'doc-ocr' else not result['text'].strip())


async def record(client, *, model, payload, fixture_id, run, count, concurrency, deadline_seconds,
                 poll_interval=.1, warmup=False, consumer_count=None, clock=time.monotonic, sleep=asyncio.sleep):
    origin = clock()
    deadline = origin + deadline_seconds
    rows = []
    active = 0
    utc = datetime.now(timezone.utc).isoformat()
    semaphore = asyncio.Semaphore(concurrency)

    async def one(sequence):
        nonlocal active
        async with semaphore:
            started = clock()
            active += 1
            row = {'run': run, 'scenario': 'closed-loop-submit-to-terminal', 'model': model,
                   'fixture_id': fixture_id, 'sequence': sequence, 'job_ref': None, 'warmup': warmup,
                   'target_concurrency': concurrency, 'observed_concurrency': active, 'consumer_count': consumer_count,
                   'scheduled_submit_offset': None, 'submit_offset': started - origin,
                   'response_offset': started - origin, 'http_code': None, 'accepted': False, 'attempted': False,
                   'processing_offset': None, 'terminal_offset': None, 'retry_count': None,
                   'outcome': 'unknown', 'classification': 'unknown_submission',
                   'poll_count': 0, 'poll_errors': 0, 'missing_polls': 0, 'utc_origin': utc}
            try:
                if started >= deadline:
                    row.update(outcome='not_submitted', classification='deadline_before_submit')
                    return row
                row['attempted'] = True
                response = await asyncio.wait_for(
                    client.post('/v1/infer/' + model, files={'file': ('fixture', payload)},
                                timeout=max(.001, deadline - clock())), timeout=max(.001, deadline - clock()))
                row.update(response_offset=clock() - origin, http_code=response.status_code)
                if response.status_code != 200:
                    definite = response.status_code in (400, 401, 403, 409, 413, 422, 429)
                    if response.status_code == 503:
                        # HTTP status alone cannot establish definite refusal.
                        # The gateway explicitly distinguishes ambiguous admission.
                        try:
                            detail = response.json().get('detail', '')
                        except (ValueError, AttributeError):
                            detail = ''
                        definite = detail in ('Queue capacity reached; try again later',
                                              'Queue temporarily unavailable: insufficient safe capacity',
                                              'Queue service unavailable')
                    row.update(outcome='rejected', classification=(
                        'explicit_rejection' if definite
                        else 'unknown_submission'))
                    return row
                value = response.json()
                job = value.get('job_id') if isinstance(value, dict) else None
                if not isinstance(job, str) or not job.strip() or value.get('status') != 'queued':
                    row.update(classification='invalid_submission_response')
                    return row
                row.update(accepted=True, job_ref=hashlib.sha256((run + ':' + job).encode()).hexdigest()[:24],
                           outcome='unresolved', classification='deadline')
                while clock() < deadline:
                    row['poll_count'] += 1
                    try:
                        poll = await asyncio.wait_for(
                            client.get('/v1/jobs/' + job, timeout=max(.001, deadline - clock())),
                            timeout=max(.001, deadline - clock()))
                        observed = clock() - origin
                        if observed >= deadline_seconds:
                            break
                        if poll.status_code != 200:
                            row['poll_errors'] += 1
                            row['missing_polls'] += int(poll.status_code == 404)
                            row['classification'] = 'missing_or_wrong_owner' if poll.status_code == 404 else 'poll_http_error'
                        else:
                            state = poll.json()
                            status = state.get('status') if isinstance(state, dict) else None
                            if status == 'processing' and row['processing_offset'] is None:
                                row['processing_offset'] = observed
                            if status in ('success', 'failed'):
                                valid = status == 'success' and output_valid(model, state.get('result'))
                                row.update(terminal_offset=observed, outcome='success' if valid else 'failed',
                                           classification='validated_fixture' if valid else (
                                               'invalid_model_output' if status == 'success' else 'terminal_failure'))
                                break
                            if status not in ('queued', 'processing'):
                                row['poll_errors'] += 1
                                row['classification'] = 'invalid_poll_response'
                    except (httpx.HTTPError, ValueError, TypeError, TimeoutError):
                        row['poll_errors'] += 1
                        row['classification'] = 'poll_transport_or_response'
                    await sleep(min(poll_interval, max(0, deadline - clock())))
            except (httpx.HTTPError, ValueError, TypeError, TimeoutError):
                row.update(classification='submission_transport_or_response', response_offset=clock() - origin)
            finally:
                active -= 1
                row['response_offset'] = max(row['response_offset'], row['submit_offset'])
            return row

    rows = await asyncio.gather(*(one(n) for n in range(1, count + 1)))
    elapsed = clock() - origin
    for row in rows:
        row['run_elapsed_seconds'] = elapsed
    return rows


def success_exit(rows):
    return 0 if rows and all(r['outcome'] == 'success' for r in rows) else 1


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='mode', required=True)
    summary = sub.add_parser('summarize')
    summary.add_argument('--requests', required=True)
    summary.add_argument('--output', required=True)
    run = sub.add_parser('record')
    run.add_argument('--base', default='http://127.0.0.1:18000')
    run.add_argument('--model', choices=('doc-ocr', 'asr'), required=True)
    run.add_argument('--fixture', required=True)
    run.add_argument('--run', required=True)
    run.add_argument('--output', required=True)
    run.add_argument('--count', type=int, default=6)
    run.add_argument('--concurrency', type=int, default=3)
    run.add_argument('--deadline-seconds', type=float, default=120)
    run.add_argument('--poll-interval', type=float, default=.1)
    run.add_argument('--warmup', action='store_true')
    run.add_argument('--consumers', type=int, choices=(1, 3), help='verified runtime consumer count; metadata only')
    args = parser.parse_args(argv)
    if args.mode == 'summarize':
        rows = [json.loads(line) for line in Path(args.requests).read_text().splitlines() if line.strip()]
        result = summarize(rows)
        with Path(args.output).open('x', encoding='utf-8') as stream:
            json.dump(result, stream, indent=2, allow_nan=False)
            stream.write('\n')
        return 0
    base = urlsplit(args.base)
    if (base.scheme not in ('http', 'https') or base.hostname not in ('localhost', '127.0.0.1')
            or base.username or base.password or base.path not in ('', '/') or base.query or base.fragment):
        parser.error('record requires an isolated loopback gateway origin')
    if min(args.count, args.concurrency, args.deadline_seconds, args.poll_interval) <= 0:
        parser.error('count, concurrency, deadline and polling must be positive')
    key = os.environ.get('MODEL_MESH_BENCH_KEY', '')
    if not key:
        parser.error('set MODEL_MESH_BENCH_KEY privately')
    payload = Path(args.fixture).read_bytes()

    async def execute():
        async with httpx.AsyncClient(base_url=args.base, headers={'Authorization': 'Bearer ' + key},
                                     follow_redirects=False) as client:
            return await record(client, model=args.model, payload=payload,
                                fixture_id=hashlib.sha256(payload).hexdigest(), run=args.run,
                                count=args.count, concurrency=args.concurrency,
                                deadline_seconds=args.deadline_seconds, poll_interval=args.poll_interval,
                                warmup=args.warmup, consumer_count=args.consumers)
    # Refuse overwriting before making network requests.
    with Path(args.output).open('x', encoding='utf-8') as stream:
        rows = asyncio.run(execute())
        for row in rows:
            stream.write(json.dumps(row, allow_nan=False) + '\n')
    return success_exit(rows)


if __name__ == '__main__':
    raise SystemExit(main())
