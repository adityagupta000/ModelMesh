"""Redis-backed queue lifecycle invariants; no model inference."""
import asyncio
import json
import uuid
import pytest

from job_queue import enqueue_job
from registry import ModelRecord
from queue_store import (admit_job, begin_job, finish_job, read_job, expire_job,
                         QueueConfig, QueueFull, CapacityRisk, DEADLINES,
                         PAYLOAD_BYTES, stream_key, group_name, DLQ)
import queue_store
from queue_store import ServiceUnavailable, UnknownOutcome, sweep_expired, memory_headroom
from queue_store import schedule_retry, retry_key
from redis.asyncio import Redis
from redis.exceptions import OutOfMemoryError, ConnectionError


pytestmark = pytest.mark.asyncio(scope="session")


@pytest.fixture
def redis_client(fault_redis):
    # Lifecycle tests deliberately force deadlines and count individual sweeps.
    # Keep them separate from the real gateway lifespan running in the suite.
    return fault_redis


def model(worker="doc-ocr-worker"):
    return ModelRecord("model-id", "doc-ocr", "v1", worker, "http", "http://unused", "active")


async def test_admission_reserves_one_active_membership(redis_client):
    job_id = await enqueue_job(redis_client, model(), b"payload", "key-id", "owner-id")
    assert await redis_client.zcard("inference:deadlines") == 1
    assert await redis_client.zscore("inference:deadlines", job_id) is not None


async def admit(redis, job_id=None, worker="doc-ocr-worker", payload=b"payload", config=None):
    job_id = job_id or str(uuid.uuid4())
    entry = await admit_job(redis, job_id, "owner", worker, "model-id", "doc-ocr", "v1", "key", payload, config)
    return job_id, entry


async def claim(redis, job_id, entry, worker="doc-ocr-worker", consumer="test-consumer", create=True):
    stream, group = stream_key(worker), group_name(worker)
    if create:
        await redis.xgroup_create(stream, group, id="0")
    messages = await redis.xreadgroup(group, consumer, {stream: ">"}, count=1)
    assert messages[0][1][0][0].decode() == entry
    active = await begin_job(redis, job_id, worker, entry, consumer, "")
    assert active is not None
    return consumer, str(active["attempt"]), active


async def overdue(redis, job_id):
    seconds, micros = await redis.time()
    deadline = seconds * 1000 + micros // 1000 - 1
    await redis.hset(f"job:{job_id}", "deadline", deadline)
    await redis.zadd(DEADLINES, {job_id: deadline})


async def assert_capacity(redis, count, payload_bytes):
    assert await redis.zcard(DEADLINES) == count
    assert int(await redis.get(PAYLOAD_BYTES) or 0) == payload_bytes


async def test_concurrent_admission_count_and_binary_boundary(redis_client):
    config = QueueConfig(max_active_jobs=2)
    payloads = [bytes([255, 0, i, 128]) for i in range(12)]

    async def submit(i):
        try:
            return await admit(redis_client, worker=("doc-ocr-worker" if i % 2 else "asr-worker"), payload=payloads[i], config=config)
        except QueueFull as exc:
            assert exc.cause == "active_count"
            return None

    results = await asyncio.gather(*(submit(i) for i in range(12)))
    accepted = [r for r in results if r is not None]
    assert len(accepted) == 2
    await assert_capacity(redis_client, 2, 8)
    assert len([k async for k in redis_client.scan_iter("job:*")]) == 2
    assert len([k async for k in redis_client.scan_iter("payload:*")]) == 2
    for i, item in enumerate(results):
        if item is not None:
            assert await redis_client.get(f"payload:{item[0]}") == payloads[i]


