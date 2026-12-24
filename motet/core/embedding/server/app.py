"""
Motet - Embedding Server Application

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-18

Description:
    FastAPI application for the sibling embedding server. It exposes text
    embedding endpoints (``/embed/text``, ``/embed/text/batch``) plus
    ``/model_info`` and ``/models``, backed by the in-process
    sentence-transformers implementation.

Dependencies:
    - FastAPI for HTTP request handling
    - motet.core.embedding.backends for the in-process text backend
    - motet.core.config for default embedding settings
    - structlog for structured logs

Usage:
    uvicorn motet.core.embedding.server.app:app --host 0.0.0.0 --port 8091

Notes:
    - The server loads the configured text model and runs one embedding at
      startup, before it accepts requests, so the first caller after a restart
      does not pay the model load. ``/healthz`` answers only once that is done.
    - ``/healthz`` includes ``motet_version`` for stack version inspection, and
      ``machine`` and ``text_backbone`` (``int8-x86``, ``int8-qnnpack`` or
      ``float32``): what this process embeds with. A search-quality
      measurement is comparable only with one taken on the same pair.
    - A single-text request encodes on ``MOTET_EMBEDDING_SERVER_TEXT_THREADS``
      torch threads (default 1) and a batch request on
      ``MOTET_EMBEDDING_SERVER_BATCH_THREADS`` (default 4), each set on the
      request's own thread before it encodes. On a seat host one short text
      takes about as long on one thread as on every core (53 ms against 43 ms
      for a query, 168 against 163 for a summary) and costs 7 to 16 times
      less processor time; a batch of four runs faster on 4 threads than on
      24 (230 ms against 289) at a third of the processor time.
    - At most ``MOTET_EMBEDDING_SERVER_MAX_CONCURRENT_BATCHES`` batch requests
      (default 1) encode at once; the rest wait their turn, so the batch
      threads and the encode memory are held once. Single-text requests
      (questions) do not wait behind them.
    - A batch encode runs in forward passes of at most
      ``MOTET_EMBEDDING_SERVER_MAX_BATCH_TOKENS`` padded tokens (default 8192;
      a request of 2,000-character chunks is one pass), so a request of long texts
      costs no more memory at its peak than one text at the model's full
      window.
"""

from __future__ import annotations

import platform
import threading
import time
from contextlib import asynccontextmanager
from functools import lru_cache
from typing import AsyncIterator, Optional

import structlog
from fastapi import FastAPI

from motet.core.utils.env import env_int

from motet._version import get_version
from motet.core.config import get_config
from motet.core.embedding.backends import DEFAULT_MAX_BATCH_TOKENS, InProcessEmbeddingService

from .models import (
    HealthResponse,
    ModelInfoResponse,
    ModelsResponse,
    TextBatchEmbedRequest,
    TextBatchEmbedResponse,
    TextEmbedRequest,
    TextEmbedResponse,
)

logger = structlog.get_logger(__name__)

#: Torch threads a single-text encode and a batch encode run on (see Notes).
DEFAULT_SERVER_TEXT_THREADS = 1
DEFAULT_SERVER_BATCH_THREADS = 4


@lru_cache(maxsize=1)
def get_embedding_backend() -> InProcessEmbeddingService:
    """Create and cache the server-local text embedding backend."""

    cfg = get_config()
    default_model = cfg.embedding_model
    # The model's text backbone runs int8 (dynamic quantisation); its image and audio encoders stay float32.
    backend = InProcessEmbeddingService(
        default_model=default_model,
        int8_text_backbone=default_model,
        max_batch_tokens=env_int("MOTET_EMBEDDING_SERVER_MAX_BATCH_TOKENS", DEFAULT_MAX_BATCH_TOKENS),
        text_threads=env_int("MOTET_EMBEDDING_SERVER_TEXT_THREADS", DEFAULT_SERVER_TEXT_THREADS),
        batch_threads=env_int("MOTET_EMBEDDING_SERVER_BATCH_THREADS", DEFAULT_SERVER_BATCH_THREADS),
    )
    # Load the model and run it once: get_embedding_dimension() answers known
    # models from a table without loading anything.
    started = time.perf_counter()
    backend.embed("ready")
    logger.info("embedding_server_backend_ready", model=default_model,
                load_seconds=round(time.perf_counter() - started, 2))
    return backend


@asynccontextmanager
async def _lifespan(_app: FastAPI) -> AsyncIterator[None]:
    get_embedding_backend()
    yield


# Batch encodes that may run at once (see Notes). A plain threading semaphore: this is the embedding server's
# FastAPI process, not a worker, and its image does not carry motet.core.workers' dependencies.
_BATCH_SLOTS = threading.BoundedSemaphore(max(1, env_int("MOTET_EMBEDDING_SERVER_MAX_CONCURRENT_BATCHES", 1)))

app = FastAPI(title="Motet Embedding Server", version=get_version(), lifespan=_lifespan)


@app.get("/healthz", response_model=HealthResponse)
def healthz() -> HealthResponse:
    """Return readiness for the text embedding backend."""

    backend = get_embedding_backend()
    return HealthResponse(
        ready=True,
        model=backend.default_model,
        dimension=backend.get_embedding_dimension(),
        motet_version=get_version(),
        machine=platform.machine().lower(),
        text_backbone=backend.text_backbone(),
    )


@app.get("/model_info", response_model=ModelInfoResponse)
def model_info(model: Optional[str] = None) -> ModelInfoResponse:
    """Return metadata for an embedding model."""

    backend = get_embedding_backend()
    model_name = model or backend.default_model
    return ModelInfoResponse(
        model=model_name,
        dimension=backend.get_embedding_dimension(model=model_name),
        modality="text",
    )


@app.get("/models", response_model=ModelsResponse)
def models() -> ModelsResponse:
    """Return models served by this embedding server instance."""

    backend = get_embedding_backend()
    default_info = model_info(model=backend.default_model)
    return ModelsResponse(models=[default_info], default_model=backend.default_model)


@app.post("/embed/text", response_model=TextEmbedResponse)
def embed_text(request: TextEmbedRequest) -> TextEmbedResponse:
    """Generate an embedding for one text string."""

    backend = get_embedding_backend()
    model_name = request.model or backend.default_model
    embedding = backend.embed(request.text, model=model_name, kind=request.kind)
    return TextEmbedResponse(
        embedding=embedding,
        model=model_name,
        dimension=len(embedding),
    )


@app.post("/embed/text/batch", response_model=TextBatchEmbedResponse)
def embed_text_batch(request: TextBatchEmbedRequest) -> TextBatchEmbedResponse:
    """Generate embeddings for multiple text strings."""

    backend = get_embedding_backend()
    model_name = request.model or backend.default_model
    with _BATCH_SLOTS:
        embeddings = backend.embed_batch(request.texts, model=model_name, kind=request.kind)
    dimension = len(embeddings[0]) if embeddings else backend.get_embedding_dimension(model=model_name)
    return TextBatchEmbedResponse(
        embeddings=embeddings,
        model=model_name,
        count=len(embeddings),
        dimension=dimension,
    )
