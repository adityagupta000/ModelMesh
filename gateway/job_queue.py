"""Public queue helpers backed by the shared Redis lifecycle."""
import uuid
from typing import Optional
from redis.asyncio import Redis
from registry import ModelRecord
from queue_store import admit_job, read_job


async def enqueue_job(redis: Redis, model: ModelRecord, payload: bytes, api_key_id: str, owner_id: str) -> str:
    job_id = str(uuid.uuid4())
    await admit_job(redis, job_id, owner_id, model.worker_name, model.id, model.name, model.version, api_key_id, payload)
    return job_id


async def get_job_status(redis: Redis, job_id: str, owner_id: str) -> Optional[dict]:
    return await read_job(redis, job_id, owner_id)