async def test_terminal_release_first_writer_and_retention(redis_client):
    job, entry = await admit(redis_client)
    consumer, token, _ = await claim(redis_client, job, entry)
    calls = await asyncio.gather(*(finish_job(redis_client, job, "doc-ocr-worker", entry, consumer, token,
                                             result={"text": "first"}) for _ in range(8)))
    assert sum(won for won, state in calls) == 1
    assert all(state["result"] == {"text": "first"} for won, state in calls)
    await assert_capacity(redis_client, 0, 0)
    assert await redis_client.get(f"payload:{job}") is None
    assert await redis_client.xlen(stream_key("doc-ocr-worker")) == 0
    assert (await redis_client.xpending(stream_key("doc-ocr-worker"), group_name("doc-ocr-worker")))["pending"] == 0
    completed = int(await redis_client.hget(f"job:{job}", "completed"))
    assert await redis_client.pexpiretime(f"job:{job}") == completed + 7200000
    won, state = await finish_job(redis_client, job, "doc-ocr-worker", entry, consumer, token,
                                  error_code="retry_exhausted")
    assert not won and state["status"] == "success"
    assert await redis_client.pexpiretime(f"job:{job}") == completed + 7200000
    await admit(redis_client, config=QueueConfig(max_active_jobs=1))
    await assert_capacity(redis_client, 1, 7)


@pytest.mark.parametrize("claimed", [False, True])
async def test_deadline_expiry_with_missing_worker_or_late_completion(redis_client, claimed):
    job, entry = await admit(redis_client)
    consumer, token = "", ""
    if claimed:
        consumer, token, _ = await claim(redis_client, job, entry)
    await overdue(redis_client, job)
    await redis_client.pexpireat(f"payload:{job}", 1)
    assert await redis_client.get(f"payload:{job}") is None
    assert await expire_job(redis_client, job)
    state = await read_job(redis_client, job, "owner")
    assert state == {"job_id": job, "status": "failed", "error": "Job deadline exceeded"}
    await finish_job(redis_client, job, "doc-ocr-worker", entry, consumer, token, result={"text": "too late"})
    assert await read_job(redis_client, job, "owner") == state
    assert await redis_client.xlen(DLQ) == 1
    await assert_capacity(redis_client, 0, 0)


async def test_late_success_itself_enforces_deadline(redis_client):
    job, entry = await admit(redis_client)
    consumer, token, _ = await claim(redis_client, job, entry)
    await overdue(redis_client, job)
    won, state = await finish_job(redis_client, job, "doc-ocr-worker", entry, consumer, token, result={"text": "late"})
    assert won and state["status"] == "failed" and state["error"] == "Job deadline exceeded"
    await assert_capacity(redis_client, 0, 0)


async def test_stale_attempt_worker_entry_and_consumer_cannot_publish(redis_client):
    job, entry = await admit(redis_client)
    consumer, token, _ = await claim(redis_client, job, entry)
    for worker, candidate_entry, candidate_consumer, candidate_token in [
        ("asr-worker", entry, consumer, token), ("doc-ocr-worker", "0-1", consumer, token),
        ("doc-ocr-worker", entry, "foreign", token), ("doc-ocr-worker", entry, consumer, "foreign")]:
        won, state = await finish_job(redis_client, job, worker, candidate_entry, candidate_consumer, candidate_token, result={})
        assert not won and state is None
        await assert_capacity(redis_client, 1, 7)
        assert (await read_job(redis_client, job, "owner"))["status"] == "processing"
        assert await redis_client.get(f"payload:{job}") == b"payload"


async def test_owner_read_racing_finish_never_has_a_gap(redis_client):
    job, entry = await admit(redis_client)
    consumer, token, _ = await claim(redis_client, job, entry)
    async def finish():
        return await finish_job(redis_client, job, "doc-ocr-worker", entry, consumer, token, result={"ok": True})
    replies = await asyncio.gather(*(read_job(redis_client, job, "owner") for _ in range(40)), finish())
    assert all(r and r["status"] in {"processing", "success"} for r in replies[:-1])
    assert await read_job(redis_client, job, "foreign") is None
    assert await read_job(redis_client, "unknown", "owner") is None
    # Legacy keys must not grant a different owner access to a new record.
    await redis_client.set(f"job:{job}:owner", "foreign")
    await redis_client.set(f"result:{job}", json.dumps({"status": "success", "secret": "legacy"}))
    assert await read_job(redis_client, job, "foreign") is None


async def test_collision_preserves_existing_job(redis_client):
    job, entry = await admit(redis_client)
    before = await redis_client.hgetall(f"job:{job}")
    with pytest.raises(CapacityRisk, match="job_id_collision"):
        await admit(redis_client, job, payload=b"replacement")
    assert await redis_client.hgetall(f"job:{job}") == before
    assert await redis_client.get(f"payload:{job}") == b"payload"
    await assert_capacity(redis_client, 1, 7)


