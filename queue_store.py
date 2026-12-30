"""Standalone Redis 7 lifecycle. Clients must preserve binary responses."""
from dataclasses import dataclass
import json
import os
from redis.exceptions import ConnectionError, ResponseError, TimeoutError, OutOfMemoryError, NoPermissionError, ReadOnlyError

DEADLINES = "inference:deadlines"
PAYLOAD_BYTES = "inference:payload_bytes"
DLQ = "inference_jobs_dlq"
RETENTION_SECONDS = 7200
# The original replay measured about 1 KiB/job including a 256-byte payload.
# This conservative provisional allowance is not allocator/result accounting.
METADATA_ALLOWANCE = 4096


class QueueError(Exception):
    def __init__(self, cause):
        self.cause = cause
        super().__init__(cause)


class QueueFull(QueueError):
    pass


class CapacityRisk(QueueError):
    pass


class ServiceUnavailable(QueueError):
    pass


class UnknownOutcome(QueueError):
    pass


class IdempotencyConflict(QueueError):
    pass


def expected_redis_error(exc):
    return isinstance(exc, (ConnectionError, TimeoutError, OutOfMemoryError, NoPermissionError, ReadOnlyError)) or (
        isinstance(exc, ResponseError) and str(exc).startswith(
            ("OOM", "WRONGTYPE", "NOPERM", "READONLY", "LOADING", "MASTERDOWN", "MISCONF", "CLUSTERDOWN", "BUSY")))


def _positive(name, value):
    if not str(value).isascii() or not str(value).isdigit() or not 0 < int(value) <= 2147483647:
        raise ValueError(f"{name} must be a positive integer no greater than 2147483647")
    return int(value)


@dataclass(frozen=True)
class QueueConfig:
    max_active_jobs: int = 10000
    payload_ttl_seconds: int = 3600
    memory_budget_bytes: int | None = None

    def __post_init__(self):
        _positive("MAX_ACTIVE_JOBS", self.max_active_jobs)
        _positive("PAYLOAD_TTL_SECONDS", self.payload_ttl_seconds)
        if self.memory_budget_bytes is not None:
            _positive("QUEUE_MEMORY_BUDGET_BYTES", self.memory_budget_bytes)

    @classmethod
    def from_env(cls):
        return cls(_positive("MAX_ACTIVE_JOBS", os.getenv("MAX_ACTIVE_JOBS", os.getenv("STREAM_MAXLEN", "10000"))),
                   _positive("PAYLOAD_TTL_SECONDS", os.getenv("PAYLOAD_TTL_SECONDS", "3600")),
                   _positive("QUEUE_MEMORY_BUDGET_BYTES", os.environ["QUEUE_MEMORY_BUDGET_BYTES"])
                   if os.getenv("QUEUE_MEMORY_BUDGET_BYTES") else None)


def text(value):
    return value.decode("utf-8") if isinstance(value, bytes) else value


def stream_key(worker):
    return f"inference_jobs:{worker}"


def group_name(worker):
    return f"{worker}_group"


def retry_key(worker):
    return f"inference:retry:{worker}"


def _keys(job_id, worker):
    return [f"job:{job_id}", f"payload:{job_id}", DEADLINES, PAYLOAD_BYTES, stream_key(worker), DLQ]


async def memory_headroom(redis, incoming_bytes=0, config=None):
    """Advisory measured check, supplemented by atomic count/byte checks."""
    config = config or QueueConfig.from_env()
    try:
        info = await redis.info("memory")
    except (ConnectionError, TimeoutError, ResponseError) as exc:
        if not expected_redis_error(exc):
            raise
        raise ServiceUnavailable("memory_probe_unavailable") from None
    limit = int(info["maxmemory"])
    if text(info["maxmemory_policy"]) != "noeviction":
        raise CapacityRisk("unsafe_eviction_policy")
    budget = int(limit * 0.8) if limit else 128 * 1024 * 1024
    if config.memory_budget_bytes is not None:
        budget = min(budget, config.memory_budget_bytes)
    if int(info["used_memory"]) + incoming_bytes + METADATA_ALLOWANCE > budget:
        raise CapacityRisk("memory_headroom")
    return budget


