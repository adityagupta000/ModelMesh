"""Shared Redis consumer; P03 preserves the existing queue order and constants."""
import asyncio
import json
import logging
import os
import time
from redis.asyncio import Redis

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


class PermanentError(Exception):
    """Input that retrying cannot fix."""


class Consumer:
    PermanentError = PermanentError

    def __init__(self, worker_name, inference, metric_writer, preload=None):
        self.WORKER_NAME = worker_name
        self.CONSUMER = f"{worker_name}-{os.getenv('HOSTNAME', '1')}"
        self.RECLAIM_IDLE_MS = int(os.getenv("RECLAIM_IDLE_MS", "300000"))
        self.REDIS_URL = os.getenv("REDIS_URL", "redis://redis:6379")
        self.MAX_RETRIES = 3
        self.RETRY_DELAY_BASE = 2
        self.STREAM_MAXLEN = int(os.getenv("STREAM_MAXLEN", "10000"))
        self.MAINTENANCE_INTERVAL_SECONDS = 30.0
        self.infer = inference
        self.log_metric = metric_writer
        self.preload = preload
        self.asyncio = asyncio
        self.time = time
        self.Redis = Redis

    async def update_job_status(self, redis: Redis, job_id: str, status: str, result: dict=None, error: str=None):
        data = {'job_id': job_id, 'status': status}
        if result:
            data['result'] = result
        if error:
            data['error'] = error
        if status in ('success', 'failed'):
            await redis.setex(f'result:{job_id}', 7200, json.dumps(data))
            await redis.delete(f'job:{job_id}:status')
        else:
            await redis.setex(f'job:{job_id}:status', 3600, json.dumps(data))

    def decode_fields(self, fields):
        decoded = {}
        for key, value in fields.items():
            k = key.decode() if isinstance(key, bytes) else key
            if k == 'payload':
                decoded[k] = value
            elif isinstance(value, bytes):
                decoded[k] = value.decode()
            else:
                decoded[k] = value
        return decoded

    async def handle_job(self, redis: Redis, job_data: dict) -> tuple[Exception | None, int]:
        start = self.time.monotonic()
        job_id = job_data['job_id']
        try:
            logger.info(f'Processing job {job_id}')
            await self.update_job_status(redis, job_id, 'processing')
            payload = job_data.get('payload') or await redis.get(f'payload:{job_id}')
            if payload is None:
                return (PermanentError('payload expired'), int((self.time.monotonic() - start) * 1000))
            inference_start = self.time.monotonic()
            result = self.infer(payload)
            elapsed_ms = int((self.time.monotonic() - inference_start) * 1000)
            await self.update_job_status(redis, job_id, 'success', result=result)
            logger.info(f'Job {job_id} completed successfully ({elapsed_ms}ms)')
            return (None, int((self.time.monotonic() - start) * 1000))
        except PermanentError as exc:
            return (exc, int((self.time.monotonic() - start) * 1000))
        except ValueError as exc:
            permanent = PermanentError(str(exc))
            return (permanent, int((self.time.monotonic() - start) * 1000))
        except Exception as exc:
            return (exc, int((self.time.monotonic() - start) * 1000))

    async def fail_permanently(self, redis, job_data, entry_id, group, error, elapsed_ms):
        job_id = job_data['job_id']
        logger.error(f'Job {job_id} permanently failed: {error}')
        await self.update_job_status(redis, job_id, 'failed', error=str(error))
        await redis.xadd('inference_jobs_dlq', {'job_id': job_id, 'reason': str(error), 'elapsed_ms': str(elapsed_ms)}, maxlen=1000, approximate=True)
        await self.asyncio.to_thread(self.log_metric, job_id, job_data.get('model_id', ''), job_data.get('model_name', ''), job_data.get('model_version', ''), self.WORKER_NAME, 'error', elapsed_ms)
        await redis.xack('inference_jobs', group, entry_id)

    async def handle_failure(self, redis, job_data, entry_id, group, error, elapsed_ms):
        job_id = job_data['job_id']
        retry_count = int(job_data.get('retry_count', 0))
        if retry_count < self.MAX_RETRIES:
            retry_count += 1
            delay = self.RETRY_DELAY_BASE ** retry_count
            logger.warning(f'Job {job_id} retry {retry_count}/{self.MAX_RETRIES} after {delay}s')
            await self.asyncio.sleep(delay)
            job_data['retry_count'] = str(retry_count)
            await redis.xadd('inference_jobs', job_data, maxlen=self.STREAM_MAXLEN, approximate=True)
            await redis.xack('inference_jobs', group, entry_id)
        else:
            logger.error(f'Job {job_id} exceeded max retries, moving to DLQ')
            await self.update_job_status(redis, job_id, 'failed', error=str(error))
            await redis.xadd('inference_jobs_dlq', {'job_id': job_id, 'reason': str(error), 'elapsed_ms': str(elapsed_ms)}, maxlen=1000, approximate=True)
            await self.asyncio.to_thread(self.log_metric, job_id, job_data.get('model_id', ''), job_data.get('model_name', ''), job_data.get('model_version', ''), self.WORKER_NAME, 'error', elapsed_ms)
            await redis.xack('inference_jobs', group, entry_id)

    async def process_entry(self, redis, group, entry_id, fields):
        job_data = self.decode_fields(fields)
        if job_data.get('worker_name') != self.WORKER_NAME:
            await redis.xack('inference_jobs', group, entry_id)
            return
        error, elapsed_ms = await self.handle_job(redis, job_data)
        if error is None:
            await self.asyncio.to_thread(self.log_metric, job_data['job_id'], job_data.get('model_id', ''), job_data.get('model_name', ''), job_data.get('model_version', ''), self.WORKER_NAME, 'success', elapsed_ms)
            await redis.xack('inference_jobs', group, entry_id)
        elif isinstance(error, PermanentError):
            await self.fail_permanently(redis, job_data, entry_id, group, error, elapsed_ms)
        else:
            await self.handle_failure(redis, job_data, entry_id, group, error, elapsed_ms)

    async def log_consumer_lag(self, redis, group):
        try:
            stream_length = await redis.xlen('inference_jobs')
            pending_info = await redis.xpending('inference_jobs', group)
            if pending_info:
                pending_count = pending_info['pending']
                logger.info(f'[{self.WORKER_NAME}] Stream length: {stream_length}, Pending: {pending_count}')
                if stream_length > self.STREAM_MAXLEN * 0.8:
                    logger.warning(f'[{self.WORKER_NAME}] Stream length {stream_length} exceeds 80% of limit {self.STREAM_MAXLEN}')
        except Exception as exc:
            logger.debug(f'Could not fetch lag metrics: {exc}')

    async def reclaim_stale(self, redis, group):
        next_id = '0-0'
        for _ in range(100):
            res = await redis.xautoclaim('inference_jobs', group, self.CONSUMER, self.RECLAIM_IDLE_MS, start_id=next_id, count=10)
            next_id = res[0]
            entries = res[1]
            if len(res) > 2 and res[2]:
                await redis.xack('inference_jobs', group, *res[2])
            for entry_id, fields in entries:
                await self.process_entry(redis, group, entry_id, fields)
            if next_id in (b'0-0', '0-0'):
                break

    async def consume_loop(self):
        if self.preload:
            self.preload()
        redis = self.Redis.from_url(self.REDIS_URL, decode_responses=False)
        group = f'{self.WORKER_NAME}_group'
        try:
            try:
                await redis.xgroup_create('inference_jobs', group, id='0', mkstream=True)
                logger.info(f'Created consumer group: {group}')
            except Exception:
                logger.info(f'Consumer group {group} already exists')
            logger.info(f'Starting consumer loop for {self.WORKER_NAME}')
            await self.reclaim_stale(redis, group)
            last_maintenance = self.time.monotonic()
            while True:
                try:
                    messages = await redis.xreadgroup(group, self.CONSUMER, {'inference_jobs': '>'}, count=1, block=5000)
                    now = self.time.monotonic()
                    if now - last_maintenance >= self.MAINTENANCE_INTERVAL_SECONDS:
                        await self.log_consumer_lag(redis, group)
                        await self.reclaim_stale(redis, group)
                        last_maintenance = self.time.monotonic()
                    if not messages:
                        continue
                    for _, entries in messages:
                        for entry_id, fields in entries:
                            await self.process_entry(redis, group, entry_id, fields)
                except self.asyncio.CancelledError:
                    logger.info('Consumer loop cancelled')
                    break
                except Exception as exc:
                    logger.error(f'Error in consumer loop: {exc}')
                    await self.asyncio.sleep(1)
        finally:
            await redis.close()