async def test_legacy_result_and_status_compatibility(redis_client):
    await redis_client.mset({"job:old:owner": "owner", "result:old": json.dumps({"job_id": "old", "status": "success", "result": {}}),
                             "job:queued:owner": "owner", "job:queued:status": json.dumps({"job_id": "queued", "status": "queued"})})
    assert (await read_job(redis_client, "old", "owner"))["status"] == "success"
    assert (await read_job(redis_client, "queued", "owner"))["status"] == "queued"
    assert await read_job(redis_client, "old", "foreign") is None


async def test_payload_byte_boundary_with_spare_job_count(fault_redis):
    # Dedicated target isolates this boundary from the main suite's accumulated
    # client buffers. Its separate memory-pressure tests cover the INFO limit.
    redis_client = fault_redis
    budget = 6 * 1024 * 1024
    config = QueueConfig(max_active_jobs=10000, memory_budget_bytes=budget)
    expected = budget // (queue_store.METADATA_ALLOWANCE + 1)
    for _ in range(expected):
        await admit(redis_client, payload=b"x", config=config)
    with pytest.raises(QueueFull, match="active_bytes"):
        await admit(redis_client, payload=b"x", config=config)
    await assert_capacity(redis_client, expected, expected)
    assert expected < config.max_active_jobs
    assert len([key async for key in redis_client.scan_iter("payload:*")]) == expected
    job = (await redis_client.zrange(DEADLINES, 0, 0))[0].decode()
    await overdue(redis_client, job)
    await expire_job(redis_client, job)
    await assert_capacity(redis_client, expected - 1, expected - 1)
    await admit(redis_client, payload=b"x", config=config)
    await assert_capacity(redis_client, expected, expected)


async def test_wrong_type_after_preflight_leaves_no_new_job_state(redis_client, monkeypatch):
    original = queue_store.memory_headroom
    async def changed(client, *args):
        budget = await original(client, *args)
        await client.set(stream_key("doc-ocr-worker"), b"existing-wrong-type")
        return budget
    monkeypatch.setattr(queue_store, "memory_headroom", changed)
    with pytest.raises(CapacityRisk, match="invalid_queue_type"):
        await admit(redis_client, "refused-job")
    assert await redis_client.get(stream_key("doc-ocr-worker")) == b"existing-wrong-type"
    assert await redis_client.exists("job:refused-job", "payload:refused-job", DEADLINES, PAYLOAD_BYTES) == 0


async def test_lost_admission_reply_is_unknown_and_never_compensated(redis_client, monkeypatch):
    original = redis_client.eval
    async def lost(*args, **kwargs):
        await original(*args, **kwargs)
        raise ConnectionError("simulated lost reply")
    monkeypatch.setattr(redis_client, "eval", lost)
    with pytest.raises(UnknownOutcome):
        await admit(redis_client, "unknown-reply")
    await assert_capacity(redis_client, 1, 7)
    assert (await read_job(redis_client, "unknown-reply", "owner"))["status"] == "queued"
    assert await redis_client.get("payload:unknown-reply") == b"payload"
    assert await redis_client.xlen(stream_key("doc-ocr-worker")) == 1


async def test_publication_failure_does_not_ack_or_delete(redis_client):
    job, entry = await admit(redis_client)
    consumer, token, _ = await claim(redis_client, job, entry)
    await redis_client.set(DLQ, b"wrong-type")
    with pytest.raises(CapacityRisk):
        await finish_job(redis_client, job, "doc-ocr-worker", entry, consumer, token, error_code="retry_exhausted")
    assert (await read_job(redis_client, job, "owner"))["status"] == "processing"
    assert await redis_client.get(f"payload:{job}") == b"payload"
    assert await redis_client.xlen(stream_key("doc-ocr-worker")) == 1
    assert (await redis_client.xpending(stream_key("doc-ocr-worker"), group_name("doc-ocr-worker")))["pending"] == 1
    await assert_capacity(redis_client, 1, 7)


