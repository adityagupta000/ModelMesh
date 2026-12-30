"""Disposable child exits against the owned, isolated Redis fault service."""
import asyncio
import json
import os
import subprocess
import sys
import time
import uuid

import pytest

from queue_store import (admit_job, begin_job, finish_job, schedule_retry, take_due_retry,
                         read_job, retry_key, stream_key, group_name, DEADLINES, PAYLOAD_BYTES, DLQ)
from shared.consumer import Consumer

pytestmark = pytest.mark.asyncio(scope="session")
WORKER = "doc-ocr-worker"
STREAM = stream_key(WORKER)
GROUP = group_name(WORKER)


async def job(redis):
    ident = str(uuid.uuid4())
    entry = await admit_job(redis, ident, "owner", WORKER, "model", "doc-ocr", "v1", "key", b"payload")
    await redis.xgroup_create(STREAM, GROUP, id="0")
    return ident, entry


def child(url, ident, entry, stage, consumer="child"):
    # The exit point lives only in this disposable test child.
    code = """
import asyncio, os, sys
sys.path[:0] = [os.getcwd(), os.path.join(os.getcwd(), 'workers')]
from redis.asyncio import Redis
from queue_store import begin_job, schedule_retry, take_due_retry, finish_job
async def run():
    url, job, entry, stage, consumer = sys.argv[1:]
    redis = Redis.from_url(url, decode_responses=False)
    stream, group, worker = 'inference_jobs:doc-ocr-worker', 'doc-ocr-worker_group', 'doc-ocr-worker'
    if stage == 'read':
        await redis.xreadgroup(group, consumer, {stream: '>'}, count=1)
    elif stage == 'due':
        assert await take_due_retry(redis, job, worker, entry, consumer)
    else:
        if stage == 'rebegin':
            await redis.xautoclaim(stream, group, consumer, 0, start_id='0-0', count=1)
        else:
            await redis.xreadgroup(group, consumer, {stream: '>'}, count=1)
        active = await begin_job(redis, job, worker, entry, consumer, '')
        assert active and active['attempt'] >= 1
        if stage == 'scheduled':
            assert await schedule_retry(redis, job, worker, entry, consumer, active['attempt'])
        if stage == 'terminal':
            won, _ = await finish_job(redis, job, worker, entry, consumer, str(active['attempt']),
                                      error_code='retry_exhausted')
            assert won
    await redis.aclose()
asyncio.run(run())
os._exit(27)
"""
    result = subprocess.run([sys.executable, "-c", code, url, ident, entry, stage, consumer],
                            capture_output=True, text=True, timeout=15)
    assert result.returncode == 27, f"child stage {stage} did not reach its injected exit"


async def snapshot(redis, ident, entry):
    state = await read_job(redis, ident, "owner")
    return {"state": state["status"] if state else None,
            "pending": (await redis.xpending(STREAM, GROUP))["pending"],
            "starts": int(await redis.hget(f"job:{ident}", "starts") or 0),
            "delayed": int(await redis.zscore(retry_key(WORKER), entry) is not None),
            "dlq": await redis.xlen(DLQ),
            "active": await redis.zcard(DEADLINES),
            "bytes": int(await redis.get(PAYLOAD_BYTES) or 0)}


def consumer(metrics=None):
    return Consumer(WORKER, lambda payload: {"text": "recovered"},
                    (lambda *args: metrics.append(args)) if metrics is not None else (lambda *args: None))


async def reclaim(redis, instance, entry):
    await redis.xautoclaim(STREAM, GROUP, instance.CONSUMER, 0, start_id="0-0", count=1)
    values = await redis.xrange(STREAM, min=entry, max=entry, count=1)
    return values[0][1]


async def test_child_exits_after_read_before_begin(fault_redis, queue_fault_target):
    redis, url, _ = queue_fault_target
    ident, entry = await job(fault_redis)
    started = time.perf_counter()
    child(url, ident, entry, "read")
    first = await snapshot(redis, ident, entry)
    assert first == {"state": "queued", "pending": 1, "starts": 0, "delayed": 0,
                     "dlq": 0, "active": 1, "bytes": 7}
    metrics = []
    instance = consumer(metrics)
    fields = await reclaim(redis, instance, entry)
    await instance.process_entry(redis, GROUP, entry, fields)
    final = await snapshot(redis, ident, entry)
    assert final["state"] == "success" and final["starts"] == 1
    assert final["pending"] == final["active"] == final["bytes"] == final["dlq"] == 0
    print("CRASH read", {"initial": first, "final": final, "terminal_metrics": len(metrics), "seconds": round(time.perf_counter()-started, 3)})