_TYPES = r"""
local function kind(key) return redis.call('TYPE', key).ok end
local function compatible(key, expected)
    local t = kind(key)
    return t == 'none' or t == expected
end
local function failed(reply) return type(reply) == 'table' and reply.err end
local function now_ms()
    local t = redis.call('TIME')
    return tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
end
"""

_ADMIT = _TYPES + r"""
if ARGV[14] ~= '' then
    if not compatible(KEYS[9], 'hash') then return {'RISK', 'invalid_binding_type'} end
    local binding = redis.call('HMGET', KEYS[9], 'fingerprint', 'response')
    if binding[1] then
        if binding[1] ~= ARGV[14] then return {'CONFLICT'} end
        return {'REPLAY', binding[2]}
    end
end
local count_limit, ttl, budget, allowance = tonumber(ARGV[10]), tonumber(ARGV[9]), tonumber(ARGV[11]), tonumber(ARGV[12])
if not count_limit or count_limit < 1 or count_limit % 1 ~= 0 or not ttl or ttl < 1 or ttl % 1 ~= 0
    or not budget or budget < 1 or not allowance or allowance < 1 or #ARGV[1] == 0 or #ARGV[3] == 0 then
    return redis.error_reply('ERR invalid queue arguments')
end
if not compatible(KEYS[3], 'zset') or not compatible(KEYS[4], 'string') or not compatible(KEYS[5], 'stream') then
    return {'RISK', 'invalid_queue_type'}
end
for _, i in ipairs({1, 2, 6, 7, 8}) do
    if redis.call('EXISTS', KEYS[i]) ~= 0 then return {'RISK', 'job_id_collision'} end
end
if redis.call('ZSCORE', KEYS[3], ARGV[1]) then return {'RISK', 'job_id_collision'} end
local original_bytes = redis.call('GET', KEYS[4])
if original_bytes and not string.match(original_bytes, '^%d+$') then return {'RISK', 'invalid_byte_counter'} end
local bytes, count = tonumber(original_bytes or '0'), redis.call('ZCARD', KEYS[3])
if count >= count_limit then return {'FULL', 'active_count'} end
if bytes + #ARGV[8] + (count + 1) * allowance > budget then return {'FULL', 'active_bytes'} end
local info = redis.call('INFO', 'memory')
local used = tonumber(string.match(info, '\r\nused_memory:(%d+)'))
local limit = tonumber(string.match(info, '\r\nmaxmemory:(%d+)'))
local policy = string.match(info, '\r\nmaxmemory_policy:([^\r\n]+)')
if not used or not limit or policy ~= 'noeviction' or (limit > 0 and budget > math.floor(limit * 0.8))
    or used + #ARGV[8] + allowance > budget then return {'RISK', 'memory_headroom'} end
local deadline = now_ms() + ttl
local payload_created, job_created, reserved, counted, entry, bound = false, false, false, false, false, false
local stream_created = kind(KEYS[5]) == 'none'
local function rollback()
    local ok = true
    local function undo(...) if failed(redis.pcall(...)) then ok = false end end
    if bound then undo('DEL', KEYS[9]) end
    if entry then undo('XDEL', KEYS[5], entry) end
    if stream_created and kind(KEYS[5]) == 'stream' and redis.call('XLEN', KEYS[5]) == 0 then undo('DEL', KEYS[5]) end
    if counted then
        if original_bytes then undo('SET', KEYS[4], original_bytes) else undo('DEL', KEYS[4]) end
    end
    if reserved then undo('ZREM', KEYS[3], ARGV[1]) end
    if job_created then undo('DEL', KEYS[1]) end
    if payload_created then undo('DEL', KEYS[2]) end
    if ok then return {'REFUSED', 'write_refused'} else return {'UNKNOWN', 'cleanup_incomplete'} end
end
local result = redis.pcall('SET', KEYS[2], ARGV[8], 'PX', ttl, 'NX')
if failed(result) or not result then return rollback() end
payload_created = true
result = redis.pcall('HSET', KEYS[1], 'owner', ARGV[2], 'state', ARGV[13], 'phase', 'queued',
    'worker', ARGV[3], 'entry', '', 'deadline', deadline, 'size', #ARGV[8],
    'model_id', ARGV[4], 'model_name', ARGV[5], 'model_version', ARGV[6], 'api_key_id', ARGV[7], 'released', '0')
if failed(result) then return rollback() end
job_created = true
result = redis.pcall('ZADD', KEYS[3], 'NX', deadline, ARGV[1])
if failed(result) then return rollback() end
reserved = true
result = redis.pcall('SET', KEYS[4], bytes + #ARGV[8])
if failed(result) then return rollback() end
counted = true
result = redis.pcall('XADD', KEYS[5], '*', 'job_id', ARGV[1], 'model_id', ARGV[4], 'model_name', ARGV[5],
    'model_version', ARGV[6], 'worker_name', ARGV[3], 'api_key_id', ARGV[7], 'status', 'queued')
if failed(result) then return rollback() end
entry = result
result = redis.pcall('HSET', KEYS[1], 'entry', entry, 'starts', '0')
if failed(result) then return rollback() end
if ARGV[14] ~= '' then
    result = redis.pcall('HSET', KEYS[1], 'idempotency', KEYS[9])
    if failed(result) then return rollback() end
    result = redis.pcall('HSET', KEYS[9], 'fingerprint', ARGV[14], 'response', ARGV[15], 'job_id', ARGV[1])
    if failed(result) then return rollback() end
    bound = true
end
return {'ACCEPTED', entry, tostring(deadline)}
"""

