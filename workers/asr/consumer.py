"""Runnable adapter for the asr-worker shared consumer."""
import asyncio
import os

from inference import transcribe, _load_model
from shared.consumer import Consumer
from shared.metrics import log_metric

consumer = Consumer(os.getenv("WORKER_NAME", "asr-worker"), transcribe, log_metric, preload=_load_model)

if __name__ == "__main__":
    asyncio.run(consumer.consume_loop())
