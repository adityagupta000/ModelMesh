import asyncio
import json
import os
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
import pytest
import redis as sync_redis
from helpers import load_module_from_path
from queue_store import admit_job, read_job, stream_key, group_name, retry_key, DEADLINES, PAYLOAD_BYTES, DLQ

@pytest.fixture(params=["doc", "asr"])
def consumer_module(request, monkeypatch):
    if request.param == "doc":
        inference = SimpleNamespace(extract_text=MagicMock())
        stubs = {
            "inference": inference,
            "shared.metrics": SimpleNamespace(log_metric=MagicMock()),
        }
        rel_path = "workers/doc_ocr/consumer.py"
        unique_name = "doc_consumer"
    else:
        inference = SimpleNamespace(
            transcribe=MagicMock(),
            _load_model=MagicMock(),
        )
        stubs = {
            "inference": inference,
            "shared.metrics": SimpleNamespace(log_metric=MagicMock()),
        }
        rel_path = "workers/asr/consumer.py"
        unique_name = "asr_consumer"

    module = load_module_from_path(
        unique_name,
        rel_path,
        stubs=stubs,
        monkeypatch=monkeypatch,
    )
    # Patch only this consumer's dependencies: a gateway lifespan may already
    # be running on the same event loop during the complete suite.
    monkeypatch.setattr(module.consumer, "asyncio", SimpleNamespace(
        sleep=asyncio.sleep, to_thread=asyncio.to_thread, create_task=asyncio.create_task,
        wait=asyncio.wait, shield=asyncio.shield, CancelledError=asyncio.CancelledError))
    return module.consumer, inference

def _model_name(module):
    return "doc-ocr" if module.WORKER_NAME == "doc-ocr-worker" else "asr"

def _inference_function(inference):
    if hasattr(inference, "extract_text"):
        return inference.extract_text
    return inference.transcribe

def test_consumer_implementation_is_shared(consumer_module):
    consumer, _ = consumer_module
    assert type(consumer).__module__ == "shared.consumer"

@pytest.mark.parametrize("worker,default,inference_name", [
    ("doc_ocr", "doc-ocr-worker", "extract_text"),
    ("asr", "asr-worker", "transcribe"),
])
@pytest.mark.parametrize("override", [None, "custom-worker"])
def test_runnable_adapter_wiring(worker, default, inference_name, override, monkeypatch):
    if override is None:
        monkeypatch.delenv("WORKER_NAME", raising=False)
    else:
        monkeypatch.setenv("WORKER_NAME", override)
    inference = SimpleNamespace(**{inference_name: MagicMock()})
    if worker == "asr":
        inference._load_model = MagicMock()
    metric = MagicMock()
    ran = []

    def run(coroutine):
        ran.append(coroutine.cr_code.co_name)
        coroutine.close()

    monkeypatch.setattr(asyncio, "run", run)
    adapter = load_module_from_path(
        "__main__", f"workers/{worker}/consumer.py",
        stubs={"inference": inference, "shared.metrics": SimpleNamespace(log_metric=metric)},
        monkeypatch=monkeypatch,
    )
    assert ran == ["consume_loop"]
    assert adapter.consumer.WORKER_NAME == (override or default)
    assert adapter.consumer.infer is getattr(inference, inference_name)
    assert adapter.consumer.log_metric is metric
    assert adapter.consumer.preload is (inference._load_model if worker == "asr" else None)

@pytest.mark.asyncio(scope="session")
async def test_preload_precedes_redis_creation(consumer_module, monkeypatch):
    consumer, _ = consumer_module
    events = []
    if consumer.preload is not None:
        monkeypatch.setattr(consumer, "preload", lambda: events.append("preload"))

    def stop(*args, **kwargs):
        events.append("redis")
        raise RuntimeError("stop before connection")

    monkeypatch.setattr(consumer.Redis, "from_url", stop)
    with pytest.raises(RuntimeError, match="stop before connection"):
        await consumer.consume_loop()
    assert events == (["preload", "redis"] if consumer.preload is not None else ["redis"])


