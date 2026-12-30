"""Tiny independently checkable measurements and canned transport failures."""
import asyncio
import importlib.util
import itertools
import json
from pathlib import Path

import httpx
import pytest

pytestmark = pytest.mark.asyncio(scope='session')

spec = importlib.util.spec_from_file_location('benchmark_inference', Path(__file__).parents[1] / 'scripts/benchmark_inference.py')
bench = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bench)


@pytest.mark.parametrize('values,p,expected', [([], .95, None), ([4], .99, 4),
    ([0, 10], .5, 5), ([30, 0, 10, 20], .95, 28.5), ([0, 10, 20, 30], .99, 29.7)])
async def test_linear_percentiles(values, p, expected):
    assert bench.percentile(values, p) == pytest.approx(expected) if expected is not None else bench.percentile(values, p) is None


async def samples(handler, count=1, **options):
    deadline_seconds = options.pop('deadline_seconds', 1)
    async with httpx.AsyncClient(base_url='http://127.0.0.1', transport=httpx.MockTransport(handler)) as client:
        return await bench.record(client, model='doc-ocr', payload=b'fixture', fixture_id='fixture', run='tiny',
                                  count=count, concurrency=2, deadline_seconds=deadline_seconds, poll_interval=.001, **options)


async def test_success_boundaries_denominators_and_replay():
    def handler(request):
        return httpx.Response(200, json={'job_id': 'same', 'status': 'queued'} if request.method == 'POST'
                              else {'status': 'success', 'result': {'text': 'HELLO'}})
    ticks = itertools.count()
    rows = await samples(handler, count=2, clock=lambda: next(ticks) / 1000)
    report = bench.summarize(rows)['runs']['tiny']
    assert report['offered_requests'] == report['accepted_responses'] == 2
    assert report['unique_accepted_jobs'] == report['successful_jobs'] == report['replayed_responses'] == 1
    assert report['accepted_job_success_percent'] == 100
    assert report['successful_jobs_per_second'] == 1 / rows[0]['run_elapsed_seconds']
    assert all(r['terminal_offset'] >= r['response_offset'] >= r['submit_offset'] for r in rows)
    assert all(r['poll_count'] == 1 for r in rows)  # Immediate poll, no initial sleep.
    assert bench.success_exit(rows) == 0


async def test_zero_elapsed_window_reports_unavailable_rates():
    rows = await samples(lambda request: httpx.Response(200, json={
        'job_id': 'x', 'status': 'queued'} if request.method == 'POST' else {
        'status': 'success', 'result': {'text': 'HELLO'}}), clock=lambda: 0)
    result = bench.summarize(rows)['runs']['tiny']
    assert result['successful_jobs'] == 1
    assert result['observed_wall_seconds_including_drain'] == 0
    assert result['successful_jobs_per_second'] is None
    assert result['offered_requests_per_second'] is None
    assert result['accepted_responses_per_second'] is None


async def test_terminal_observed_after_cutoff_remains_unresolved():
    now = [0.0]
    def handler(request):
        if request.method == 'POST':
            return httpx.Response(200, json={'job_id': 'x', 'status': 'queued'})
        now[0] = 1.001
        return httpx.Response(200, json={'status': 'success', 'result': {'text': 'HELLO'}})
    rows = await samples(handler, clock=lambda: now[0])
    assert rows[0]['accepted'] and rows[0]['terminal_offset'] is None
    assert rows[0]['outcome'] == 'unresolved'
    assert bench.summarize(rows)['runs']['tiny']['successful_jobs'] == 0
    assert bench.success_exit(rows) == 1


@pytest.mark.parametrize('code', [401, 413, 422, 429, 503])
async def test_rejections_never_enter_success_latency(code):
    rows = await samples(lambda request: httpx.Response(code, json={'detail': 'Queue capacity reached; try again later'}))
    result = bench.summarize(rows)['runs']['tiny']
    assert result['explicit_rejections'] == 1
    assert result['successful_jobs'] == result['accepted_responses'] == 0
    assert result['enqueue_success']['n'] == result['end_to_end_success']['n'] == 0
    assert bench.success_exit(rows) == 1


@pytest.mark.parametrize('body', [{}, {'job_id': '', 'status': 'queued'}, {'job_id': 'x', 'status': 'success'}, []])
async def test_invalid_submission_response(body):
    rows = await samples(lambda request: httpx.Response(200, json=body))
    assert not rows[0]['accepted']
    assert bench.summarize(rows)['runs']['tiny']['unknown_submission_outcomes'] == 1
    assert bench.success_exit(rows) == 1


