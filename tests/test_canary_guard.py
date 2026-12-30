import canary_guard

import pytest


@pytest.mark.parametrize(
    ("stable", "canary", "canary_percent", "expected"),
    [
        (canary_guard.Stats(0, 0.0), canary_guard.Stats(0, 0.0), 0, "noop"),
        (canary_guard.Stats(10, 0.0), canary_guard.Stats(10, 0.0), 20, "hold"),
        (canary_guard.Stats(200, 0.01), canary_guard.Stats(50, 0.02), 20, "hold"),
        (canary_guard.Stats(200, 0.01), canary_guard.Stats(50, 0.30), 20, "rollback"),
        (canary_guard.Stats(200, 0.01), canary_guard.Stats(0, 0.0), 20, "rollback"),
        (canary_guard.Stats(200, 0.01), canary_guard.Stats(10, 0.50), 5, "hold"),
        (canary_guard.Stats(200, 0.40), canary_guard.Stats(50, 0.45), 20, "hold"),
        (canary_guard.Stats(200, 0.10), canary_guard.Stats(50, 0.20), 20, "hold"),
    ],
)
def test_decide_cases(stable, canary, canary_percent, expected):
    decision, _ = canary_guard.decide(
        stable, canary, canary_percent, canary_guard.Config()
    )

    assert decision == expected


def test_selects_highest_and_lowest_numeric_versions_and_ignores_middle():
    versions = [
        {"id": "v9", "version": "v9", "status": "active", "canary_percent": 0},
        {"id": "v10", "version": "v10", "status": "active", "canary_percent": 50},
        {"id": "v11", "version": "v11", "status": "active", "canary_percent": 20},
        {"id": "disabled", "version": "v12", "status": "disabled", "canary_percent": 0},
    ]

    stable, canary = canary_guard.select_stable_and_canary(versions)

    assert stable["id"] == "v9"
    assert canary["id"] == "v11"


def test_version_number_selection_orders_v10_after_v9():
    versions = [
        {"id": "v10", "version": "v10", "status": "active", "canary_percent": 20},
        {"id": "v9", "version": "v9", "status": "active", "canary_percent": 0},
    ]

    stable, canary = canary_guard.select_stable_and_canary(versions)

    assert stable["id"] == "v9"
    assert canary["id"] == "v10"


def test_zero_percent_canary_pair_remains_reportable_as_noop():
    versions = [
        {"id": "v1", "version": "v1", "status": "active", "canary_percent": 0},
        {"id": "v2", "version": "v2", "status": "active", "canary_percent": 0},
    ]

    stable, canary = canary_guard.select_stable_and_canary(versions)

    assert canary_guard.decide(
        canary_guard.Stats(0, 0.0),
        canary_guard.Stats(0, 0.0),
        canary["canary_percent"],
        canary_guard.Config(),
    ) == ("noop", "canary already at 0")
    assert stable["id"] == "v1"
    assert canary["id"] == "v2"


@pytest.mark.parametrize('n,decision', [(0, 'rollback'), (3, 'rollback'), (9, 'rollback'), (10, 'hold'), (50, 'hold')])
def test_sparse_diagnostic_never_authorizes_apply(n, decision):
    from datetime import datetime, timedelta, timezone
    stable, canary = canary_guard.Stats(200, 0), canary_guard.Stats(n, 0)
    assert canary_guard.decide(stable, canary, 20, canary_guard.Config())[0] == decision
    now = datetime.now(timezone.utc)
    assert not canary_guard.apply_eligibility(stable, canary, 20, canary_guard.Config(), now-timedelta(hours=1), 10, True, now)[0]


def test_full_allocation_has_no_stable_cohort():
    assert canary_guard.decide(canary_guard.Stats(200, 0), canary_guard.Stats(500, 0), 100, canary_guard.Config()) == ('hold', 'no comparable stable cohort')