_BEGIN = _TYPES + r"""
if not compatible(KEYS[1], 'hash') or not compatible(KEYS[2], 'string') or not compatible(KEYS[3], 'zset')
    or not compatible(KEYS[5], 'stream') or not compatible(KEYS[7], 'zset') then return {'RISK', 'invalid_queue_type'} end
local job = redis.call('HMGET', KEYS[1], 'phase', 'worker', 'entry', 'deadline', 'model_id', 'model_name', 'model_version')
if not job[1] or job[2] ~= ARGV[2] or job[3] ~= ARGV[3] then return {'STALE'} end
if job[1] == 'terminal' then return {'RESOLVED'} end
if not redis.call('ZSCORE', KEYS[3], ARGV[1]) then return {'STALE'} end
if tonumber(job[4]) <= now_ms() then return {'OVERDUE'} end
if redis.call('ZSCORE', KEYS[7], ARGV[3]) then return {'STALE'} end
local pending = redis.pcall('XPENDING', KEYS[5], ARGV[4], ARGV[3], ARGV[3], 1)
if failed(pending) then
    if string.find(pending.err, 'NOGROUP', 1, true) then return {'STALE'} end
    return redis.error_reply(pending.err)
end
if #pending ~= 1 or pending[1][2] ~= ARGV[5] then return {'STALE'} end
local starts = tonumber(redis.call('HGET', KEYS[1], 'starts') or '0')
if not starts or starts < 0 or starts % 1 ~= 0 then return {'RISK', 'invalid_attempt_count'} end
if starts >= 4 then return {'EXHAUSTED'} end
local payload = redis.call('GET', KEYS[2])
local result = redis.pcall('HSET', KEYS[1], 'phase', 'processing', 'state', ARGV[7], 'attempt', tostring(starts + 1), 'starts', tostring(starts + 1))
if failed(result) then return {'RETRY', 'begin_unavailable'} end
return {'BEGUN', payload or false, job[5], job[6], job[7], starts + 1}
"""

