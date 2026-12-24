"""
Motet - Embedding Backends

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-18

Description:
    Local embedding backend implementations for the Motet runtime: a
    synchronous SentenceTransformer text backend that the sibling embedding
    server runs (and the in-process topology uses directly), with the memory
    bounds that keep one encode's peak to a known size.

Dependencies:
    - sentence-transformers for in-process text embedding generation
    - torch for the float32 load, the int8 text backbone and its quantized engine
    - motet.core.utils.async_helpers: run_blocking_io so encode does not stall a portal
    - structlog for structured backend lifecycle and error logging

Usage:
    from motet.core.embedding.backends import InProcessEmbeddingService

    backend = InProcessEmbeddingService(max_batch_tokens=8192)
    vector = backend.embed("hello")
    vectors = backend.embed_batch(["chunk one", "chunk two"], kind="document")

Notes:
    - This module intentionally keeps the in-process implementation separate
      from the facade and HTTP client so future multimodal backends can be added
      without expanding the worker-facing service class.
    - ``KNOWN_MODEL_DIMENSIONS`` lets any backend report the dimension of a
      shipped model without loading it or making a network call.
    - ``KNOWN_MODEL_CONTEXT_TOKENS`` caps a shipped model's input at its
      context window (EmbeddingGemma 2 ships with no cap): a longer text is
      truncated to the window and the truncation is logged.
    - ``embed_batch`` runs its texts in forward passes of at most
      ``max_batch_tokens`` padded tokens, longest first, so one encode's peak
      memory depends on the budget and not on how many long texts a request
      holds.
    - ``text_backbone`` says how a loaded model's text backbone computes:
      ``float32``, or ``int8-<engine>`` for the quantized engine it was
      packed for (``int8-x86`` on an x86 CPU, ``int8-qnnpack`` on ARM). The
      engines' integer arithmetic differs, so the same text gets slightly
      different vectors on each, and a search can rank its results in a
      different order.
    - ``text_threads`` and ``batch_threads`` set the torch threads an
      ``embed`` and an ``embed_batch`` run on (``use_encode_threads``), on
      the calling thread only: torch's OpenMP thread count belongs to the
      thread that sets it. Left ``None`` (the in-process topology), torch
      uses every physical core; the embedding server passes its settings.
    - On an ARM CPU the int8 text backbone runs on the ``qnnpack`` quantized
      engine. Torch's default engine there keeps a copy of every dynamic
      quantized linear's working buffers for each input shape it has seen,
      about 1 GB per new 4-text shape, and never frees them, so a server
      embedding chunks of varied length grows until the host runs out.
"""

from __future__ import annotations

import platform
from typing import Literal, Any, List, Optional, Protocol, Sequence

import structlog

from motet.core.utils.async_helpers import run_blocking_io

logger = structlog.get_logger(__name__)

DEFAULT_EMBEDDING_MODEL = "google/embeddinggemma-2"

# Embedding dimensions for the models the stack ships with. The dimension is
# a fixed property of the model architecture, so backends answer
# ``get_embedding_dimension`` from this table without a network round trip
# (HTTP client) or a model load (in-process backend). Unknown models fall
# back to asking the backend and the answer is memoized.
KNOWN_MODEL_DIMENSIONS: dict[str, int] = {
    "sentence-transformers/all-MiniLM-L12-v2": 384,
    "sentence-transformers/all-MiniLM-L6-v2": 384,
    "google/embeddinggemma-2": 768,
}

# Input caps in tokens for shipped models whose tokenizer names none (EmbeddingGemma 2 reports an unbounded
# length). The cap is the model's trained context window; a longer text is cut to it.
KNOWN_MODEL_CONTEXT_TOKENS: dict[str, int] = {
    "google/embeddinggemma-2": 8192,
}

#: Padded tokens one forward pass may hold (texts x the longest text's tokens). A request of 2,000-character
#: chunks fits in one pass; a single text at EmbeddingGemma 2's full window is a pass of its own.
DEFAULT_MAX_BATCH_TOKENS = 8192