def test_alias_pair_fails_closed():
    from versioning import AmbiguousVersions
    with pytest.raises(AmbiguousVersions):
        canary_guard.select_stable_and_canary([dict(version=v, status='active') for v in ('v1', 'v01')])


@pytest.mark.parametrize('value', ['2026-12-01T00:00:00', '2099-01-01T00:00:00Z', '2026-01-01T00:00:00+01:00', 'invalid'])
def test_invalid_rollout_timestamp(value):
    import argparse
    with pytest.raises(argparse.ArgumentTypeError):
        canary_guard.rollout_timestamp(value)


@pytest.mark.parametrize('case,expected', [
    ('valid', 1), ('dry', 0), ('missing-start', 0), ('warmup', 0), ('unconfirmed', 0),
    ('missing-metrics', 0), ('stale', 0), ('starved', 0), ('full', 0), ('zero', 0)])
def test_cli_write_gate(monkeypatch, capsys, case, expected):
    import copy
    import json
    import httpx
    from datetime import datetime, timedelta, timezone
    pair = [dict(id='stable', name='model', version='v1', status='active', canary_percent=0),
            dict(id='canary', name='model', version='v2', status='active', canary_percent=20)]
    if case == 'full':
        pair[1]['canary_percent'] = 100
    if case == 'zero':
        pair[1]['canary_percent'] = 0
    calls = []
    class Reply:
        def __init__(self, data): self.data = data
        def raise_for_status(self): pass
        def json(self): return self.data
    class Client:
        reads = 0
        def __init__(self, **kwargs): pass
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def get(self, url):
            self.reads += 1
            data = copy.deepcopy(pair)
            if case == 'stale' and self.reads > 1:
                data[1]['canary_percent'] = 10
            return Reply(data)
        def patch(self, url, **kwargs):
            calls.append((url, kwargs))
            return Reply({})
    def stats(*args):
        if case == 'missing-metrics': raise RuntimeError('private connection details')
        return {'model': (canary_guard.Stats(200, 0), canary_guard.Stats(0 if case == 'starved' else 50, .5))}
    monkeypatch.setattr(httpx, 'Client', Client)
    monkeypatch.setattr(canary_guard, 'query_model_stats', stats)
    monkeypatch.setenv('ADMIN_KEY', 'test-only-never-output')
    args = [] if case == 'dry' else ['--apply']
    if case != 'missing-start':
        start = datetime.now(timezone.utc) - timedelta(minutes=1 if case == 'warmup' else 20)
        args += ['--rollout-started-at', start.isoformat()]
    if case != 'unconfirmed': args += ['--confirm-comparable-window']
    assert canary_guard.main(args) == 0
    output = capsys.readouterr().out
    record = json.loads(output)
    assert len(calls) == expected and record['applied'] == bool(expected)
    assert 'test-only-never-output' not in output and 'private connection' not in output
    if expected:
        assert calls[0][0].endswith('/v1/models/canary')
        assert calls[0][1]['json'] == {'canary_percent': 0}


@pytest.mark.parametrize('failure', [False, True])
def test_metrics_client_always_closed(monkeypatch, failure):
    import sys
    from types import SimpleNamespace
    closed = []
    class Client:
        def query(self, *args, **kwargs):
            if failure: raise RuntimeError('metrics failed')
            return SimpleNamespace(result_rows=[])
        def close(self): closed.append(True)
    monkeypatch.setitem(sys.modules, 'clickhouse_connect', SimpleNamespace(get_client=lambda **kwargs: Client()))
    pairs = [(dict(name='model', version='v1'), dict(name='model', version='v2'))]
    if failure:
        with pytest.raises(RuntimeError): canary_guard.query_model_stats(pairs, 10, 'unused', 8123)
    else:
        assert canary_guard.query_model_stats(pairs, 10, 'unused', 8123) == {'model': (canary_guard.Stats(0, 0), canary_guard.Stats(0, 0))}
    assert closed == [True]