_FINISH = _TYPES + r"""
for i, expected in ipairs({'hash', 'string', 'zset', 'string', 'stream', 'stream', 'zset'}) do
    if not compatible(KEYS[i], expected) then return {'RISK', 'invalid_queue_type'} end
end
local job = redis.call('HMGET', KEYS[1], 'phase', 'worker', 'entry', 'deadline', 'attempt', 'size', 'completed', 'state', 'dlq_id', 'released')
if not job[1] or job[2] ~= ARGV[2] or job[3] ~= ARGV[3] then return {'STALE'} end
local now, fresh = now_ms(), job[1] ~= 'terminal'
local member = redis.call('ZSCORE', KEYS[3], ARGV[1])
local bytes, size = redis.call('GET', KEYS[4]), tonumber(job[6])
if member and (not bytes or not string.match(bytes, '^%d+$') or not size or size < 0 or size % 1 ~= 0
    or (job[10] ~= '1' and tonumber(bytes) < size)) then
    return {'RISK', 'invalid_byte_counter'}
end
if not fresh and ARGV[7] ~= 'expiry' and job[5] ~= ARGV[6] then return {'STALE'} end
if fresh then
    if not member then return {'STALE'} end
    if ARGV[7] == 'expiry' then
        if tonumber(job[4]) > now then return {'STALE'} end
    else
        if redis.call('ZSCORE', KEYS[7], ARGV[3]) then return {'STALE'} end
        if job[1] ~= 'processing' or job[5] ~= ARGV[6] then return {'STALE'} end
        local pending = redis.pcall('XPENDING', KEYS[5], ARGV[4], ARGV[3], ARGV[3], 1)
        if failed(pending) then
            if string.find(pending.err, 'NOGROUP', 1, true) then return {'STALE'} end
            return redis.error_reply(pending.err)
        end
        if #pending ~= 1 or pending[1][2] ~= ARGV[5] then return {'STALE'} end
    end
    local state, reason = ARGV[8], ARGV[9]
    if tonumber(job[4]) <= now then
        state = cjson.encode({job_id=ARGV[1], status='failed', error='Job deadline exceeded'})
        reason = 'deadline_exceeded'
    end
    local published = redis.pcall('HSET', KEYS[1], 'phase', 'terminal', 'state', state, 'completed', now, 'reason', reason)
    if failed(published) then return {'RETRY', 'publication_unavailable'} end
    job[7], job[8] = tostring(now), state
end
-- Until cleanup completes retain metadata and make its reservation due again.
local function retry(cause)
    redis.pcall('PERSIST', KEYS[1])
    return {'RETRY', cause}
end
if member and failed(redis.pcall('ZADD', KEYS[3], job[7], ARGV[1])) then return retry('cleanup_unavailable') end
local reason = redis.call('HGET', KEYS[1], 'reason')
if reason and reason ~= '' and not job[9] then
    local details = redis.call('HMGET', KEYS[1], 'model_id', 'model_name', 'model_version', 'worker')
    local diagnostic = redis.pcall('XADD', KEYS[6], 'MAXLEN', '~', 1000, '*', 'job_id', ARGV[1], 'reason', reason,
        'model_id', details[1], 'model_name', details[2], 'model_version', details[3], 'worker_name', details[4])
    if failed(diagnostic) then return retry('diagnostic_unavailable') end
    if failed(redis.pcall('HSET', KEYS[1], 'dlq_id', diagnostic)) then
        redis.pcall('XDEL', KEYS[6], diagnostic)
        return retry('diagnostic_unavailable')
    end
end
if failed(redis.pcall('DEL', KEYS[2])) then return retry('payload_cleanup_unavailable') end
if redis.call('ZSCORE', KEYS[7], ARGV[3]) and failed(redis.pcall('ZREM', KEYS[7], ARGV[3])) then
    return retry('retry_cleanup_unavailable')
end
local ack = redis.pcall('XACK', KEYS[5], ARGV[4], ARGV[3])
if failed(ack) and not string.find(ack.err, 'NOGROUP', 1, true) then return retry('ack_unavailable') end
if failed(redis.pcall('XDEL', KEYS[5], ARGV[3])) then return retry('stream_cleanup_unavailable') end
if failed(redis.pcall('PEXPIREAT', KEYS[1], tonumber(job[7]) + 7200000)) then return retry('retention_unavailable') end
local binding = redis.call('HGET', KEYS[1], 'idempotency')
if binding and redis.call('HGET', binding, 'job_id') == ARGV[1] then
    if failed(redis.pcall('PEXPIREAT', binding, tonumber(job[7]) + 7200000)) then return retry('binding_retention_unavailable') end
end
if member then
    if job[10] ~= '1' then
        -- Preallocated checkpoint: a later ZREM failure must not decrement twice.
        if failed(redis.pcall('HSET', KEYS[1], 'released', '1')) then return retry('release_unavailable') end
        if failed(redis.pcall('DECRBY', KEYS[4], size)) then
            local reset = redis.pcall('HSET', KEYS[1], 'released', '0')
            if failed(reset) then return {'UNKNOWN', 'release_state_uncertain'} end
            return retry('release_unavailable')
        end
    end
    if failed(redis.pcall('ZREM', KEYS[3], ARGV[1])) then return retry('release_unavailable') end
end
return {'FINISHED', fresh and 1 or 0, job[8]}
"""