#: What a text is embedded as. A model with query and document prompts (EmbeddingGemma 2) applies the right
#: one; a model without them encodes the text as it is. Callers say which they hold; nobody spells a prompt.
EmbedKind = Literal["query", "document"]
KINDS: tuple[str, ...] = ("query", "document")


class EmbeddingBackend(Protocol):
    """Protocol implemented by text embedding backends."""

    default_model: str

    def embed(self, text: str, model: Optional[str] = None, kind: EmbedKind = "document") -> List[float]:
        """Generate one text embedding, as a query or a document."""

    def embed_batch(self, texts: List[str], model: Optional[str] = None,
                    kind: EmbedKind = "document") -> List[List[float]]:
        """Generate text embeddings in input order, all as queries or all as documents."""

    def get_embedding_dimension(self, model: Optional[str] = None) -> int:
        """Return the embedding dimension for a model."""


def _encoder(model: Any, kind: str) -> Any:
    """The model's ``encode_query`` or ``encode_document`` (its prompts applied), by ``kind``."""
    if kind not in KINDS:
        raise ValueError(f"embedding kind must be one of {KINDS}, not {kind!r}")
    return model.encode_query if kind == "query" else model.encode_document


def text_backbone_engine(machine: Optional[str] = None) -> Optional[str]:
    """The quantized engine the int8 text backbone runs on for this CPU, or ``None`` for torch's default.

    ARM gets ``qnnpack``: the default engine there (``x86``/``onednn``, through the Arm Compute Library)
    caches each dynamic quantized linear's buffers per input shape without bound. x86 keeps its default
    (fbgemm), which holds nothing per shape.
    """
    arch = (machine if machine is not None else platform.machine()).lower()
    return "qnnpack" if arch in ("aarch64", "arm64") else None


