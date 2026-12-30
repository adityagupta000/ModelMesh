"""Explicit isolated queue reliability experiment, using real Redis/consumer.

Inference is a deterministic stub. This is not a model throughput benchmark.
Evidence must be written outside the checkout; this command never flushes Redis.
"""
import argparse
import asyncio
from contextlib import suppress
from datetime import datetime, timezone
import hashlib
import json
import logging
from pathlib import Path
import subprocess
import sys
import time
from urllib.parse import urlsplit
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "workers"))
from redis.asyncio import Redis
from queue_store import (admit_job, QueueConfig, QueueFull, CapacityRisk, ServiceUnavailable,
                         UnknownOutcome, DEADLINES, PAYLOAD_BYTES, stream_key, group_name)
from shared.consumer import Consumer


def target_info(url, container):
    """Verify loopback endpoint and exact Docker ownership before any client."""
    try:
        parsed = urlsplit(url)
        valid = (parsed.scheme == "redis" and parsed.hostname in {"127.0.0.1", "localhost"}
                 and parsed.port is not None and 1024 <= parsed.port <= 65535
                 and parsed.port not in {6379, 16379} and parsed.path in {f"/{i}" for i in range(3, 16)}
                 and not parsed.username and not parsed.password and not parsed.query and not parsed.fragment
                 and "?" not in url and "#" not in url and not any(c.isspace() for c in url))
    except ValueError:
        valid = False
    if not valid:
        raise ValueError("refusing unsafe backlog Redis endpoint")
    result = subprocess.run(["docker", "inspect", container], capture_output=True, text=True, check=True)
    item = json.loads(result.stdout)[0]
    labels = item["Config"].get("Labels") or {}
    bindings = item["NetworkSettings"]["Ports"].get("6379/tcp")
    if (labels.get("modelmesh.phase") != "P04" or labels.get("modelmesh.purpose") != "queue-verification"
            or bindings != [{"HostIp": "127.0.0.1", "HostPort": str(parsed.port)}]
            or any(m["Type"] != "tmpfs" for m in item["Mounts"])):
        raise ValueError("refusing non-owned backlog Redis container")
    return item


async def stream_entries(redis, key):
    records, cursor = [], "-"
    while True:
        page = await redis.xrange(key, min=cursor, max="+", count=500)
        if not page:
            return records
        records.extend({"entry": entry.decode(), "job_id": fields[b"job_id"].decode()} for entry, fields in page)
        cursor = "(" + page[-1][0].decode()