_SCHEDULE = _TYPES + r"""
if not compatible(KEYS[1], 'hash') or not compatible(KEYS[2], 'stream') or not compatible(KEYS[3], 'zset')
    or not compatible(KEYS[4], 'zset') then return {'RISK', 'invalid_queue_type'} end
local job = redis.call('HMGET', KEYS[1], 'phase', 'worker', 'entry', 'attempt', 'starts', 'deadline')
if job[1] ~= 'processing' or job[2] ~= ARGV[2] or job[3] ~= ARGV[3] or job[4] ~= ARGV[6] then return {'STALE'} end
local now = now_ms()
if tonumber(job[6]) <= now or not redis.call('ZSCORE', KEYS[4], ARGV[1]) then return {'OVERDUE'} end
if redis.call('ZSCORE', KEYS[3], ARGV[3]) then return {'STALE'} end
local pending = redis.pcall('XPENDING', KEYS[2], ARGV[4], ARGV[3], ARGV[3], 1)
if failed(pending) then return redis.error_reply(pending.err) end
if #pending ~= 1 or pending[1][2] ~= ARGV[5] then return {'STALE'} end
local starts = tonumber(job[5])
if not starts or starts < 1 or starts > 3 then return {'STALE'} end
local due = now + (2 ^ starts) * 1000
local added = redis.pcall('ZADD', KEYS[3], 'NX', due, ARGV[3])
if failed(added) then return {'RETRY', 'schedule_unavailable'} end
if added ~= 1 then return {'STALE'} end
return {'SCHEDULED', tostring(due)}
"""

_TAKE_DUE = _TYPES + r"""
if not compatible(KEYS[1], 'hash') or not compatible(KEYS[2], 'stream') or not compatible(KEYS[3], 'zset')
    or not compatible(KEYS[4], 'zset') then return {'RISK', 'invalid_queue_type'} end
local due = redis.call('ZSCORE', KEYS[3], ARGV[3])
if not due or tonumber(due) > now_ms() then return {'STALE'} end
local job = redis.call('HMGET', KEYS[1], 'phase', 'worker', 'entry', 'deadline')
if not job[1] or job[2] ~= ARGV[2] or job[3] ~= ARGV[3] or job[1] == 'terminal'
    or not redis.call('ZSCORE', KEYS[4], ARGV[1]) then
    redis.call('ZREM', KEYS[3], ARGV[3]); return {'STALE'}
end
if tonumber(job[4]) <= now_ms() then return {'OVERDUE'} end
local pending = redis.pcall('XPENDING', KEYS[2], ARGV[4], ARGV[3], ARGV[3], 1)
if failed(pending) then return redis.error_reply(pending.err) end
if #pending ~= 1 then return {'STALE'} end
local claimed = redis.pcall('XCLAIM', KEYS[2], ARGV[4], ARGV[5], 0, ARGV[3], 'JUSTID')
if failed(claimed) or #claimed ~= 1 then return {'RETRY', 'due_claim_unavailable'} end
if failed(redis.pcall('ZREM', KEYS[3], ARGV[3])) then return {'RETRY', 'due_release_unavailable'} end
return {'TAKEN', ARGV[3]}
"""

_HEARTBEAT = _TYPES + r"""
if not compatible(KEYS[1], 'hash') or not compatible(KEYS[2], 'stream') or not compatible(KEYS[3], 'zset')
    or not compatible(KEYS[4], 'zset') then return {'RISK', 'invalid_queue_type'} end
local job = redis.call('HMGET', KEYS[1], 'phase', 'worker', 'entry', 'deadline', 'attempt')
if job[1] ~= 'processing' or job[2] ~= ARGV[2] or job[3] ~= ARGV[3] or job[5] ~= ARGV[6]
    or tonumber(job[4]) <= now_ms() or not redis.call('ZSCORE', KEYS[4], ARGV[1])
    or redis.call('ZSCORE', KEYS[3], ARGV[3]) then return {'STALE'} end
local pending = redis.pcall('XPENDING', KEYS[2], ARGV[4], ARGV[3], ARGV[3], 1)
if failed(pending) then return redis.error_reply(pending.err) end
if #pending ~= 1 or pending[1][2] ~= ARGV[5] then return {'STALE'} end
local claimed = redis.pcall('XCLAIM', KEYS[2], ARGV[4], ARGV[5], 0, ARGV[3], 'IDLE', 0, 'JUSTID')
if failed(claimed) or #claimed ~= 1 then return {'RETRY', 'heartbeat_unavailable'} end
return {'ALIVE'}
"""