@pytest.mark.parametrize('poll_code', [404, 403, 500])
async def test_missing_wrong_owner_poll_errors_and_absolute_timeout(poll_code):
    def handler(request):
        return httpx.Response(200, json={'job_id': 'private-id', 'status': 'queued'}) if request.method == 'POST' else httpx.Response(poll_code)
    rows = await samples(handler, deadline_seconds=.03)
    row = rows[0]
    assert row['outcome'] == 'unresolved' and row['terminal_offset'] is None
    assert row['poll_errors'] > 0
    assert row['missing_polls'] == (row['poll_errors'] if poll_code == 404 else 0)
    assert 'private-id' not in json.dumps(rows)
    assert bench.summarize(rows)['runs']['tiny']['unresolved_jobs'] == 1
    assert bench.success_exit(rows) == 1


@pytest.mark.parametrize('state', [{'status': 'failed', 'error': 'safe'}, {'status': 'success', 'result': {'text': 'wrong'}}])
async def test_terminal_failure_and_output_validation(state):
    rows = await samples(lambda request: httpx.Response(200, json={'job_id': 'x', 'status': 'queued'} if request.method == 'POST' else state))
    result = bench.summarize(rows)['runs']['tiny']
    assert result['failed_jobs'] == 1 and result['end_to_end_failed']['n'] == 1
    assert result['end_to_end_success']['n'] == 0
    assert bench.success_exit(rows) == 1


async def test_client_cleanup_on_transport_failure():
    closed = []
    class Transport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            raise httpx.ReadTimeout('sensitive host withheld')
        async def aclose(self):
            closed.append(True)
    async with httpx.AsyncClient(base_url='http://127.0.0.1', transport=Transport()) as client:
        rows = await bench.record(client, model='doc-ocr', payload=b'x', fixture_id='f', run='error',
                                  count=1, concurrency=1, deadline_seconds=.1)
    assert closed == [True]
    assert bench.success_exit(rows) == 1
    assert 'sensitive' not in json.dumps(rows)


async def test_duplicate_rows_and_negative_timestamps_rejected():
    rows = await samples(lambda request: httpx.Response(422))
    with pytest.raises(ValueError, match='duplicate'):
        bench.summarize(rows + rows)
    rows[0]['response_offset'] = -1
    with pytest.raises(ValueError, match='timestamp'):
        bench.summarize(rows)


async def test_independent_cli_summary_and_no_overwrite(tmp_path):
    rows = await samples(lambda request: httpx.Response(429))
    source, output = tmp_path / 'rows.jsonl', tmp_path / 'summary.json'
    source.write_text(''.join(json.dumps(r) + '\n' for r in rows))
    assert bench.main(['summarize', '--requests', str(source), '--output', str(output)]) == 0
    assert json.loads(output.read_text()) == bench.summarize(rows)
    with pytest.raises(FileExistsError):
        bench.main(['summarize', '--requests', str(source), '--output', str(output)])


async def test_fixture_determinism_and_overwrite_refusal(tmp_path):
    fixture_spec = importlib.util.spec_from_file_location('fixtures_generator', Path(__file__).parents[1] / 'scripts/make_fixtures.py')
    fixtures = importlib.util.module_from_spec(fixture_spec)
    fixture_spec.loader.exec_module(fixtures)
    first, second = fixtures.generate(tmp_path / 'one'), fixtures.generate(tmp_path / 'two')
    assert first == second
    assert first['fixtures']['sample_audio.wav']['bytes'] == 64044
    assert first['fixtures']['page_document.png']['dimensions'] == [1240, 1754]
    original = (tmp_path / 'one/sample_document.jpg').read_bytes()
    with pytest.raises(FileExistsError):
        fixtures.generate(tmp_path / 'one')
    assert (tmp_path / 'one/sample_document.jpg').read_bytes() == original


async def test_different_consumer_arms_not_pooled():
    rows = await samples(lambda request: httpx.Response(429))
    one = dict(rows[0], run='one', consumer_count=1)
    three = dict(rows[0], run='three', consumer_count=3)
    result = bench.summarize([one, three])
    assert len(result['pooled']) == 2
    assert {v['consumer_count'] for v in result['pooled']} == {1, 3}


async def test_ambiguous_503_is_unknown_not_explicit_refusal():
    rows = await samples(lambda request: httpx.Response(503, json={
        'detail': 'Job acceptance could not be confirmed; do not assume rejection'}))
    result = bench.summarize(rows)['runs']['tiny']
    assert result['explicit_rejections'] == 0
    assert result['unknown_submission_outcomes'] == 1


