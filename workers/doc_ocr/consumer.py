"""Runnable adapter for the doc-ocr-worker shared consumer."""
import asyncio
import os

from inference import extract_text
from shared.consumer import Consumer
from shared.metrics import log_metric

consumer = Consumer(os.getenv("WORKER_NAME", "doc-ocr-worker"), extract_text, log_metric)

if __name__ == "__main__":
    asyncio.run(consumer.consume_loop())