async def _eval(redis, script, keys, args, admission=False):
    try:
        return await redis.eval(script, len(keys), *keys, *args)
    except (ConnectionError, TimeoutError):
        # The write may have committed; never compensate for a lost reply.
        if admission:
            raise UnknownOutcome("admission_reply_lost") from None
        raise ServiceUnavailable("transition_reply_lost") from None
    except ResponseError as exc:
        if not expected_redis_error(exc):
            raise
        raise ServiceUnavailable("redis_write_refused") from None


def _check_reply(reply):
    code = text(reply[0])
    errors = {"CONFLICT": IdempotencyConflict, "FULL": QueueFull, "RISK": CapacityRisk, "RETRY": ServiceUnavailable,
              "REFUSED": ServiceUnavailable, "UNKNOWN": UnknownOutcome}
    if code in errors:
        cause = text(reply[1]) if len(reply) > 1 else code
        raise errors[code](cause)
    return code


async def lookup_idempotency(redis, binding_key, fingerprint):
    reply = await _eval(redis, _TYPES + r"""
if not compatible(KEYS[1], 'hash') then return {'RISK', 'invalid_binding_type'} end
local values = redis.call('HMGET', KEYS[1], 'fingerprint', 'response')
if not values[1] then return {'MISSING'} end
if values[1] ~= ARGV[1] then return {'CONFLICT'} end
return {'REPLAY', values[2]}
""", [binding_key], [fingerprint])
    return json.loads(reply[1]) if _check_reply(reply) == 'REPLAY' else None


async def admit_job(redis, job_id, owner, worker, model_id, model_name, model_version, api_key_id, payload, config=None,
                    *, binding_key='', fingerprint='', response=None):
    config = config or QueueConfig.from_env()
    if not isinstance(payload, bytes):
        raise TypeError("queue payload must be bytes")
    if binding_key:
        replay = await lookup_idempotency(redis, binding_key, fingerprint)
        if replay is not None:
            return replay
    try:
        budget = await memory_headroom(redis, len(payload), config)
    except QueueError:
        if binding_key:
            replay = await lookup_idempotency(redis, binding_key, fingerprint)
            if replay is not None:
                return replay
        raise
    state = json.dumps({"job_id": job_id, "status": "queued", "model_name": model_name, "model_version": model_version})
    keys = _keys(job_id, worker)[:5] + [f"job:{job_id}:owner", f"job:{job_id}:status", f"result:{job_id}"]
    if binding_key:
        keys.append(binding_key)
    reply = await _eval(redis, _ADMIT, keys, [job_id, owner, worker, model_id, model_name, model_version, api_key_id,
                        payload, config.payload_ttl_seconds * 1000, config.max_active_jobs, budget, METADATA_ALLOWANCE, state,
                        fingerprint, json.dumps(response)], admission=True)
    code = _check_reply(reply)
    if code == 'REPLAY':
        return json.loads(reply[1])
    if code != "ACCEPTED":
        raise RuntimeError("unexpected admission reply")
    return response if binding_key else text(reply[1])


async def begin_job(redis, job_id, worker, entry, consumer, attempt):
    state = json.dumps({"job_id": job_id, "status": "processing"})
    reply = await _eval(redis, _BEGIN, _keys(job_id, worker) + [retry_key(worker)], [job_id, worker, text(entry), group_name(worker), consumer, attempt, state])
    code = _check_reply(reply)
    if code in {"OVERDUE", "RESOLVED"}:
        await expire_job(redis, job_id)
        return None
    if code == "STALE":
        return None
    if code == "EXHAUSTED":
        return {"exhausted": True}
    if code != "BEGUN":
        raise RuntimeError("unexpected begin reply")
    return {"payload": reply[1], "model_id": text(reply[2]), "model_name": text(reply[3]), "model_version": text(reply[4]), "attempt": int(reply[5])}