async def test_child_exit_after_begin_consumes_attempt_budget(fault_redis, queue_fault_target):
    redis, url, _ = queue_fault_target
    ident, entry = await job(fault_redis)
    started = time.perf_counter()
    child(url, ident, entry, "begin")
    first = await snapshot(redis, ident, entry)
    assert first["starts"] == 1 and first["pending"] == 1
    for number in (2, 3, 4):
        child(url, ident, entry, "rebegin", f"replacement-{number}")
        assert int(await redis.hget(f"job:{ident}", "starts")) == number
    metrics = []
    instance = consumer(metrics)
    fields = await reclaim(redis, instance, entry)
    calls = []
    instance.infer = lambda payload: calls.append(payload)
    await instance.process_entry(redis, GROUP, entry, fields)
    final = await snapshot(redis, ident, entry)
    assert not calls and final["state"] == "failed" and final["starts"] == 4
    assert final["dlq"] == 1 and final["pending"] == final["active"] == final["bytes"] == 0
    assert len(metrics) == 1 and metrics[0][5] == "error"
    print("CRASH begin", {"initial": first, "final": final, "terminal_metrics": len(metrics), "seconds": round(time.perf_counter()-started, 3)})


async def test_child_exit_after_scheduling_preserves_one_due_member(fault_redis, queue_fault_target):
    redis, url, _ = queue_fault_target
    ident, entry = await job(fault_redis)
    started = time.perf_counter()
    child(url, ident, entry, "scheduled")
    first = await snapshot(redis, ident, entry)
    assert first["delayed"] == first["pending"] == first["starts"] == 1
    metrics = []
    instance = consumer(metrics)
    await redis.zadd(retry_key(WORKER), {entry: 1})
    assert await take_due_retry(redis, ident, WORKER, entry, instance.CONSUMER)
    fields = (await redis.xrange(STREAM, min=entry, max=entry))[0][1]
    await instance.process_entry(redis, GROUP, entry, fields)
    final = await snapshot(redis, ident, entry)
    assert final["state"] == "success" and final["starts"] == 2 and final["delayed"] == 0
    assert final["pending"] == final["active"] == final["bytes"] == 0
    print("CRASH scheduled", {"initial": first, "final": final, "terminal_metrics": len(metrics), "seconds": round(time.perf_counter()-started, 3)})


async def test_child_exit_after_due_transfer_is_reclaimable(fault_redis, queue_fault_target):
    redis, url, _ = queue_fault_target
    ident, entry = await job(fault_redis)
    first_consumer = "first"
    await redis.xreadgroup(GROUP, first_consumer, {STREAM: ">"}, count=1)
    active = await begin_job(redis, ident, WORKER, entry, first_consumer, "")
    await schedule_retry(redis, ident, WORKER, entry, first_consumer, active["attempt"])
    await redis.zadd(retry_key(WORKER), {entry: 1})
    started = time.perf_counter()
    child(url, ident, entry, "due")
    first = await snapshot(redis, ident, entry)
    assert first["starts"] == 1 and first["pending"] == 1 and first["delayed"] == 0
    metrics = []
    instance = consumer(metrics)
    fields = await reclaim(redis, instance, entry)
    await instance.process_entry(redis, GROUP, entry, fields)
    final = await snapshot(redis, ident, entry)
    assert final["state"] == "success" and final["starts"] == 2
    assert final["pending"] == final["active"] == final["bytes"] == 0
    print("CRASH due", {"initial": first, "final": final, "terminal_metrics": len(metrics), "seconds": round(time.perf_counter()-started, 3)})


async def test_child_exit_after_terminal_write_does_not_duplicate_effects(fault_redis, queue_fault_target):
    redis, url, _ = queue_fault_target
    ident, entry = await job(fault_redis)
    started = time.perf_counter()
    metrics = []  # Child exits after Redis publication, before best-effort telemetry.
    child(url, ident, entry, "terminal")
    first = await snapshot(redis, ident, entry)
    assert first["state"] == "failed" and first["dlq"] == 1
    assert (await finish_job(redis, ident, WORKER, entry, "child", "1", result={"late": True}))[0] is False
    final = await snapshot(redis, ident, entry)
    assert final == first and final["pending"] == final["active"] == final["bytes"] == 0
    print("CRASH terminal", {"initial": first, "final": final, "terminal_metrics": len(metrics), "seconds": round(time.perf_counter()-started, 3)})


