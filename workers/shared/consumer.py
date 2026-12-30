"""Serial Redis consumer with one pending entry through ordinary retries."""
import asyncio
import logging
import os
import time
import uuid
from redis.exceptions import ResponseError
from redis.asyncio import Redis
from queue_store import (begin_job, finish_job, schedule_retry, take_due_retry, heartbeat_job,
                         group_name, stream_key, retry_key, DEADLINES, DLQ, QueueError, text)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


class Consumer:
    def __init__(self, worker_name, inference, metric_writer, preload=None):
        self.WORKER_NAME = worker_name
        self.CONSUMER = f"{worker_name}-{os.getenv('HOSTNAME', '1')}-{os.getpid()}-{uuid.uuid4().hex[:8]}"
        self.STREAM = stream_key(worker_name)
        self.RECLAIM_IDLE_MS = int(os.getenv("RECLAIM_IDLE_MS", "300000"))
        self.REDIS_URL = os.getenv("REDIS_URL", "redis://redis:6379")
        self.MAX_RETRIES = 3
        self.RETRY_DELAY_BASE = 2
        self.MAINTENANCE_INTERVAL_SECONDS = 30.0
        self.infer = inference
        self.log_metric = metric_writer
        self.preload = preload
        self.asyncio = asyncio
        self.time = time
        self.Redis = Redis

    def decode_fields(self, fields):
        return {(key.decode() if isinstance(key, bytes) else key):
                (value.decode() if isinstance(value, bytes) and key not in (b"payload", "payload") else value)
                for key, value in fields.items()}

    async def _run_model(self, redis, job_id, entry_id, active):
        interval = max(0.02, min(1.0, self.RECLAIM_IDLE_MS / 3000))
        task = self.asyncio.create_task(self.asyncio.to_thread(self.infer, active["payload"]))
        try:
            while True:
                done, _ = await self.asyncio.wait({task}, timeout=interval)
                if done:
                    try:
                        return True, task.result(), "", ""
                    except ValueError as exc:
                        return True, None, "invalid_input", str(exc)
                    except Exception:
                        return True, None, "transient", ""
                if not await heartbeat_job(redis, job_id, self.WORKER_NAME, entry_id, self.CONSUMER, active["attempt"]):
                    return False, None, "", ""
        finally:
            if not task.done():
                # Cancelling an await cannot stop native inference. Wait for it
                # before this consumer can start another model invocation.
                try:
                    await self.asyncio.shield(task)
                except Exception:
                    pass

    async def process_entry(self, redis, group, entry_id, fields):
        try:
            job = self.decode_fields(fields)
        except (UnicodeError, TypeError):
            raw_id = fields.get(b"job_id", fields.get("job_id")) if isinstance(fields, dict) else None
            try:
                job = {"job_id": text(raw_id)} if raw_id else {}
            except UnicodeError:
                job = {}
        job_id = job.get("job_id")
        if group != group_name(self.WORKER_NAME):
            return
        if not job_id:
            await redis.xadd(DLQ, {"entry_id": entry_id, "reason": "malformed_entry",
                                   "worker_name": self.WORKER_NAME}, maxlen=1000, approximate=True)
            await redis.xack(self.STREAM, group, entry_id)
            await redis.xdel(self.STREAM, entry_id)
            return
        started = self.time.monotonic()
        active = await begin_job(redis, job_id, self.WORKER_NAME, entry_id, self.CONSUMER, "")
        if active is None:
            return
        if active.get("exhausted"):
            token = await redis.hget(f"job:{job_id}", "attempt")
            won, _ = await finish_job(redis, job_id, self.WORKER_NAME, entry_id, self.CONSUMER, text(token),
                                      error_code="retry_exhausted")
            if won:
                identity = await redis.hmget(f"job:{job_id}", "model_id", "model_name", "model_version")
                try:
                    await self.asyncio.to_thread(self.log_metric, job_id, *(text(value) for value in identity),
                                                 self.WORKER_NAME, "error", 0)
                except Exception:
                    logger.warning("Job %s metric unavailable", job_id)
            return
        if job.get("worker_name") != self.WORKER_NAME:
            await finish_job(redis, job_id, self.WORKER_NAME, entry_id, self.CONSUMER,
                             str(active["attempt"]), error_code="invalid_input")
            return
        result, error_code, message = None, "", ""
        if active["payload"] is None:
            error_code = "payload_expired"
        else:
            owned, result, error_code, message = await self._run_model(redis, job_id, entry_id, active)
            if not owned:
                return
        if error_code == "transient":
            if active["attempt"] < 4:
                await schedule_retry(redis, job_id, self.WORKER_NAME, entry_id, self.CONSUMER, active["attempt"])
                return
            error_code = "retry_exhausted"
        elapsed = int((self.time.monotonic() - started) * 1000)
        won, state = await finish_job(redis, job_id, self.WORKER_NAME, entry_id, self.CONSUMER,
                                     str(active["attempt"]), result=result, error_code=error_code, message=message)
        if won:
            try:
                await self.asyncio.to_thread(self.log_metric, job_id, active["model_id"], active["model_name"],
                                             active["model_version"], self.WORKER_NAME,
                                             "success" if state["status"] == "success" else "error", elapsed)
            except Exception:
                logger.warning("Job %s metric unavailable", job_id)

    async def log_consumer_lag(self, redis, group):
        try:
            active = await redis.zcard(DEADLINES)
            pending = await redis.xpending(self.STREAM, group)
            logger.info("[%s] Active jobs across workers: %s, Pending: %s", self.WORKER_NAME, active, pending["pending"])
        except Exception:
            logger.debug("Consumer lag metrics unavailable")

    async def reclaim_stale(self, redis, group):
        cursor = getattr(self, "_reclaim_cursor", "0-0")
        for _ in range(10):
            response = await redis.xautoclaim(self.STREAM, group, self.CONSUMER, self.RECLAIM_IDLE_MS,
                                              start_id=cursor, count=1)
            cursor, entries = response[0], response[1]
            for entry_id, fields in entries:
                if await redis.zscore(retry_key(self.WORKER_NAME), entry_id) is None:
                    await self.process_entry(redis, group, entry_id, fields)
                    self._reclaim_cursor = cursor
                    return True
            if cursor in (b"0-0", "0-0"):
                break
        self._reclaim_cursor = cursor
        return False

    async def _due_once(self, redis, group):
        seconds, micros = await redis.time()
        ids = await redis.zrangebyscore(retry_key(self.WORKER_NAME), "-inf", seconds * 1000 + micros // 1000,
                                        start=0, num=1)
        if not ids:
            return False
        entry = ids[0]
        values = await redis.xrange(self.STREAM, min=entry, max=entry, count=1)
        if not values:
            await redis.zrem(retry_key(self.WORKER_NAME), entry)
            return False
        fields = values[0][1]
        if b"job_id" not in fields:
            claimed = await redis.xclaim(self.STREAM, group, self.CONSUMER, 0, [entry], justid=True)
            if claimed:
                await self.process_entry(redis, group, entry, fields)
            await redis.zrem(retry_key(self.WORKER_NAME), entry)
            return bool(claimed)
        if await take_due_retry(redis, fields[b"job_id"].decode(), self.WORKER_NAME, entry, self.CONSUMER):
            await self.process_entry(redis, group, entry, fields)
            return True
        return False

    async def consume_loop(self):
        if self.preload:
            self.preload()
        redis = self.Redis.from_url(self.REDIS_URL, decode_responses=False)
        group = group_name(self.WORKER_NAME)
        source = 0
        last_maintenance = self.time.monotonic()
        try:
            while True:
                try:
                    try:
                        await redis.xgroup_create(self.STREAM, group, id="0", mkstream=True)
                    except ResponseError as exc:
                        if "BUSYGROUP" not in str(exc):
                            raise
                    now = self.time.monotonic()
                    if now - last_maintenance >= self.MAINTENANCE_INTERVAL_SECONDS:
                        await self.log_consumer_lag(redis, group)
                        last_maintenance = self.time.monotonic()
                    choices = ("fresh", "due", "reclaim")
                    delivered = False
                    for index in range(3):
                        choice = choices[(source + index) % 3]
                        if choice == "fresh":
                            messages = await redis.xreadgroup(group, self.CONSUMER, {self.STREAM: ">"},
                                                               count=1, block=50)
                            if messages:
                                entry, fields = messages[0][1][0]
                                await self.process_entry(redis, group, entry, fields)
                                delivered = True
                        elif choice == "due":
                            delivered = await self._due_once(redis, group)
                        else:
                            delivered = await self.reclaim_stale(redis, group)
                        if delivered:
                            source = (source + index + 1) % 3
                            break
                    if not delivered:
                        await self.asyncio.sleep(0.1)
                except self.asyncio.CancelledError:
                    break
                except ResponseError as exc:
                    if "NOGROUP" not in str(exc):
                        logger.warning("Consumer Redis operation unavailable")
                        await self.asyncio.sleep(1)
                except QueueError:
                    logger.warning("Consumer queue operation unavailable")
                    await self.asyncio.sleep(1)
                except Exception:
                    logger.error("Consumer operation unavailable")
                    await self.asyncio.sleep(1)
        finally:
            await redis.aclose()
