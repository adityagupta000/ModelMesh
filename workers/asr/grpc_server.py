import grpc
import json
import time
import logging
import os
import threading
from concurrent import futures
import inference_pb2
import inference_pb2_grpc
from inference import transcribe, _load_model

logger = logging.getLogger(__name__)
MAX_UPLOAD_BYTES = int(os.getenv('MAX_UPLOAD_BYTES', '10485760'))
MAX_MSG = MAX_UPLOAD_BYTES + 1048576
MAX_STREAM_CHUNKS = int(os.getenv('MAX_STREAM_CHUNKS', '64'))
GRPC_MAX_WORKERS = int(os.getenv('GRPC_MAX_WORKERS', '10'))
_model_slot = threading.Lock()


def _infer(payload, context):
    if not payload:
        context.abort(grpc.StatusCode.INVALID_ARGUMENT, 'Invalid input data')
    if len(payload) > MAX_UPLOAD_BYTES:
        context.abort(grpc.StatusCode.RESOURCE_EXHAUSTED, 'File too large')
    # Waiting handlers must honor cancellation/deadline before model execution.
    while not _model_slot.acquire(timeout=0.05):
        if not context.is_active():
            context.abort(grpc.StatusCode.CANCELLED, 'Request cancelled')
    try:
        if not context.is_active():
            context.abort(grpc.StatusCode.CANCELLED, 'Request cancelled')
        try:
            return transcribe(payload)
        except ValueError:
            context.abort(grpc.StatusCode.INVALID_ARGUMENT, 'Invalid input data')
        except Exception:
            logger.warning('Inference failed')
            context.abort(grpc.StatusCode.INTERNAL, 'Inference failed')
    finally:
        _model_slot.release()


class InferenceWorkerServicer(inference_pb2_grpc.InferenceWorkerServicer):
    def Predict(self, request, context):
        start = time.perf_counter()
        result = _infer(request.payload, context)
        return inference_pb2.InferenceResponse(
            result_json=json.dumps(result),
            latency_ms=(time.perf_counter() - start) * 1000,
        )

    def PredictStream(self, request_iterator, context):
        """Independent complete audio files per chunk, not incremental audio."""
        total = 0
        count = 0
        for message in request_iterator:
            count += 1
            total += len(message.chunk)
            if total > MAX_UPLOAD_BYTES or count > MAX_STREAM_CHUNKS:
                context.abort(grpc.StatusCode.RESOURCE_EXHAUSTED, 'Stream limit exceeded')
            result = _infer(message.chunk, context)
            yield inference_pb2.InferenceResult(
                partial_text=result['text'], is_final=message.is_final, confidence=0.0,
            )
            if message.is_final:
                return
        context.abort(grpc.StatusCode.INVALID_ARGUMENT, 'Missing final input')


def serve(port=50051):
    """Start the gRPC server."""
    _load_model()
    server = grpc.server(
        futures.ThreadPoolExecutor(max_workers=GRPC_MAX_WORKERS),
        options=[
            ("grpc.max_send_message_length", MAX_MSG),
            ("grpc.max_receive_message_length", MAX_MSG),
        ],
    )
    inference_pb2_grpc.add_InferenceWorkerServicer_to_server(
        InferenceWorkerServicer(), server
    )
    server.add_insecure_port(f"[::]:{port}")
    server.start()
    logger.info(f"gRPC server started on port {port}")
    server.wait_for_termination()


if __name__ == "__main__":
    serve()