async def test_deadline_before_submission_is_not_offered():
    clock = iter([0, .1, .2]).__next__
    class UnusedClient:
        async def post(self, *args, **kwargs):
            pytest.fail('deadline must prevent submission')
    rows = await bench.record(UnusedClient(), model='doc-ocr', payload=b'x', fixture_id='f', run='deadline',
                              count=1, concurrency=1, deadline_seconds=.05, clock=clock)
    result = bench.summarize(rows)['runs']['deadline']
    assert result['offered_requests'] == result['unknown_submission_outcomes'] == 0
    assert result['planned_requests'] == result['not_submitted'] == 1
    assert bench.success_exit(rows) == 1


async def test_mixed_workloads_are_rejected():
    rows = await samples(lambda request: httpx.Response(429), count=2)
    rows[1]['fixture_id'] = 'different'
    with pytest.raises(ValueError, match='mixed run'):
        bench.summarize(rows)


def socket_module():
    socket_spec = importlib.util.spec_from_file_location('socket_benchmark', Path(__file__).parents[1] / 'ws_latency_compare.py')
    module = importlib.util.module_from_spec(socket_spec)
    socket_spec.loader.exec_module(module)
    return module


async def test_socket_origin_derives_secure_protocol():
    module = socket_module()
    assert module.socket_origin('https://localhost:18000') == 'wss://localhost:18000'
    assert module.socket_origin('http://127.0.0.1:18000') == 'ws://127.0.0.1:18000'
    with pytest.raises(ValueError):
        module.socket_origin('http://secret@localhost:18000')


@pytest.mark.parametrize('messages', [
    [{'status': 'ready', 'protocol': 'http'}, {'is_final': True, 'result': {'text': 'HELLO'}}],
    [{'error': 'secret internal endpoint'}],
    [{'status': 'ready', 'protocol': 'http'}, {'is_final': False, 'result': {'text': 'HELLO'}}],
    [{'status': 'ready', 'protocol': 'http'}, {'is_final': True, 'result': {'text': 'wrong'}}],
])
async def test_socket_requires_ready_final_and_correct_output(monkeypatch, messages):
    module = socket_module()
    closed = []
    class Socket:
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            closed.append(True)
        async def send(self, value):
            pass
        async def recv(self):
            return json.dumps(messages.pop(0))
    expected = len(messages) == 2 and messages[-1].get('is_final') and messages[-1].get('result', {}).get('text') == 'HELLO'
    monkeypatch.setattr(module.websockets, 'connect', lambda *a, **k: Socket())
    row = await module.attempt('http://127.0.0.1:18000', 'private-key', 'scratch', b'fixture', 'doc-ocr', 'http', 1, False, 'unary')
    assert (row['outcome'] == 'success') == bool(expected)
    assert closed == [True]
    assert 'secret' not in json.dumps(row) and 'private-key' not in json.dumps(row)


async def test_socket_timeout_is_failed_attempt(monkeypatch):
    module = socket_module()
    def timeout(*args, **kwargs):
        raise TimeoutError
    monkeypatch.setattr(module.websockets, 'connect', timeout)
    row = await module.attempt('http://127.0.0.1:18000', 'private', 'scratch', b'x', 'doc-ocr', 'http', 1, False, 'unary')
    assert row['outcome'] == 'failed' and row['failure_category'] == 'timeout'


@pytest.mark.parametrize('first_created', [True, False])
async def test_socket_registration_failure_cleans_only_created_rows(monkeypatch, tmp_path, first_created):
    module = socket_module()
    removed = []
    calls = []
    identity = '11111111-1111-4111-8111-111111111111'
    class Client:
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            pass
        async def get(self, path):
            return httpx.Response(200, json=[{'name': 'real-model', 'version': 'v1'}])
        async def post(self, path, json):
            calls.append(json)
            return httpx.Response(200, json={'id': identity}) if first_created and len(calls) == 1 else httpx.Response(409)
    monkeypatch.setenv('MODEL_MESH_BENCH_KEY', 'private-disposable-admin')
    monkeypatch.setattr(module, 'verify_smoke', lambda base: {'http://doc-ocr-worker:8001/infer', 'doc-ocr-worker:50051'})
    monkeypatch.setattr(module.httpx, 'AsyncClient', lambda **kwargs: Client())
    monkeypatch.setattr(module, 'cleanup', lambda created: removed.extend(created))
    fixture = tmp_path / 'fixture'
    fixture.write_bytes(b'fixture')
    from types import SimpleNamespace
    result = await module.compare(SimpleNamespace(base='http://127.0.0.1:18000', model='doc-ocr', fixture=fixture, count=1, warmups=1))
    assert result['run_error'] == 'configuration_or_request_failed' and result['cleanup_verified']
    assert result['attempts'] == []
    assert removed == ([{'name': calls[0]['name'], 'id': identity}] if first_created else [])
