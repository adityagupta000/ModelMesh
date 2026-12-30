# syntax=docker/dockerfile:1
FROM python:3.11-slim
ARG TARGETARCH

RUN --mount=type=cache,id=mm-apt-lists-${TARGETARCH},target=/var/lib/apt/lists,sharing=locked \
    --mount=type=cache,id=mm-apt-cache-${TARGETARCH},target=/var/cache/apt,sharing=locked \
    rm -f /etc/apt/apt.conf.d/docker-clean \
    && apt-get update && apt-get install -y --no-install-recommends ffmpeg

ENV HOME=/home/modelmesh XDG_CACHE_HOME=/home/modelmesh/.cache PYTHONUNBUFFERED=1
WORKDIR /app
RUN useradd --create-home --uid 10001 modelmesh \
    && mkdir -p /home/modelmesh/.cache/whisper \
    && chown -R modelmesh:modelmesh /app /home/modelmesh

RUN echo "setuptools<81" > /tmp/constraints.txt
ENV PIP_CONSTRAINT=/tmp/constraints.txt
RUN --mount=type=cache,id=mm-pip-py311-${TARGETARCH},target=/root/.cache/pip \
    PIP_CACHE_DIR=/root/.cache/pip python -m pip install --timeout=120 --retries=5 --upgrade pip "setuptools<81" wheel
RUN --mount=type=cache,id=mm-pip-py311-${TARGETARCH},target=/root/.cache/pip \
    PIP_CACHE_DIR=/root/.cache/pip python -m pip install --timeout=120 --retries=5 torch==2.16.0+cpu --index-url https://download.pytorch.org/whl/cpu

COPY workers/asr/requirements.txt .
RUN --mount=type=cache,id=mm-pip-py311-${TARGETARCH},target=/root/.cache/pip \
    PIP_CACHE_DIR=/root/.cache/pip python -m pip install --timeout=120 --retries=5 --no-build-isolation -r requirements.txt \
    && PIP_CACHE_DIR=/root/.cache/pip python -m pip check
RUN --mount=type=cache,id=mm-model-whisper-tiny-${TARGETARCH},target=/var/cache/modelmesh/whisper \
    XDG_CACHE_HOME=/var/cache/modelmesh python -c "import whisper; whisper.load_model('tiny')" \
    && install -o modelmesh -g modelmesh -m 644 /var/cache/modelmesh/whisper/tiny.pt /home/modelmesh/.cache/whisper/tiny.pt

COPY inference.proto .
RUN python -m grpc_tools.protoc -I. --python_out=. --pyi_out=. --grpc_python_out=. inference.proto \
    && chown modelmesh:modelmesh inference_pb2.py inference_pb2.pyi inference_pb2_grpc.py
COPY --chown=modelmesh:modelmesh workers/shared/ /app/shared/
COPY --chown=modelmesh:modelmesh workers/asr/ /app/
RUN chmod +x /app/entrypoint.sh
COPY --chown=modelmesh:modelmesh queue_store.py /app/queue_store.py
COPY --chown=modelmesh:modelmesh upload_limits.py /app/upload_limits.py
USER modelmesh
CMD ["./entrypoint.sh"]
