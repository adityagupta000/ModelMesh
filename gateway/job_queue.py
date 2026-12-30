"""Public queue helpers backed by the shared Redis lifecycle."""
import uuid
import hashlib
import json
from typing import Optional
from redis.asyncio import Redis
from registry import ModelRecord
from queue_store import admit_job, read_job, lookup_idempotency


def request_identity(owner, key, model_name, requested_version, payload):
    scope = json.dumps([str(owner), key], separators=(',', ':'), ensure_ascii=True)
    binding = 'inference:idempotency:' + hashlib.sha256(scope.encode()).hexdigest()
    canonical = json.dumps([model_name, requested_version, hashlib.sha256(payload).hexdigest()],
                           separators=(',', ':'), ensure_ascii=True)
    return binding, hashlib.sha256(canonical.encode()).hexdigest()


async def replay_job(redis, identity):
    return await lookup_idempotency(redis, *identity)


async def enqueue_idempotent(redis, model, payload, api_key_id, owner_id, identity):
    job = str(uuid.uuid4())
    response = {'job_id': job, 'status': 'queued', 'model': model.name, 'version': model.version}
    return await admit_job(redis, job, owner_id, model.worker_name, model.id, model.name, model.version,
                           api_key_id, payload, binding_key=identity[0], fingerprint=identity[1], response=response)


async def enqueue_job(redis: Redis, model: ModelRecord, payload: bytes, api_key_id: str, owner_id: str) -> str:
    job_id = str(uuid.uuid4())
    await admit_job(redis, job_id, owner_id, model.worker_name, model.id, model.name, model.version, api_key_id, payload)
    return job_id


async def get_job_status(redis: Redis, job_id: str, owner_id: str) -> Optional[dict]:
    return await read_job(redis, job_id, owner_id)
