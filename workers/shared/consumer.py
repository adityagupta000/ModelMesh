"""Serial Redis consumer with one pending entry through ordinary retries."""
import asyncio
import logging
import os
import time
import uuid
from redis.asyncio import Redis
from queue_store import begin_job, finish_job, group_name, stream_key, DEADLINES

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


class Consumer:
    def __init__(self, worker_name, inference, metric_writer, preload=None):
        self.WORKER_NAME = worker_name
        self.CONSUMER = f"{worker_name}-{os.getenv('HOSTNAME', '1')}"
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

    async def process_entry(self, redis, group, entry_id, fields):
        job = self.decode_fields(fields)
        if job.get("worker_name") != self.WORKER_NAME or group != group_name(self.WORKER_NAME):
            return  # never acknowledge work owned by another stream/group
        job_id, attempt = job["job_id"], str(uuid.uuid4())
        for retry in range(self.MAX_RETRIES + 1):
            started = self.time.monotonic()
            active = await begin_job(redis, job_id, self.WORKER_NAME, entry_id, self.CONSUMER, attempt)
            if active is None:
                return
            result, error_code, message = None, "", ""
            if active["payload"] is None:
                error_code = "payload_expired"
            else:
                try:
                    result = self.infer(active["payload"])
                except ValueError as exc:
                    error_code, message = "invalid_input", str(exc)
                except Exception:
                    if retry < self.MAX_RETRIES:
                        logger.warning("Job %s retry %s/%s", job_id, retry + 1, self.MAX_RETRIES)
                        await self.asyncio.sleep(self.RETRY_DELAY_BASE ** (retry + 1))
                        continue
                    error_code = "retry_exhausted"
            elapsed = int((self.time.monotonic() - started) * 1000)
            won, state = await finish_job(redis, job_id, self.WORKER_NAME, entry_id, self.CONSUMER, attempt,
                                         result=result, error_code=error_code, message=message)
            if won:
                # Telemetry cannot undo a committed outcome or hold capacity.
                try:
                    await self.asyncio.to_thread(self.log_metric, job_id, active["model_id"], active["model_name"],
                                                 active["model_version"], self.WORKER_NAME,
                                                 "success" if state["status"] == "success" else "error", elapsed)
                except Exception:
                    logger.warning("Job %s metric unavailable", job_id)
            return

    async def log_consumer_lag(self, redis, group):
        try:
            active = await redis.zcard(DEADLINES)
            pending = await redis.xpending(self.STREAM, group)
            logger.info("[%s] Active jobs across workers: %s, Pending: %s", self.WORKER_NAME, active, pending["pending"])
        except Exception:
            logger.debug("Consumer lag metrics unavailable")

    async def reclaim_stale(self, redis, group):
        next_id = "0-0"
        for _ in range(100):
            response = await redis.xautoclaim(self.STREAM, group, self.CONSUMER, self.RECLAIM_IDLE_MS,
                                              start_id=next_id, count=10)
            next_id, entries = response[0], response[1]
            if len(response) > 2 and response[2]:
                await redis.xack(self.STREAM, group, *response[2])
            for entry_id, fields in entries:
                await self.process_entry(redis, group, entry_id, fields)
            if next_id in (b"0-0", "0-0"):
                break

    async def consume_loop(self):
        if self.preload:
            self.preload()
        redis = self.Redis.from_url(self.REDIS_URL, decode_responses=False)
        group = group_name(self.WORKER_NAME)
        try:
            try:
                await redis.xgroup_create(self.STREAM, group, id="0", mkstream=True)
            except Exception:
                logger.info("Consumer group creation unavailable or group already exists")
            await self.reclaim_stale(redis, group)
            last_maintenance = self.time.monotonic()
            while True:
                try:
                    messages = await redis.xreadgroup(group, self.CONSUMER, {self.STREAM: ">"}, count=1, block=5000)
                    now = self.time.monotonic()
                    if now - last_maintenance >= self.MAINTENANCE_INTERVAL_SECONDS:
                        await self.log_consumer_lag(redis, group)
                        await self.reclaim_stale(redis, group)
                        last_maintenance = self.time.monotonic()
                    for _, entries in messages:
                        for entry_id, fields in entries:
                            await self.process_entry(redis, group, entry_id, fields)
                except self.asyncio.CancelledError:
                    break
                except Exception:
                    logger.error("Consumer operation unavailable")
                    await self.asyncio.sleep(1)
        finally:
            await redis.aclose()