def plan_encode_passes(lengths: Sequence[int], max_batch_tokens: int) -> List[List[int]]:
    """Text indexes grouped into forward passes, longest first, each padding to at most ``max_batch_tokens``.

    A pass pads every text to its longest, so its size is the longest text's tokens times its count. A text
    longer than the budget is a pass of its own.
    """
    order = sorted(range(len(lengths)), key=lambda index: lengths[index], reverse=True)
    passes: List[List[int]] = []
    start = 0
    while start < len(order):
        size = max(1, max_batch_tokens // max(1, lengths[order[start]]))
        passes.append(order[start:start + size])
        start += size
    return passes


def use_encode_threads(threads: Optional[int]) -> None:
    """Run this thread's next torch work on ``threads`` intra-op threads; ``None`` leaves the thread as it is.

    Torch's OpenMP thread count is per calling thread: it applies to the
    encodes this thread runs and to no other thread, so each request thread
    sets its own before it encodes. One short text gains nothing from more
    than one thread and pays for every extra one in spinning (a query costs
    0.84 core-seconds on 24 threads, 0.053 on one, on a seat host).
    """
    if threads is None:
        return
    import torch

    if torch.get_num_threads() != threads:
        torch.set_num_threads(threads)


def quantize_text_backbone(model: Any) -> List[str]:
    """Quantise the text backbone's linear layers to int8, in place; the names of the modules quantised.

    The text backbone is the child of the transformer whose name says
    text or language (EmbeddingGemma 2's ``language_model``); a model with
    no such child is quantised whole. The vision and audio encoders are
    left in float32: quantising them breaks the image path. The quantized
    engine is set first (``text_backbone_engine``); the packed weights belong
    to the engine they were packed for.
    """
    import torch

    engine = text_backbone_engine()
    if engine is not None:
        torch.backends.quantized.engine = engine

    auto = model[0].auto_model
    targets = [(name, child) for name, child in auto.named_children()
               if any(word in name.lower() for word in ("text", "language"))]
    if not targets:
        targets = [("auto_model", auto)]
    for _name, child in targets:
        torch.quantization.quantize_dynamic(child, {torch.nn.Linear}, dtype=torch.qint8, inplace=True)
    return [name for name, _ in targets]


class InProcessEmbeddingService:
    """Synchronous in-process embedding service using sentence-transformers."""

    def __init__(self, default_model: str = DEFAULT_EMBEDDING_MODEL, *, int8_text_backbone: Optional[str] = None,
                 max_batch_tokens: int = DEFAULT_MAX_BATCH_TOKENS, text_threads: Optional[int] = None,
                 batch_threads: Optional[int] = None):
        """
        Initialize the in-process embedding service.

        Args:
            default_model: Default model to use for embeddings.
            int8_text_backbone: A model whose text backbone is quantised to int8 after loading (the stack's
                text model); its other encoders stay float32.
            max_batch_tokens: Padded tokens one forward pass of ``embed_batch`` may hold.
            text_threads: Torch threads one ``embed`` runs on, set on the calling thread before it encodes;
                ``None`` keeps torch's default (every physical core).
            batch_threads: Torch threads one ``embed_batch`` runs on, the same way.
        """
        if max_batch_tokens < 1:
            raise ValueError(f"max_batch_tokens must be at least 1, not {max_batch_tokens}")
        for name, value in (("text_threads", text_threads), ("batch_threads", batch_threads)):
            if value is not None and value < 1:
                raise ValueError(f"{name} must be at least 1, not {value}")
        self.default_model = default_model
        self._int8_text_backbone = int8_text_backbone
        self.max_batch_tokens = max_batch_tokens
        self.text_threads = text_threads
        self.batch_threads = batch_threads
        self._models: dict[str, Any] = {}
        self._text_backbones: dict[str, str] = {}
        logger.info("InProcessEmbeddingService initialized", default_model=default_model,
                    int8_text_backbone=int8_text_backbone, max_batch_tokens=max_batch_tokens,
                    text_threads=text_threads, batch_threads=batch_threads)

    def _get_model(self, model_name: str) -> Any:
        if model_name not in self._models:
            logger.info("Loading embedding model", model=model_name)
            import torch
            from sentence_transformers import SentenceTransformer

            # float32 on purpose: a bfloat16 load (some models' default) runs an order of magnitude slower on
            # CPUs without fast bf16, and the sidecar is a CPU service.
            model = SentenceTransformer(model_name, model_kwargs={"torch_dtype": torch.float32})
            context_tokens = KNOWN_MODEL_CONTEXT_TOKENS.get(model_name)
            if context_tokens is not None:
                model.max_seq_length = context_tokens
            backbone = "float32"
            if model_name == self._int8_text_backbone:
                quantized = quantize_text_backbone(model)
                backbone = f"int8-{torch.backends.quantized.engine}"
                logger.info("embedding_text_backbone_quantized", model=model_name, modules=quantized,
                            engine=torch.backends.quantized.engine)
            self._text_backbones[model_name] = backbone
            self._models[model_name] = model
            logger.info("Embedding model loaded successfully", model=model_name,
                        max_seq_length=model.max_seq_length)
        return self._models[model_name]

    def _token_lengths(self, model: Any, model_name: str, texts: List[str], kind: str) -> List[int]:
        """Each text's tokens as the model will see it (prompt included), capped at its input limit.

        A text past the limit is truncated by the encode; that is logged here, once per call.
        """
        prompt = (getattr(model, "prompts", None) or {}).get(kind, "")
        ids = model.tokenizer([prompt + text for text in texts], add_special_tokens=True, verbose=False)["input_ids"]
        limit = model.max_seq_length
        lengths = [len(row) for row in ids]
        truncated = [length for length in lengths if limit and length > limit]
        if truncated:
            logger.warning("embedding_texts_truncated", model=model_name, kind=kind, count=len(truncated),
                           longest_tokens=max(truncated), max_seq_length=limit)
        return [min(length, limit) if limit else length for length in lengths]

    def embed(self, text: str, model: Optional[str] = None, kind: EmbedKind = "document") -> List[float]:
        """
        Generate embedding for a single text.

        Args:
            text: Text to embed.
            model: Model to use. Defaults to the configured default model.
            kind: ``query`` or ``document``: which of the model's prompts applies.

        Returns:
            List of floats representing the embedding vector.
        """
        model_name = model or self.default_model
        try:
            model_instance = run_blocking_io(self._get_model, model_name)
            encode = _encoder(model_instance, kind)

            def _encode_one() -> Any:
                use_encode_threads(self.text_threads)
                self._token_lengths(model_instance, model_name, [text], kind)
                return encode(text, convert_to_tensor=False)

            embedding = run_blocking_io(_encode_one)
            if hasattr(embedding, "tolist"):
                embedding = embedding.tolist()
            embedding_list = [float(value) for value in embedding]
            logger.debug(
                "Generated embedding",
                text_length=len(text),
                embedding_dim=len(embedding_list),
                model=model_name,
            )
            return embedding_list
        except Exception as e:
            logger.error(
                "Failed to generate embedding",
                error=str(e),
                error_type=type(e).__name__,
                model=model_name,
                exc_info=True,
            )
            raise RuntimeError(f"Embedding generation failed: {e}") from e

    def embed_batch(self, texts: List[str], model: Optional[str] = None,
                    kind: EmbedKind = "document") -> List[List[float]]:
        """
        Generate embeddings for multiple texts in a batch.

        Args:
            texts: List of texts to embed.
            model: Model to use. Defaults to the configured default model.
            kind: ``query`` or ``document``: which of the model's prompts applies.

        Returns:
            List of embedding vectors, one per input text.

        The texts run in forward passes of at most ``max_batch_tokens`` padded
        tokens (``plan_encode_passes``); the vectors come back in input order.
        """
        model_name = model or self.default_model
        if not texts:
            return []
        try:
            model_instance = run_blocking_io(self._get_model, model_name)
            encode = _encoder(model_instance, kind)

            def _encode_all() -> tuple[List[List[float]], int]:
                use_encode_threads(self.batch_threads)
                lengths = self._token_lengths(model_instance, model_name, texts, kind)
                passes = plan_encode_passes(lengths, self.max_batch_tokens)
                vectors: List[Optional[List[float]]] = [None] * len(texts)
                for indexes in passes:
                    encoded = encode([texts[i] for i in indexes], convert_to_tensor=False,
                                     show_progress_bar=False, batch_size=len(indexes))
                    if hasattr(encoded, "tolist"):
                        encoded = encoded.tolist()
                    for i, vector in zip(indexes, encoded, strict=True):
                        vectors[i] = [float(value) for value in vector]
                return [vector for vector in vectors if vector is not None], len(passes)

            embedding_lists, pass_count = run_blocking_io(_encode_all)
            if len(embedding_lists) != len(texts):
                raise RuntimeError(f"{len(embedding_lists)} embeddings for {len(texts)} texts")
            logger.debug(
                "Generated batch embeddings",
                batch_size=len(texts),
                passes=pass_count,
                embedding_dim=len(embedding_lists[0]) if embedding_lists else 0,
                model=model_name,
            )
            return embedding_lists
        except Exception as e:
            logger.error(
                "Failed to generate batch embeddings",
                error=str(e),
                error_type=type(e).__name__,
                model=model_name,
                batch_size=len(texts),
                exc_info=True,
            )
            raise RuntimeError(f"Batch embedding generation failed: {e}") from e

    def text_backbone(self, model: Optional[str] = None) -> str:
        """How a model's text backbone computes: ``float32``, or ``int8-<engine>`` (``int8-x86``, ``int8-qnnpack``).

        Loads the model when it is not loaded: the answer is what this process embeds with, not what it was
        configured to.
        """
        model_name = model or self.default_model
        if model_name not in self._text_backbones:
            run_blocking_io(lambda: self._get_model(model_name))
        return self._text_backbones[model_name]

    def get_embedding_dimension(self, model: Optional[str] = None) -> int:
        """
        Get the embedding dimension for a model.

        Known models answer from ``KNOWN_MODEL_DIMENSIONS`` without loading
        the model; unknown models load it and read the dimension.

        Args:
            model: Model to check. Defaults to the configured default model.

        Returns:
            Embedding dimension.
        """
        model_name = model or self.default_model
        if model_name not in self._models:
            known = KNOWN_MODEL_DIMENSIONS.get(model_name)
            if known:
                return known

        def _dim() -> int:
            return int(self._get_model(model_name).get_sentence_embedding_dimension())

        return run_blocking_io(_dim)