async def schedule_retry(redis, job_id, worker, entry, consumer, attempt):
    keys = [f"job:{job_id}", stream_key(worker), retry_key(worker), DEADLINES]
    reply = await _eval(redis, _SCHEDULE, keys, [job_id, worker, text(entry), group_name(worker), consumer, str(attempt)])
    code = _check_reply(reply)
    return int(reply[1]) if code == "SCHEDULED" else None


async def take_due_retry(redis, job_id, worker, entry, consumer):
    keys = [f"job:{job_id}", stream_key(worker), retry_key(worker), DEADLINES]
    reply = await _eval(redis, _TAKE_DUE, keys, [job_id, worker, text(entry), group_name(worker), consumer])
    code = _check_reply(reply)
    if code == "OVERDUE":
        await expire_job(redis, job_id)
    return code == "TAKEN"


async def heartbeat_job(redis, job_id, worker, entry, consumer, attempt):
    keys = [f"job:{job_id}", stream_key(worker), retry_key(worker), DEADLINES]
    reply = await _eval(redis, _HEARTBEAT, keys, [job_id, worker, text(entry), group_name(worker), consumer, str(attempt)])
    return _check_reply(reply) == "ALIVE"


async def finish_job(redis, job_id, worker, entry, consumer="", attempt="", *, result=None, error_code="", message="", expiry=False):
    safe_errors = {"deadline_exceeded": "Job deadline exceeded", "payload_expired": "payload expired",
                   "invalid_input": message if message in {"Invalid image data", "Invalid audio data"} else "Invalid input",
                   "retry_exhausted": "Inference failed"}
    if error_code and error_code not in safe_errors:
        raise ValueError("unknown queue error category")
    state = {"job_id": job_id, "status": "failed" if error_code else "success"}
    state.update({"error": safe_errors[error_code]} if error_code else {"result": result})
    reply = await _eval(redis, _FINISH, _keys(job_id, worker) + [retry_key(worker)], [job_id, worker, text(entry), group_name(worker), consumer,
                        attempt, "expiry" if expiry else "worker", json.dumps(state, allow_nan=False), error_code])
    code = _check_reply(reply)
    if code == "STALE":
        return False, None
    if code != "FINISHED":
        raise RuntimeError("unexpected finish reply")
    return bool(reply[1]), json.loads(reply[2])


async def expire_job(redis, job_id):
    try:
        worker, entry = await redis.hmget(f"job:{job_id}", "worker", "entry")
    except (ConnectionError, TimeoutError, ResponseError) as exc:
        if not expected_redis_error(exc):
            raise
        raise ServiceUnavailable("expiry_read_unavailable") from None
    if worker is None or entry is None:
        return False
    won, _ = await finish_job(redis, job_id, text(worker), text(entry), error_code="deadline_exceeded", expiry=True)
    return won


async def sweep_expired(redis, offset=0):
    """Select at most 100 due IDs; rotate past failed cleanups without KEYS."""
    seconds, micros = await redis.time()
    ids = await redis.zrangebyscore(DEADLINES, "-inf", seconds * 1000 + micros // 1000, start=offset, num=100)
    remaining = 0
    for value in ids:
        try:
            await expire_job(redis, text(value))
        except QueueError:
            pass  # keep its reservation and metadata for a later pass
        if await redis.zscore(DEADLINES, value) is not None:
            remaining += 1
    return offset + remaining if len(ids) == 100 else 0


async def read_job(redis, job_id, owner):
    try:
        stored_owner, state, phase, deadline = await redis.hmget(f"job:{job_id}", "owner", "state", "phase", "deadline")
        if stored_owner is not None:
            if text(stored_owner) != owner:
                return None
            if text(phase) != "terminal":
                seconds, micros = await redis.time()
                if int(deadline) <= seconds * 1000 + micros // 1000:
                    await expire_job(redis, job_id)
                    stored_owner, state = await redis.hmget(f"job:{job_id}", "owner", "state")
                    if text(stored_owner) != owner:
                        return None
            return json.loads(state) if state else None
        legacy_owner, result, status = await redis.mget(f"job:{job_id}:owner", f"result:{job_id}", f"job:{job_id}:status")
        if text(legacy_owner) != owner:
            return None
        return json.loads(result or status) if result or status else None
    except (ConnectionError, TimeoutError, ResponseError) as exc:
        if not expected_redis_error(exc):
            raise
        raise ServiceUnavailable("status_read_unavailable") from None