async def test_reclaimed_attempt_supersedes_old_attempt(redis_client):
    job, entry = await admit(redis_client)
    consumer, token, _ = await claim(redis_client, job, entry)
    await redis_client.xclaim(stream_key("doc-ocr-worker"), group_name("doc-ocr-worker"), "replacement", 0, [entry])
    active = await begin_job(redis_client, job, "doc-ocr-worker", entry, "replacement", "")
    assert active
    newer = str(active["attempt"])
    assert (await finish_job(redis_client, job, "doc-ocr-worker", entry, consumer, token, result={}))[0] is False
    assert (await finish_job(redis_client, job, "doc-ocr-worker", entry, "replacement", newer, result={"text": "new"}))[0]
    assert (await read_job(redis_client, job, "owner"))["result"] == {"text": "new"}
    await assert_capacity(redis_client, 0, 0)


async def test_sweep_is_bounded_and_rotates_past_bad_jobs(redis_client):
    jobs = []
    for _ in range(105):
        job, _ = await admit(redis_client)
        await overdue(redis_client, job)
        jobs.append(job)
    # A wrong-type payload prevents one cleanup; later due jobs still resolve.
    blocked = (await redis_client.zrange(DEADLINES, 0, 0))[0].decode()
    await redis_client.delete(f"payload:{blocked}")
    await redis_client.lpush(f"payload:{blocked}", "wrong-type")
    offset = await sweep_expired(redis_client)
    assert offset == 1
    assert await redis_client.zcard(DEADLINES) == 6
    await sweep_expired(redis_client, offset)
    assert await redis_client.zcard(DEADLINES) == 1
    assert await redis_client.zscore(DEADLINES, blocked) is not None
    await redis_client.delete(f"payload:{blocked}")
    await sweep_expired(redis_client)
    await assert_capacity(redis_client, 0, 0)