async def test_slow_child_cannot_overwrite_new_owner_result(fault_redis, queue_fault_target):
    redis, url, _ = queue_fault_target
    ident, entry = await job(fault_redis)
    started = time.perf_counter()
    code = """
import asyncio, os, sys
sys.path[:0] = [os.getcwd(), os.path.join(os.getcwd(), 'workers')]
from redis.asyncio import Redis
from queue_store import begin_job, finish_job
async def run():
    url, ident, entry = sys.argv[1:]
    r = Redis.from_url(url, decode_responses=False)
    await r.xreadgroup('doc-ocr-worker_group', 'child', {'inference_jobs:doc-ocr-worker': '>'}, count=1)
    active = await begin_job(r, ident, 'doc-ocr-worker', entry, 'child', '')
    assert active
    print('STARTED', flush=True)
    await asyncio.to_thread(sys.stdin.readline)
    won, _ = await finish_job(r, ident, 'doc-ocr-worker', entry, 'child', str(active['attempt']), result={'late': True})
    assert not won
    await r.aclose()
asyncio.run(run())
"""
    process = subprocess.Popen([sys.executable, "-c", code, url, ident, entry],
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    assert await asyncio.wait_for(asyncio.to_thread(process.stdout.readline), 10) == "STARTED\n"
    first = await snapshot(redis, ident, entry)
    metrics = []
    instance = consumer(metrics)
    fields = await reclaim(redis, instance, entry)
    await instance.process_entry(redis, GROUP, entry, fields)
    output, errors = await asyncio.to_thread(process.communicate, "release\n", timeout=10)
    assert process.returncode == 0, "stale child did not finish safely"
    won, state = await finish_job(redis, ident, WORKER, entry, "child", "1", result={"late": True})
    final = await snapshot(redis, ident, entry)
    assert not won and state is None and final["state"] == "success"
    assert final["starts"] == 2 and final["pending"] == final["active"] == final["bytes"] == final["dlq"] == 0
    print("CRASH stale", {"initial": first, "final": final, "terminal_metrics": len(metrics), "seconds": round(time.perf_counter()-started, 3)})


async def test_two_consumers_cannot_take_same_due_retry(fault_redis):
    ident, entry = await job(fault_redis)
    await fault_redis.xreadgroup(GROUP, "first", {STREAM: ">"}, count=1)
    active = await begin_job(fault_redis, ident, WORKER, entry, "first", "")
    await schedule_retry(fault_redis, ident, WORKER, entry, "first", active["attempt"])
    await fault_redis.zadd(retry_key(WORKER), {entry: 1})
    contenders = await asyncio.gather(*(take_due_retry(fault_redis, ident, WORKER, entry, name)
                                        for name in ("second", "third")))
    assert sorted(contenders) == [False, True]
    assert await fault_redis.zcard(retry_key(WORKER)) == 0
    pending = await fault_redis.xpending_range(STREAM, GROUP, entry, entry, 1)
    assert pending[0]["consumer"] in (b"second", b"third")
    assert int(await fault_redis.hget(f"job:{ident}", "starts")) == 1


async def test_actual_retry_intervals_are_two_four_eight_seconds(fault_redis):
    ident, entry = await job(fault_redis)
    starts = []
    def fail(_):
        starts.append(time.perf_counter())
        raise RuntimeError("injected")
    instance = Consumer(WORKER, fail, lambda *args: None)
    await fault_redis.xreadgroup(GROUP, instance.CONSUMER, {STREAM: ">"}, count=1)
    fields = (await fault_redis.xrange(STREAM, min=entry, max=entry))[0][1]
    await instance.process_entry(fault_redis, GROUP, entry, fields)
    for _ in range(3):
        while not await instance._due_once(fault_redis, GROUP):
            await asyncio.sleep(0.03)
    intervals = [round(starts[i + 1] - starts[i], 3) for i in range(3)]
    assert len(starts) == 4
    assert all(delay <= observed <= delay + 0.5 for delay, observed in zip((2, 4, 8), intervals))
    state = await read_job(fault_redis, ident, "owner")
    assert state["status"] == "failed"
    assert int(await fault_redis.hget(f"job:{ident}", "starts")) == 4
    print("ACTUAL RETRY INTERVALS", intervals)


async def test_expired_job_cannot_execute_scheduled_retry(fault_redis):
    ident, entry = await job(fault_redis)
    calls = []
    def fail(payload):
        calls.append(payload)
        raise RuntimeError("injected")
    instance = Consumer(WORKER, fail, lambda *args: None)
    await fault_redis.xreadgroup(GROUP, instance.CONSUMER, {STREAM: ">"}, count=1)
    fields = (await fault_redis.xrange(STREAM, min=entry, max=entry))[0][1]
    await instance.process_entry(fault_redis, GROUP, entry, fields)
    assert await fault_redis.zcard(retry_key(WORKER)) == 1
    await fault_redis.hset(f"job:{ident}", "deadline", 1)
    await fault_redis.zadd(DEADLINES, {ident: 1})
    await fault_redis.zadd(retry_key(WORKER), {entry: 1})
    assert not await instance._due_once(fault_redis, GROUP)
    assert len(calls) == 1
    assert (await read_job(fault_redis, ident, "owner"))["error"] == "Job deadline exceeded"
    assert await fault_redis.zcard(retry_key(WORKER)) == await fault_redis.zcard(DEADLINES) == 0


async def test_heartbeat_keeps_slow_job_from_second_consumer(fault_redis):
    ident, entry = await job(fault_redis)
    calls = []
    def slow(payload):
        calls.append(payload)
        time.sleep(0.35)
        return {"ok": True}
    first = Consumer(WORKER, slow, lambda *args: None)
    first.RECLAIM_IDLE_MS = 100
    await fault_redis.xreadgroup(GROUP, first.CONSUMER, {STREAM: ">"}, count=1)
    fields = (await fault_redis.xrange(STREAM, min=entry, max=entry))[0][1]
    running = asyncio.create_task(first.process_entry(fault_redis, GROUP, entry, fields))
    await asyncio.sleep(0.18)
    second = Consumer(WORKER, slow, lambda *args: None)
    second.RECLAIM_IDLE_MS = 100
    claimed = await fault_redis.xautoclaim(STREAM, GROUP, second.CONSUMER, 100,
                                            start_id="0-0", count=1)
    assert claimed[1] == []
    await running
    assert len(calls) == 1
    assert (await read_job(fault_redis, ident, "owner"))["result"] == {"ok": True}
    assert await fault_redis.zcard(DEADLINES) == 0


async def test_lost_ownership_waits_for_native_execution_before_returning(fault_redis):
    import threading
    ident, entry = await job(fault_redis)
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    def slow(payload):
        entered.set()
        assert release.wait(3)
        finished.set()
        return {"stale": True}
    first = Consumer(WORKER, slow, lambda *args: None)
    first.RECLAIM_IDLE_MS = 100
    await fault_redis.xreadgroup(GROUP, first.CONSUMER, {STREAM: ">"}, count=1)
    fields = (await fault_redis.xrange(STREAM, min=entry, max=entry))[0][1]
    running = asyncio.create_task(first.process_entry(fault_redis, GROUP, entry, fields))
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        await fault_redis.xclaim(STREAM, GROUP, "replacement", 0, [entry], justid=True)
        await asyncio.sleep(0.12)
        assert not running.done() and not finished.is_set()
    finally:
        release.set()
        await running
    assert finished.is_set()
    assert (await read_job(fault_redis, ident, "owner"))["status"] == "processing"


async def test_recreated_group_reads_unresolved_live_entry(fault_redis, queue_fault_target):
    ident, entry = await job(fault_redis)
    await fault_redis.xreadgroup(GROUP, "lost-group-owner", {STREAM: ">"}, count=1)
    await fault_redis.xgroup_destroy(STREAM, GROUP)
    metrics = []
    instance = consumer(metrics)
    instance.REDIS_URL = queue_fault_target[1]
    task = asyncio.create_task(instance.consume_loop())
    try:
        async with asyncio.timeout(4):
            while (await read_job(fault_redis, ident, "owner"))["status"] != "success":
                await asyncio.sleep(0.05)
    finally:
        task.cancel()
        await task
    assert int(await fault_redis.hget(f"job:{ident}", "starts")) == 1
    assert (await fault_redis.xpending(STREAM, GROUP))["pending"] == 0
    assert await fault_redis.zcard(DEADLINES) == 0


async def test_both_worker_streams_drain_without_cross_claims(fault_redis, queue_fault_target):
    workers = ("doc-ocr-worker", "asr-worker")
    ids = {}
    for worker in workers:
        ident = str(uuid.uuid4())
        ids[worker] = ident
        await admit_job(fault_redis, ident, "owner", worker, "model", worker, "v1", "key", b"binary\xff")
    consumers = []
    tasks = []
    for worker in workers:
        instance = Consumer(worker, lambda payload: {"size": len(payload)}, lambda *args: None)
        instance.REDIS_URL = queue_fault_target[1]
        consumers.append(instance)
        tasks.append(asyncio.create_task(instance.consume_loop()))
    try:
        async with asyncio.timeout(4):
            while await fault_redis.zcard(DEADLINES):
                await asyncio.sleep(0.05)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks)
    for worker, ident in ids.items():
        assert (await read_job(fault_redis, ident, "owner"))["result"] == {"size": 7}
        assert await fault_redis.xlen(stream_key(worker)) == 0
        assert (await fault_redis.xpending(stream_key(worker), group_name(worker)))["pending"] == 0
    assert int(await fault_redis.get(PAYLOAD_BYTES)) == 0