async def accepted(redis, consumer, payload=b"payload", pending_consumer=None):
    job = str(uuid.uuid4())
    entry = await admit_job(redis, job, "owner", consumer.WORKER_NAME, "model-1", _model_name(consumer), "v1", "key", payload)
    group = group_name(consumer.WORKER_NAME)
    await redis.xgroup_create(consumer.STREAM, group, id="0")
    records = await redis.xreadgroup(group, pending_consumer or consumer.CONSUMER, {consumer.STREAM: ">"}, count=1)
    entry_id, fields = records[0][1][0]
    assert entry_id.decode() == entry
    return job, group, entry_id, fields


async def resolved(redis, consumer, job, group):
    assert await redis.zcard(DEADLINES) == 0
    assert int(await redis.get(PAYLOAD_BYTES) or 0) == 0
    assert await redis.get(f"payload:{job}") is None
    assert await redis.xlen(consumer.STREAM) == 0
    assert (await redis.xpending(consumer.STREAM, group))["pending"] == 0
    return await read_job(redis, job, "owner")


async def advance_retry(redis, consumer, entry, expected_delay):
    due = await redis.zscore(retry_key(consumer.WORKER_NAME), entry)
    seconds, micros = await redis.time()
    remaining = due - (seconds * 1000 + micros // 1000)
    assert expected_delay * 1000 - 1000 <= remaining <= expected_delay * 1000
    await redis.zadd(retry_key(consumer.WORKER_NAME), {entry: 1})
    assert await consumer._due_once(redis, group_name(consumer.WORKER_NAME))


@pytest.mark.asyncio(scope="session")
async def test_permanent_value_error_is_failed_without_sleep(consumer_module, redis_client, monkeypatch):
    consumer, inference = consumer_module
    _inference_function(inference).side_effect = ValueError("Invalid image data")
    metric, sleep = MagicMock(), AsyncMock(side_effect=AssertionError("invalid input must not retry"))
    monkeypatch.setattr(consumer, "log_metric", metric)
    monkeypatch.setattr(consumer.asyncio, "sleep", sleep)
    job, group, entry, fields = await accepted(redis_client, consumer)
    await consumer.process_entry(redis_client, group, entry, fields)
    state = await resolved(redis_client, consumer, job, group)
    assert state == {"job_id": job, "status": "failed", "error": "Invalid image data"}
    sleep.assert_not_awaited()
    metric.assert_called_once()
    assert metric.call_args.args[5] == "error" and metric.call_args.args[6] >= 0
    assert await redis_client.xlen(DLQ) == 1
    assert (await redis_client.xrange(DLQ))[0][1][b"reason"] == b"invalid_input"


@pytest.mark.asyncio(scope="session")
async def test_transient_runtime_error_reaches_real_failed_status(consumer_module, redis_client, monkeypatch):
    consumer, inference = consumer_module
    _inference_function(inference).side_effect = RuntimeError("boom password=private")
    metric = MagicMock()
    monkeypatch.setattr(consumer, "log_metric", metric)
    job, group, entry, fields = await accepted(redis_client, consumer)

    await consumer.process_entry(redis_client, group, entry, fields)
    for delay in (2, 4, 8):
        assert await redis_client.xlen(consumer.STREAM) == 1
        assert (await redis_client.xpending(consumer.STREAM, group))["pending"] == 1
        assert await redis_client.zcard(DEADLINES) == 1
        await advance_retry(redis_client, consumer, entry, delay)
    state = await resolved(redis_client, consumer, job, group)
    assert state == {"job_id": job, "status": "failed", "error": "Inference failed"}
    assert _inference_function(inference).call_count == 4
    diagnostic = (await redis_client.xrange(DLQ))[0][1]
    assert diagnostic[b"reason"] == b"retry_exhausted"
    assert b"private" not in repr(diagnostic).encode()
    metric.assert_called_once_with(job, "model-1", _model_name(consumer), "v1", consumer.WORKER_NAME, "error", metric.call_args.args[6])


@pytest.mark.asyncio(scope="session")
async def test_expired_payload_is_permanent(consumer_module, redis_client):
    consumer, inference = consumer_module
    job, group, entry, fields = await accepted(redis_client, consumer)
    await redis_client.pexpireat(f"payload:{job}", 1)
    await consumer.process_entry(redis_client, group, entry, fields)
    assert (await resolved(redis_client, consumer, job, group))["error"] == "payload expired"
    _inference_function(inference).assert_not_called()
    assert (await redis_client.xrange(DLQ))[0][1][b"reason"] == b"payload_expired"


@pytest.mark.asyncio(scope="session")
async def test_reclaim_stale_returns_to_zero(consumer_module):
    consumer, _ = consumer_module
    redis = AsyncMock()
    redis.xautoclaim.return_value = ("0-0", [], [])
    await consumer.reclaim_stale(redis, "group")
    redis.xautoclaim.assert_awaited_once()
    assert redis.xautoclaim.await_args.args[0] == consumer.STREAM


@pytest.mark.asyncio(scope="session")
async def test_success_logs_one_metric_after_job_succeeds(consumer_module, redis_client, monkeypatch):
    consumer, inference = consumer_module
    _inference_function(inference).return_value = {"text": "ok"}
    job, group, entry, fields = await accepted(redis_client, consumer)

    observed = []

    def verify_committed(*args):
        with sync_redis.Redis.from_url(os.environ["TEST_REDIS_URL"]) as client:
            observed.append((json.loads(client.hget(f"job:{job}", "state"))["status"], client.zcard(DEADLINES), client.get(f"payload:{job}")))

    metric = MagicMock(side_effect=verify_committed)
    monkeypatch.setattr(consumer, "log_metric", metric)
    await consumer.process_entry(redis_client, group, entry, fields)
    state = await resolved(redis_client, consumer, job, group)
    assert state["result"] == {"text": "ok"}
    assert observed == [("success", 0, None)]
    metric.assert_called_once()
    assert metric.call_args.args[:6] == (job, "model-1", _model_name(consumer), "v1", consumer.WORKER_NAME, "success")
    assert metric.call_args.args[6] >= 0


@pytest.mark.asyncio(scope="session")
async def test_transient_failures_log_only_one_terminal_error(consumer_module, redis_client, monkeypatch):
    consumer, inference = consumer_module
    _inference_function(inference).side_effect = RuntimeError("temporary")
    metric = MagicMock()
    monkeypatch.setattr(consumer, "log_metric", metric)
    monkeypatch.setattr(consumer.asyncio, "sleep", AsyncMock())
    job, group, entry, fields = await accepted(redis_client, consumer)
    await consumer.process_entry(redis_client, group, entry, fields)
    for delay in (2, 4, 8):
        await advance_retry(redis_client, consumer, entry, delay)
    await consumer.process_entry(redis_client, group, entry, fields)
    metric.assert_called_once()
    assert metric.call_args.args[:6] == (job, "model-1", _model_name(consumer), "v1", consumer.WORKER_NAME, "error")
    assert metric.call_args.args[6] >= 0
    assert (await resolved(redis_client, consumer, job, group))["status"] == "failed"
    assert await redis_client.xlen(DLQ) == 1


@pytest.mark.asyncio(scope="session")
async def test_transient_retry_then_success_logs_only_success(consumer_module, redis_client, monkeypatch):
    consumer, inference = consumer_module
    _inference_function(inference).side_effect = [RuntimeError("temporary"), {"text": "ok"}]
    metric = MagicMock()
    monkeypatch.setattr(consumer, "log_metric", metric)
    job, group, entry, fields = await accepted(redis_client, consumer)
    await consumer.process_entry(redis_client, group, entry, fields)
    await advance_retry(redis_client, consumer, entry, 2)
    await consumer.process_entry(redis_client, group, entry, fields)
    metric.assert_called_once()
    assert metric.call_args.args[:6] == (job, "model-1", _model_name(consumer), "v1", consumer.WORKER_NAME, "success")
    assert metric.call_args.args[6] >= 0
    assert (await resolved(redis_client, consumer, job, group))["result"] == {"text": "ok"}
    assert await redis_client.xlen(DLQ) == 0


@pytest.mark.asyncio(scope="session")
async def test_invalid_whisper_audio_fails_without_retry(monkeypatch, redis_client):
    mock_model = MagicMock()
    mock_model.transcribe.side_effect = RuntimeError("Failed to load audio: invalid input")
    inference = load_module_from_path("asr_inference_for_consumer", "workers/asr/inference.py",
        stubs={"whisper": SimpleNamespace(load_model=MagicMock(return_value=mock_model))}, monkeypatch=monkeypatch)
    metric = MagicMock()
    consumer = load_module_from_path("asr_consumer_invalid_audio", "workers/asr/consumer.py",
        stubs={"inference": inference, "shared.metrics": SimpleNamespace(log_metric=metric)}, monkeypatch=monkeypatch).consumer
    monkeypatch.setattr(consumer, "asyncio", SimpleNamespace(
        sleep=asyncio.sleep, to_thread=asyncio.to_thread, create_task=asyncio.create_task,
        wait=asyncio.wait, shield=asyncio.shield, CancelledError=asyncio.CancelledError))
    sleep = AsyncMock(side_effect=AssertionError("permanent input must not retry"))
    monkeypatch.setattr(consumer.asyncio, "sleep", sleep)
    job, group, entry, fields = await accepted(redis_client, consumer, b"not a wav file")
    await consumer.process_entry(redis_client, group, entry, fields)
    sleep.assert_not_awaited()
    assert await redis_client.xlen(DLQ) == 1
    assert (await redis_client.xrange(DLQ))[0][1][b"reason"] == b"invalid_input"
    assert (await resolved(redis_client, consumer, job, group))["error"] == "Invalid audio data"
    metric.assert_called_once()


@pytest.mark.asyncio(scope="session")
async def test_consumer_maintenance_runs_by_elapsed_time(consumer_module, monkeypatch):
    consumer, _ = consumer_module
    redis = AsyncMock()
    redis.xreadgroup.side_effect = [[], [], asyncio.CancelledError()]
    monkeypatch.setattr(consumer.Redis, "from_url", MagicMock(return_value=redis))
    reclaim, lag = AsyncMock(), AsyncMock()
    monkeypatch.setattr(consumer, "reclaim_stale", reclaim)
    monkeypatch.setattr(consumer, "log_consumer_lag", lag)
    monkeypatch.setattr(consumer, "_due_once", AsyncMock(return_value=False))
    if consumer.preload is not None:
        monkeypatch.setattr(consumer, "preload", MagicMock())
    ticks = iter([100.0, 110.0, 130.0, 130.0])
    monkeypatch.setattr(consumer, "time", SimpleNamespace(monotonic=lambda: next(ticks, 130.0)))
    await asyncio.wait_for(consumer.consume_loop(), 0.5)
    assert all(0 < call.kwargs["block"] <= 500 for call in redis.xreadgroup.await_args_list)
    assert all(call.args[2] == {consumer.STREAM: ">"} for call in redis.xreadgroup.await_args_list)
    assert lag.await_count == 1 and reclaim.await_count >= 1
    redis.aclose.assert_awaited_once()


@pytest.mark.asyncio(scope="session")
async def test_reclaim_stale_processes_claimed_entries_and_acks_deleted_ids(consumer_module, monkeypatch):
    consumer, _ = consumer_module
    redis = AsyncMock()
    redis.zscore.return_value = None
    fields = {b"job_id": b"claimed-job", b"worker_name": consumer.WORKER_NAME.encode()}
    redis.xautoclaim.side_effect = [(b"2-0", [(b"1-0", fields)], [b"deleted-0"]), (b"0-0", [], [])]
    process = AsyncMock()
    monkeypatch.setattr(consumer, "process_entry", process)
    await consumer.reclaim_stale(redis, "group")
    assert redis.xautoclaim.await_count == 1
    process.assert_awaited_once_with(redis, "group", b"1-0", fields)
    redis.xack.assert_not_awaited()  # Redis 7 deleted-ID reports are not successes


@pytest.mark.asyncio(scope="session")
async def test_pending_job_from_ghost_consumer_is_reclaimed(consumer_module, redis_client, monkeypatch):
    consumer, inference = consumer_module
    _inference_function(inference).return_value = {"text": "recovered"}
    job, group, entry, fields = await accepted(redis_client, consumer, pending_consumer="ghost-consumer")
    monkeypatch.setattr(consumer, "RECLAIM_IDLE_MS", 0)
    await consumer.reclaim_stale(redis_client, group)
    state = await resolved(redis_client, consumer, job, group)
    assert state["status"] == "success" and state["result"] == {"text": "recovered"}
    _inference_function(inference).assert_called_once_with(b"payload")


@pytest.mark.asyncio(scope="session")
async def test_metric_exception_cannot_hold_capacity_or_change_result(consumer_module, redis_client, monkeypatch):
    consumer, inference = consumer_module
    _inference_function(inference).return_value = {"text": "ok"}
    metric = MagicMock(side_effect=RuntimeError("telemetry unavailable"))
    monkeypatch.setattr(consumer, "log_metric", metric)
    job, group, entry, fields = await accepted(redis_client, consumer)
    await consumer.process_entry(redis_client, group, entry, fields)
    assert (await resolved(redis_client, consumer, job, group))["result"] == {"text": "ok"}
    metric.assert_called_once()


@pytest.mark.asyncio(scope="session")
async def test_overdue_entry_does_not_run_model_or_emit_worker_metric(consumer_module, redis_client, monkeypatch):
    consumer, inference = consumer_module
    metric = MagicMock()
    monkeypatch.setattr(consumer, "log_metric", metric)
    job, group, entry, fields = await accepted(redis_client, consumer)
    await redis_client.hset(f"job:{job}", "deadline", 1)
    await redis_client.zadd(DEADLINES, {job: 1})
    await consumer.process_entry(redis_client, group, entry, fields)
    assert (await resolved(redis_client, consumer, job, group))["error"] == "Job deadline exceeded"
    _inference_function(inference).assert_not_called()
    metric.assert_not_called()


@pytest.mark.asyncio(scope="session")
async def test_binary_payload_reaches_each_worker_inference_unchanged(consumer_module, redis_client):
    consumer, inference = consumer_module
    payload = b"\xff\x00\x80\xfe"
    _inference_function(inference).return_value = {"text": "binary preserved"}
    job, group, entry, fields = await accepted(redis_client, consumer, payload)
    await consumer.process_entry(redis_client, group, entry, fields)
    _inference_function(inference).assert_called_once_with(payload)
    assert (await resolved(redis_client, consumer, job, group))["result"] == {"text": "binary preserved"}


@pytest.mark.asyncio(scope="session")
async def test_healthy_job_runs_before_failed_jobs_first_retry(consumer_module, redis_client):
    consumer, inference = consumer_module
    calls = []
    def run(payload):
        calls.append(payload)
        if payload == b"fail":
            raise RuntimeError("injected")
        return {"text": "healthy"}
    consumer.infer = run
    first, group, first_entry, first_fields = await accepted(redis_client, consumer, b"fail")
    second = str(uuid.uuid4())
    await admit_job(redis_client, second, "owner", consumer.WORKER_NAME, "model-1",
                    _model_name(consumer), "v1", "key", b"healthy")
    second_entry, second_fields = (await redis_client.xreadgroup(
        group, consumer.CONSUMER, {consumer.STREAM: ">"}, count=1))[0][1][0]
    await consumer.process_entry(redis_client, group, first_entry, first_fields)
    due = await redis_client.zscore(retry_key(consumer.WORKER_NAME), first_entry)
    assert due is not None
    await consumer.process_entry(redis_client, group, second_entry, second_fields)
    seconds, micros = await redis_client.time()
    assert seconds * 1000 + micros // 1000 < due
    assert calls == [b"fail", b"healthy"]
    assert (await read_job(redis_client, second, "owner"))["status"] == "success"
    assert (await read_job(redis_client, first, "owner"))["status"] == "processing"
    assert await redis_client.zcard(DEADLINES) == 1
    assert (await redis_client.xpending(consumer.STREAM, group))["pending"] == 1