async def verify(args):
    output = Path(args.output).expanduser().resolve()
    if output.is_relative_to(ROOT):
        raise ValueError("backlog evidence must be outside the checkout")
    if (output / "summary.json").exists():
        raise ValueError("refusing to overwrite previous backlog evidence")
    config = QueueConfig(args.capacity, args.deadline_seconds, args.memory_budget_bytes)
    if not 1 <= args.jobs <= 12000:
        raise ValueError("jobs must be between 1 and 12000")
    item = target_info(args.redis_url, args.redis_container)
    redis = Redis.from_url(args.redis_url, decode_responses=False)
    tasks = []
    try:
        server = await redis.info("server")
        if server["redis_version"].split(".")[0] != "7":
            raise ValueError("Redis 7 required")
        inside = subprocess.run(["docker", "exec", item["Id"], "redis-cli", "INFO", "server"],
                                capture_output=True, text=True, check=True).stdout
        if "run_id:" + server["run_id"] not in inside:
            raise ValueError("Redis endpoint identity mismatch")
        if await redis.dbsize() != 0:
            raise ValueError("backlog DB must be empty; existing data will not be deleted")
        output.mkdir(parents=True, exist_ok=True)
        fixture = bytes(range(64)) * 4
        (output / "payload.bin").write_bytes(fixture)
        before = await redis.info("memory")
        offered, accepted, rejections, unknown = [], [], [], []
        workers = ("doc-ocr-worker", "asr-worker")
        started = time.perf_counter()
        for number in range(args.jobs):
            job, worker = str(uuid.uuid4()), workers[number % 2]
            offered.append(job)
            try:
                await admit_job(redis, job, "backlog-owner", worker, "backlog-model", "doc-ocr" if number % 2 == 0 else "asr",
                                "v1", "backlog-key", fixture, config)
                accepted.append(job)
            except UnknownOutcome:
                unknown.append(job)
            except (QueueFull, CapacityRisk, ServiceUnavailable) as exc:
                rejections.append({"job_id": job, "type": type(exc).__name__, "cause": exc.cause})
            if (number + 1) % 2000 == 0:
                print("OFFERED", number + 1, "ACCEPTED", len(accepted), "REFUSED", len(rejections), flush=True)
        enqueue_seconds = time.perf_counter() - started
        streams = {worker: await stream_entries(redis, stream_key(worker)) for worker in workers}
        retained = {entry["job_id"] for values in streams.values() for entry in values}
        after_admission = await redis.info("memory")
        for name, value in (("offered-ids", offered), ("accepted-ids", accepted), ("rejections", rejections),
                            ("unknown-ids", unknown), ("retained-entries", streams)):
            (output / (name + ".json")).write_text(json.dumps(value), encoding="utf-8")
        key_usage = {"job_hashes": 0, "payload_keys": 0}
        for offset in range(0, len(accepted), 500):
            pipe = redis.pipeline(transaction=False)
            for job in accepted[offset:offset + 500]:
                pipe.memory_usage(f"job:{job}")
                pipe.memory_usage(f"payload:{job}")
            values = await pipe.execute()
            key_usage["job_hashes"] += sum(value or 0 for value in values[::2])
            key_usage["payload_keys"] += sum(value or 0 for value in values[1::2])
        key_usage["deadlines"] = await redis.memory_usage(DEADLINES) or 0
        key_usage["streams"] = sum([(await redis.memory_usage(stream_key(worker)) or 0) for worker in workers])
        key_usage["byte_counter"] = await redis.memory_usage(PAYLOAD_BYTES) or 0

        # No consumers exist on this Redis target until the entire cohort above
        # has been offered and the exact retained ID set has been captured.
        metrics = []
        def inference(payload):
            if payload != fixture:
                raise AssertionError("stub received a changed binary fixture")
            return {"text": "stub-success"}
        def metric(job, model_id, name, version, worker, status, elapsed):
            metrics.append((job, status))
        for worker in workers:
            consumer = Consumer(worker, inference, metric)
            consumer.REDIS_URL = args.redis_url
            tasks.append(asyncio.create_task(consumer.consume_loop()))
        consume_started = time.perf_counter()
        timed_out = False
        try:
            async with asyncio.timeout(args.timeout_seconds):
                while await redis.zcard(DEADLINES) or len(metrics) < len(accepted):
                    for task in tasks:
                        if task.done():
                            task.result()
                            raise RuntimeError("consumer exited before reconciliation")
                    await asyncio.sleep(0.05)
        except TimeoutError:
            timed_out = True
        finally:
            for task in tasks:
                task.cancel()
            for task in tasks:
                with suppress(asyncio.CancelledError):
                    await task
            tasks.clear()

        states = {}
        for offset in range(0, len(accepted), 500):
            page = accepted[offset:offset + 500]
            pipe = redis.pipeline(transaction=False)
            for job in page:
                pipe.hmget(f"job:{job}", "owner", "state", "phase")
            for job, values in zip(page, await pipe.execute()):
                owner, state, phase = values
                states[job] = {"owner_valid": owner == b"backlog-owner", "phase": phase.decode() if phase else None,
                               "state": json.loads(state) if state else None}
        terminal = {job for job, record in states.items() if record["phase"] == "terminal"}
        successes = {job for job, record in states.items() if record["state"] and record["state"].get("status") == "success"
                     and record["state"].get("result") == {"text": "stub-success"} and record["owner_valid"]}
        all_terminal_keys = {key.decode()[4:] async for key in redis.scan_iter("job:*")}
        leftovers = [key.decode() async for key in redis.scan_iter("payload:*")]
        pending = {worker: (await redis.xpending(stream_key(worker), group_name(worker)))["pending"] for worker in workers}
        remaining_streams = {worker: await redis.xlen(stream_key(worker)) for worker in workers}
        after = await redis.info("memory")
        summary = {"label": "queue-level reliability; real Redis and real consumer; deterministic STUB inference, no model throughput claim",
                   "offered": len(offered), "accepted": len(accepted), "explicit_rejections": len(rejections),
                   "unknown_outcomes": len(unknown), "retained_before_consuming": len(retained),
                   "retained_entry_count": sum(len(values) for values in streams.values()),
                   "missing_accepted_before": sorted(set(accepted) - retained), "unexpected_before": sorted(retained - set(accepted)),
                   "accepted_missing_terminal": sorted(set(accepted) - terminal), "unexpected_terminal": sorted(all_terminal_keys - set(accepted)),
                   "unresolved_accepted": len(set(accepted) - terminal), "unexpected_outcomes": len(set(accepted) - successes),
                   "pending": pending, "live_entries_after": remaining_streams, "leftover_payloads": len(leftovers),
                   "active_count_after": await redis.zcard(DEADLINES), "payload_bytes_after": int(await redis.get(PAYLOAD_BYTES) or 0),
                   "dlq_entries": await redis.xlen("inference_jobs_dlq"),
                   "available_job_capacity": config.max_active_jobs - await redis.zcard(DEADLINES),
                   "metric_jobs": len({job for job, status in metrics}), "metrics": len(metrics), "timed_out": timed_out,
                   "redis_version": server["redis_version"], "redis_run_id": server["run_id"], "database": int(urlsplit(args.redis_url).path[1:]), "container_id": item["Id"],
                   "image_id": item["Image"], "config": config.__dict__, "payload_bytes": len(fixture),
                   "payload_sha256": hashlib.sha256(fixture).hexdigest(),
                   "memory": {"before": before["used_memory"], "after_admission": after_admission["used_memory"],
                              "after_completion": after["used_memory"], "peak": after["used_memory_peak"],
                              "maxmemory": after["maxmemory"], "policy": after["maxmemory_policy"]},
                   "enqueue_seconds": round(enqueue_seconds, 2), "consume_and_reconcile_seconds": round(time.perf_counter() - consume_started, 2),
                   "clock": "perf_counter elapsed; Redis TIME absolute deadlines"}
        summary["key_memory_usage_before_consuming"] = key_usage
        summary["estimated_key_overhead_per_accepted_job"] = round(
            (sum(key_usage.values()) - len(accepted) * len(fixture)) / len(accepted), 2) if accepted else 0
        summary["memory_scope"] = "INFO memory is server-wide, including other preserved evidence databases; MEMORY USAGE sums refer to this database and are estimates, not allocator totals"
        summary["source_sha256"] = {name: hashlib.sha256((ROOT / name).read_bytes()).hexdigest()
                                     for name in ("queue_store.py", "workers/shared/consumer.py", "scripts/verify_backlog.py")}
        summary["git_head"] = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
        summary["container_memory_limit"] = item["HostConfig"]["Memory"]
        summary["stream_node_config"] = await redis.config_get("stream-node-max-*")
        (output / "terminal-states.json").write_text(json.dumps(states), encoding="utf-8")
        (output / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
        if args.sanitized_output:
            public = {key: summary[key] for key in (
                "label", "offered", "accepted", "explicit_rejections", "unknown_outcomes",
                "retained_before_consuming", "retained_entry_count", "unresolved_accepted",
                "unexpected_outcomes", "pending", "live_entries_after", "leftover_payloads",
                "active_count_after", "payload_bytes_after", "dlq_entries", "available_job_capacity",
                "metric_jobs", "metrics", "timed_out", "redis_version", "payload_bytes", "payload_sha256",
                "enqueue_seconds", "consume_and_reconcile_seconds", "clock", "source_sha256", "git_head")}
            public["set_difference_counts"] = {key: len(summary[key]) for key in (
                "missing_accepted_before", "unexpected_before", "accepted_missing_terminal", "unexpected_terminal")}
            public["measurement"] = {"utc": datetime.now(timezone.utc).isoformat(),
                                     "synthetic_inference": True, "units": "seconds and counts",
                                     "successful_terminal_count": len(successes)}
            with Path(args.sanitized_output).open('x', encoding='utf-8') as stream:
                json.dump(public, stream, indent=2)
                stream.write('\n')
        print(json.dumps(summary, indent=2), flush=True)
        expected = min(args.jobs, args.capacity)
        valid = (len(accepted) == expected and len(rejections) == args.jobs - expected and not unknown and not timed_out
                 and all(r["type"] == "QueueFull" and r["cause"] == "active_count" for r in rejections)
                 and retained == set(accepted) == terminal == successes == all_terminal_keys
                 and summary["retained_entry_count"] == len(accepted) and summary["dlq_entries"] == 0
                 and not leftovers and not any(pending.values()) and not any(remaining_streams.values())
                 and summary["active_count_after"] == summary["payload_bytes_after"] == 0
                 and summary["available_job_capacity"] == args.capacity and len(metrics) == len(accepted)
                 and {job for job, status in metrics} == set(accepted) and all(status == "success" for job, status in metrics))
        if not valid:
            raise RuntimeError("backlog reconciliation failed; sanitized evidence retained")
        print("BACKLOG VERIFICATION PASSED", flush=True)
    finally:
        for task in tasks:
            task.cancel()
        for task in tasks:
            with suppress(asyncio.CancelledError):
                await task
        await redis.aclose()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--jobs", type=int, default=12000)
    parser.add_argument("--capacity", type=int, default=10000)
    parser.add_argument("--deadline-seconds", type=int, default=3600)
    parser.add_argument("--memory-budget-bytes", type=int)
    parser.add_argument("--timeout-seconds", type=int, default=600)
    parser.add_argument("--redis-url", required=True)
    parser.add_argument("--redis-container", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--sanitized-output", help="new aggregate JSON file without IDs, hosts or personal paths")
    logging.getLogger("shared.consumer").setLevel(logging.WARNING)
    asyncio.run(verify(parser.parse_args()))


if __name__ == "__main__":
    main()
