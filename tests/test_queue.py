import json
import pytest
from job_queue import enqueue_job, get_job_status
from registry import ModelRecord
from queue_store import stream_key, DEADLINES, PAYLOAD_BYTES
from job_queue import request_identity

pytestmark = pytest.mark.asyncio(scope="session")


def model():
    return ModelRecord("model-id", "doc-ocr", "v1", "doc-ocr-worker", "http", "http://unused", "active")


async def test_request_fingerprint_has_unambiguous_fields_and_explicit_pin():
    base = request_identity('owner', 'key', 'doc-ocr', None, b'payload')
    assert base == request_identity('owner', 'key', 'doc-ocr', None, b'payload')
    assert 'owner' not in base[0] and 'key' not in base[0]
    for name, pin, payload in [('doc-ocr', 'v1', b'payload'), ('asr', None, b'payload'),
                               ('doc-ocr', None, b'payload\x00')]:
        assert request_identity('owner', 'key', name, pin, payload)[1] != base[1]
    assert request_identity('owner2', 'key', 'doc-ocr', None, b'payload')[0] != base[0]
    assert request_identity('a:b', 'c', 'doc-ocr', None, b'payload')[0] != request_identity('a', 'b:c', 'doc-ocr', None, b'payload')[0]


async def test_enqueue_job_atomically_stores_payload_and_linked_stream_entry(redis_client):
    job_id = await enqueue_job(redis_client, model(), b"payload", "key-id", "owner-id")
    assert await redis_client.get(f"payload:{job_id}") == b"payload"
    metadata = await redis_client.hgetall(f"job:{job_id}")
    assert metadata[b"owner"] == b"owner-id"
    assert await redis_client.pttl(f"job:{job_id}") == -1
    assert 0 < await redis_client.pttl(f"payload:{job_id}") <= 3600000
    assert await redis_client.zcard(DEADLINES) == 1
    assert int(await redis_client.get(PAYLOAD_BYTES)) == 7
    entries = await redis_client.xrange(stream_key("doc-ocr-worker"))
    assert len(entries) == 1
    entry_id, fields = entries[0]
    assert metadata[b"entry"] == entry_id
    assert b"payload" not in fields
    assert fields[b"job_id"].decode() == job_id
    assert fields[b"api_key_id"] == b"key-id"
    assert fields[b"model_name"] == b"doc-ocr" and fields[b"model_version"] == b"v1"
    assert json.loads(metadata[b"state"])["status"] == "queued"


async def test_job_status_is_visible_only_to_owner(redis_client):
    state = {"job_id": "job-1", "status": "success"}
    await redis_client.hset("job:job-1", mapping={"owner": "owner-id", "state": json.dumps(state), "phase": "terminal"})
    assert await get_job_status(redis_client, "job-1", "owner-id") == state


async def test_job_status_is_hidden_from_other_users(redis_client):
    await redis_client.hset("job:job-1", mapping={"owner": "owner-id", "state": json.dumps({"status": "success"}), "phase": "terminal"})
    assert await get_job_status(redis_client, "job-1", "another-user") is None