@pytest.mark.parametrize("name", ["MAX_ACTIVE_JOBS", "PAYLOAD_TTL_SECONDS", "QUEUE_MEMORY_BUDGET_BYTES"])
@pytest.mark.parametrize("value", ["0", "-1", "invalid", "1.5"])
async def test_config_rejects_invalid_positive_inputs(monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    with pytest.raises(ValueError, match=name):
        QueueConfig.from_env()


async def test_legacy_count_fallback(monkeypatch):
    monkeypatch.delenv("MAX_ACTIVE_JOBS", raising=False)
    monkeypatch.setenv("STREAM_MAXLEN", "7")
    assert QueueConfig.from_env().max_active_jobs == 7


async def test_actual_oom_pressure_rejects_and_completes_after_relief(fault_redis):
    job, entry = await admit(fault_redis)
    consumer, token, _ = await claim(fault_redis, job, entry)
    before = await fault_redis.info("memory")
    count = 0
    with pytest.raises(OutOfMemoryError):
        for count in range(200):
            await fault_redis.set(f"pressure:{count}", b"x" * 262144)
    pressure = await fault_redis.info("memory")
    assert pressure["used_memory"] > before["used_memory"]
    assert await fault_redis.ping()
    with pytest.raises(CapacityRisk, match="memory_headroom"):
        await admit(fault_redis, "pressure-refused")
    # This configuration belongs exclusively to the verified fault container.
    await fault_redis.config_set("maxmemory", 1024 * 1024)
    with pytest.raises(ServiceUnavailable):
        await finish_job(fault_redis, job, "doc-ocr-worker", entry, consumer, token, result={})
    assert (await read_job(fault_redis, job, "owner"))["status"] == "processing"
    assert (await fault_redis.xpending(stream_key("doc-ocr-worker"), group_name("doc-ocr-worker")))["pending"] == 1
    assert await fault_redis.exists("job:pressure-refused", "payload:pressure-refused") == 0
    await fault_redis.config_set("maxmemory", 8 * 1024 * 1024)
    keys = [k async for k in fault_redis.scan_iter("pressure:*")]
    await fault_redis.delete(*keys)
    assert (await finish_job(fault_redis, job, "doc-ocr-worker", entry, consumer, token, result={"ok": True}))[0]
    await assert_capacity(fault_redis, 0, 0)
    print("OOM pressure:", {"maxmemory": pressure["maxmemory"], "used_memory": pressure["used_memory"], "filler_writes": count})


async def test_oom_after_preflight_is_definite_refusal(fault_redis, monkeypatch):
    original = queue_store.memory_headroom
    async def pressure(client, *args):
        budget = await original(client, *args)
        await client.config_set("maxmemory", 1024 * 1024)
        with pytest.raises(OutOfMemoryError):
            await client.set("confirm-actual-oom", b"x")
        return budget
    monkeypatch.setattr(queue_store, "memory_headroom", pressure)
    with pytest.raises(CapacityRisk, match="memory_headroom"):
        await admit(fault_redis, "after-preflight")
    assert await fault_redis.ping()
    assert await fault_redis.exists("job:after-preflight", "payload:after-preflight", DEADLINES, PAYLOAD_BYTES) == 0


@pytest.mark.parametrize("failed", [False, True])
async def test_completion_reserve_when_admission_is_closed(fault_redis, failed):
    job, entry = await admit(fault_redis, payload=b"x" * 16384)
    consumer, token, _ = await claim(fault_redis, job, entry)
    for index in range(200):
        info = await fault_redis.info("memory")
        if info["used_memory"] > int(info["maxmemory"] * 0.8):
            break
        await fault_redis.set(f"reserve-pressure:{index}", b"x" * 65536)
    else:
        raise AssertionError("pressure fixture did not reach admission budget")
    with pytest.raises(CapacityRisk):
        await admit(fault_redis, "reserve-refused")
    assert await fault_redis.ping()
    won, state = await finish_job(fault_redis, job, "doc-ocr-worker", entry, consumer, token,
                                  result={"text": "x" * 4096},
                                  error_code="invalid_input" if failed else "",
                                  message="Invalid image data")
    assert won and state["status"] == ("failed" if failed else "success")
    await assert_capacity(fault_redis, 0, 0)
    assert await fault_redis.get(f"payload:{job}") is None
    assert await fault_redis.exists("job:reserve-refused", "payload:reserve-refused") == 0
    print("Completion reserve:", {"used_memory": info["used_memory"], "maxmemory": info["maxmemory"], "failed": failed})


async def restricted_client(target, commands):
    client, url, _ = target
    name = "p04-fault-" + uuid.uuid4().hex[:12]
    await client.acl_setuser(name, enabled=True, nopass=True, commands=["+@all", *commands], keys=["*"])
    return name, Redis.from_url(url, username=name, decode_responses=False)


async def test_admission_rolls_back_only_its_writes_on_server_failure(fault_redis, queue_fault_target):
    name, restricted = await restricted_client(queue_fault_target, ["-xadd"])
    try:
        with pytest.raises(ServiceUnavailable, match="write_refused"):
            await admit(restricted, "partial-admission")
        assert await fault_redis.dbsize() == 0
    finally:
        await restricted.aclose()
        await fault_redis.acl_deluser(name)


async def test_interrupted_terminal_cleanup_resumes_without_double_release_or_dlq(fault_redis, queue_fault_target):
    job, entry = await admit(fault_redis)
    consumer, token, _ = await claim(fault_redis, job, entry)
    name, restricted = await restricted_client(queue_fault_target, ["-xdel"])
    try:
        with pytest.raises(ServiceUnavailable, match="stream_cleanup_unavailable"):
            await finish_job(restricted, job, "doc-ocr-worker", entry, consumer, token,
                             error_code="invalid_input", message="Invalid image data")
        state = await read_job(fault_redis, job, "owner")
        assert state["error"] == "Invalid image data"
        await assert_capacity(fault_redis, 1, 7)
        assert await fault_redis.xlen(DLQ) == 1
        assert await fault_redis.pttl(f"job:{job}") == -1
        assert not await expire_job(fault_redis, job)  # resumes cleanup, no second outcome
        await assert_capacity(fault_redis, 0, 0)
        assert await fault_redis.xlen(DLQ) == 1
        assert await read_job(fault_redis, job, "owner") == state
        assert not await expire_job(fault_redis, job)
        await assert_capacity(fault_redis, 0, 0)
    finally:
        await restricted.aclose()
        await fault_redis.acl_deluser(name)


@pytest.mark.parametrize("url", ["redis://127.0.0.1:16379/1", "redis://remote:16380/4", "redis://127.0.0.1:16380/0"])
async def test_backlog_guard_rejects_before_docker_or_redis_access(monkeypatch, url):
    from scripts.verify_backlog import target_info
    def no_docker(*args, **kwargs):
        raise AssertionError("unsafe endpoint reached connector")
    monkeypatch.setattr("subprocess.run", no_docker)
    with pytest.raises(ValueError, match="unsafe backlog"):
        target_info(url, "untrusted")


async def test_deadline_race_has_one_failure_and_one_release(redis_client):
    job, entry = await admit(redis_client)
    consumer, token, _ = await claim(redis_client, job, entry)
    await overdue(redis_client, job)
    results = await asyncio.gather(
        finish_job(redis_client, job, "doc-ocr-worker", entry, consumer, token, result={"text": "late"}),
        expire_job(redis_client, job),
    )
    assert int(results[0][0]) + int(results[1]) == 1
    assert (await read_job(redis_client, job, "owner"))["error"] == "Job deadline exceeded"
    assert await redis_client.xlen(DLQ) == 1
    await assert_capacity(redis_client, 0, 0)


@pytest.mark.parametrize("denied,remaining_bytes,released", [("-decrby", 7, b"0"), ("-zrem", 0, b"1")])
async def test_capacity_release_checkpoint_is_resumable(fault_redis, queue_fault_target, denied, remaining_bytes, released):
    job, entry = await admit(fault_redis)
    consumer, token, _ = await claim(fault_redis, job, entry)
    name, restricted = await restricted_client(queue_fault_target, [denied])
    try:
        with pytest.raises(ServiceUnavailable, match="release_unavailable"):
            await finish_job(restricted, job, "doc-ocr-worker", entry, consumer, token, result={"ok": True})
        await assert_capacity(fault_redis, 1, remaining_bytes)
        assert await fault_redis.hget(f"job:{job}", "released") == released
        assert (await read_job(fault_redis, job, "owner"))["status"] == "success"
        assert not await expire_job(fault_redis, job)
        await assert_capacity(fault_redis, 0, 0)
        assert not await expire_job(fault_redis, job)
        await assert_capacity(fault_redis, 0, 0)
    finally:
        await restricted.aclose()
        await fault_redis.acl_deluser(name)


@pytest.mark.parametrize("invalid", ["worker", "entry", "consumer", "unclaimed"])
async def test_begin_requires_exact_pending_owner_and_entry(redis_client, invalid):
    job, entry = await admit(redis_client)
    worker, consumer = "doc-ocr-worker", "owner-consumer"
    await redis_client.xgroup_create(stream_key(worker), group_name(worker), id="0")
    if invalid != "unclaimed":
        await redis_client.xreadgroup(group_name(worker), consumer, {stream_key(worker): ">"}, count=1)
    active = await begin_job(redis_client, job, "foreign-worker" if invalid == "worker" else worker,
                             "0-1" if invalid == "entry" else entry,
                             "foreign-consumer" if invalid == "consumer" else consumer, "attempt")
    assert active is None
    assert (await read_job(redis_client, job, "owner"))["status"] == "queued"
    assert await redis_client.get(f"payload:{job}") == b"payload"
    await assert_capacity(redis_client, 1, 7)


@pytest.mark.parametrize("payload", [b"\xff\x00\x80\xfe", b""])
async def test_binary_payload_survives_begin_and_finish(redis_client, payload):
    job, entry = await admit(redis_client, payload=payload)
    consumer, token, active = await claim(redis_client, job, entry)
    assert active["payload"] == payload
    won, state = await finish_job(redis_client, job, "doc-ocr-worker", entry, consumer, token,
                                  result={"bytes": len(payload)})
    assert won and state["result"] == {"bytes": len(payload)}
    await assert_capacity(redis_client, 0, 0)
    assert await redis_client.get(f"payload:{job}") is None


async def test_scheduled_attempt_cannot_publish_before_due(redis_client):
    job, entry = await admit(redis_client)
    consumer, token, _ = await claim(redis_client, job, entry)
    due = await schedule_retry(redis_client, job, "doc-ocr-worker", entry, consumer, token)
    assert due and await redis_client.zscore(retry_key("doc-ocr-worker"), entry) == due
    won, state = await finish_job(redis_client, job, "doc-ocr-worker", entry, consumer, token,
                                  result={"stale": True})
    assert not won and state is None
    assert (await read_job(redis_client, job, "owner"))["status"] == "processing"
    await assert_capacity(redis_client, 1, 7)
