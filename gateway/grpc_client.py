"""Scoped gRPC calls with controlled errors and whole-file payload bounds."""
import grpc
import json
import os
import asyncio
from contextlib import suppress
from fastapi import HTTPException
import inference_pb2
import inference_pb2_grpc

MAX_UPLOAD_BYTES = int(os.getenv('MAX_UPLOAD_BYTES', '10485760'))
MAX_MSG = MAX_UPLOAD_BYTES + 1048576
MAX_STREAM_CHUNKS = int(os.getenv('MAX_STREAM_CHUNKS', '64'))
CHANNEL_OPTIONS = [('grpc.max_send_message_length', MAX_MSG),
                   ('grpc.max_receive_message_length', MAX_MSG)]


def _rpc_error(error):
    status, detail = {
        grpc.StatusCode.INVALID_ARGUMENT: (400, 'Invalid input data'),
        grpc.StatusCode.RESOURCE_EXHAUSTED: (413, 'Input limit exceeded'),
        grpc.StatusCode.DEADLINE_EXCEEDED: (504, 'Inference timed out'),
        grpc.StatusCode.UNAVAILABLE: (503, 'Inference service unavailable'),
        grpc.StatusCode.CANCELLED: (503, 'Inference cancelled'),
    }.get(error.code(), (502, 'Inference failed'))
    return HTTPException(status, detail)


def _validate(payload):
    if not payload:
        raise HTTPException(400, 'Invalid input data')
    if len(payload) > MAX_UPLOAD_BYTES:
        raise HTTPException(413, 'File too large')


async def call_worker_grpc(endpoint: str, model_name: str, payload: bytes) -> dict:
    _validate(payload)
    try:
        async with grpc.aio.insecure_channel(endpoint, options=CHANNEL_OPTIONS) as channel:
            stub = inference_pb2_grpc.InferenceWorkerStub(channel)
            response = await stub.Predict(inference_pb2.InferenceRequest(
                payload=payload, model_name=model_name), timeout=30.0)
            result = json.loads(response.result_json)
            if not isinstance(result, dict):
                raise ValueError
            return result
    except grpc.RpcError as error:
        raise _rpc_error(error) from None
    except (ValueError, TypeError):
        raise HTTPException(502, 'Invalid worker response') from None


async def stream_worker_grpc(endpoint: str, model_name: str, chunks):
    async def requests():
        total = count = 0
        async for payload, sequence, final in chunks:
            _validate(payload)
            total += len(payload)
            count += 1
            if total > MAX_UPLOAD_BYTES or count > MAX_STREAM_CHUNKS:
                raise HTTPException(413, 'Stream limit exceeded')
            yield inference_pb2.InferenceChunk(chunk=payload, sequence=sequence, is_final=final)
            if final:
                return

    async with grpc.aio.insecure_channel(endpoint, options=CHANNEL_OPTIONS) as channel:
        stub = inference_pb2_grpc.InferenceWorkerStub(channel)
        call = stub.PredictStream(timeout=60.0)
        async def write():
            try:
                async for request in requests():
                    await call.write(request)
                await call.done_writing()
            except BaseException:
                call.cancel()
                raise

        writer = asyncio.create_task(write())
        try:
            async for result in call:
                if writer.done():
                    await writer
                yield {'text': result.partial_text, 'is_final': result.is_final,
                       'confidence': result.confidence}
                if result.is_final:
                    break
            await writer
        except grpc.RpcError as error:
            if writer.done() and not writer.cancelled():
                await writer
            raise _rpc_error(error) from None
        finally:
            call.cancel()
            writer.cancel()
            with suppress(asyncio.CancelledError):
                await writer
