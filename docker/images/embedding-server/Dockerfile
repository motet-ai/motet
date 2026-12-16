# Motet embedding-server — torch/HF deps + thin runtime (Phase B).
#
# Local: docker build -f docker/images/embedding-server/Dockerfile -t ...
# EC2:   --target deps → embedding-server-deps:<lockhash>, then
#        --build-arg DEPS_IMAGE=... → embedding-server:latest

ARG DEPS_IMAGE=deps
# The Python base image; --build-arg PYTHON_IMAGE=... builds on another.
ARG PYTHON_IMAGE=python:3.14-slim

FROM ${PYTHON_IMAGE} AS deps

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DEBIAN_FRONTEND=noninteractive \
    HF_HOME=/opt/imf_hf_cache \
    TRANSFORMERS_CACHE=/opt/imf_hf_cache/transformers \
    SENTENCE_TRANSFORMERS_HOME=/opt/imf_hf_cache/sentence_transformers

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

COPY docker/locked/embedding.txt /app/docker/locked/embedding.txt
COPY motet-sdk/src/motet_sdk/bundle_build/python_bytecode.py /usr/local/share/motet/python_bytecode.py
# Linux torch is the CPU build from the PyTorch index (named in the locked file).
RUN pip install --no-cache-dir --require-hashes --no-deps -r /app/docker/locked/embedding.txt \
    && pip check \
    && python /usr/local/share/motet/python_bytecode.py compile

# Model preload lives in deps so Motet-only rebuilds do not re-download HF weights.
COPY docker/images/embedding-server/preload_hf_models.sh /tmp/preload_hf_models.sh
RUN bash /tmp/preload_hf_models.sh && rm /tmp/preload_hf_models.sh

FROM ${DEPS_IMAGE} AS runtime

COPY motet /app/motet
COPY config /app/config
COPY pyproject.toml /app/
# The runtime imports motet_sdk (shared ids and policy); the SDK's own deps are in the lock.
COPY motet-sdk /app/motet-sdk
RUN pip install --no-cache-dir --no-deps /app/motet-sdk \
    && python /usr/local/share/motet/python_bytecode.py compile /app/motet \
    && python /usr/local/share/motet/python_bytecode.py check --tree /app/motet motet.core.embedding.server

EXPOSE 8091

CMD ["python", "-m", "motet.core.embedding.server", "--host", "0.0.0.0", "--port", "8091"]
