# syntax=docker/dockerfile:1
FROM python:3.11-slim
ARG TARGETARCH

ENV HOME=/home/modelmesh PYTHONUNBUFFERED=1
WORKDIR /app
RUN useradd --create-home --uid 10001 modelmesh && chown modelmesh:modelmesh /app

COPY gateway/requirements.txt .
RUN --mount=type=cache,id=mm-pip-py311-${TARGETARCH},target=/root/.cache/pip \
    PIP_CACHE_DIR=/root/.cache/pip python -m pip install -r requirements.txt && PIP_CACHE_DIR=/root/.cache/pip python -m pip check

COPY inference.proto .
RUN python -m grpc_tools.protoc -I. --python_out=. --pyi_out=. --grpc_python_out=. inference.proto \
    && chown modelmesh:modelmesh inference_pb2.py inference_pb2.pyi inference_pb2_grpc.py

COPY --chown=modelmesh:modelmesh gateway/ .
COPY --chown=modelmesh:modelmesh queue_store.py /app/queue_store.py
COPY --chown=modelmesh:modelmesh upload_limits.py /app/upload_limits.py
USER modelmesh
CMD ["sh", "-c", "exec uvicorn main:app --host 0.0.0.0 --port 8000 --ws-max-size ${MAX_UPLOAD_BYTES:-10485760}"]
