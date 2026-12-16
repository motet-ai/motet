"""
Motet - Embedding encode memory bound tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-02

Description:
    The in-process backend bounds one encode's peak memory: ``embed_batch``
    runs its texts in forward passes of at most ``max_batch_tokens`` padded
    tokens, longest first, and returns the vectors in input order; a text
    past the model's input limit is counted at the limit and logged; ARM
    CPUs run the int8 text backbone on ``qnnpack``; the embedding server
    encodes one batch at a time by default; each encode sets its torch
    threads on its own thread (the server: one for a single text, four for
    a batch).

Dependencies:
    - motet.core.embedding.backends, motet.core.embedding.server.app

Usage:
    pytest tests/unit/core/embedding/test_encode_bounds.py -q

Notes:
    - The memory itself is measured against the real model by
      ``tests/performance/embedding_encode_memory.py`` in the embedding-server
      image; these tests pin the planning and the settings.
"""

from __future__ import annotations

from typing import Any, Dict, List

import pytest

from motet.core.embedding import backends
from motet.core.embedding.backends import (
    DEFAULT_MAX_BATCH_TOKENS,
    InProcessEmbeddingService,
    plan_encode_passes,
    text_backbone_engine,
)

pytestmark = pytest.mark.unit


class _Model:
    """A sentence-transformers stand-in: one token per word, prompts by kind, a set input limit."""

    prompts: Dict[str, str] = {"document": "doc: ", "query": "q: "}

    def __init__(self, max_seq_length: int = 100) -> None:
        self.max_seq_length = max_seq_length
        self.passes: List[List[str]] = []

    def tokenizer(self, texts: List[str], add_special_tokens: bool = True, **kw: Any) -> Dict[str, Any]:
        return {"input_ids": [text.split() + ["<eos>"] for text in texts]}

    def encode_document(self, texts: Any, batch_size: int = 32, **kw: Any) -> Any:
        if isinstance(texts, str):
            return [float(len(texts.split()))]
        assert batch_size == len(texts)  # one forward pass per call
        self.passes.append(list(texts))
        return [[float(len(text.split()))] for text in texts]

    encode_query = encode_document


def _words(n: int, tag: str) -> str:
    return " ".join([tag] * n)


def test_sixteen_chunks_are_one_pass_and_long_texts_split() -> None:
    assert plan_encode_passes([500] * 16, 8192) == [list(range(16))]
    passes = plan_encode_passes([100, 9000, 4000, 4000, 300], 8192)
    assert passes[0] == [1]                       # longer than the budget: a pass of its own
    assert passes[1] == [2, 3]                    # 2 x 4000 fit
    assert passes[2] == [4, 0]                    # the rest, longest first
    assert sorted(i for p in passes for i in p) == [0, 1, 2, 3, 4]
    for indexes in passes:
        lengths = [[100, 9000, 4000, 4000, 300][i] for i in indexes]
        assert len(indexes) == 1 or max(lengths) * len(indexes) <= 8192
    assert plan_encode_passes([], 8192) == []


def test_embed_batch_runs_bounded_passes_and_keeps_input_order(monkeypatch) -> None:
    model = _Model(max_seq_length=100)
    service = InProcessEmbeddingService(default_model="m", max_batch_tokens=60)
    monkeypatch.setattr(service, "_get_model", lambda name: model)
    texts = [_words(5, "a"), _words(40, "b"), _words(10, "c"), _words(25, "d")]

    vectors = service.embed_batch(texts)

    assert vectors == [[5.0], [40.0], [10.0], [25.0]]  # input order, not pass order
    # With the prompt word and eos: a 7, b 42, c 12, d 27 tokens. Budget 60: [b], [d, c], [a].
    assert model.passes == [[texts[1]], [texts[3], texts[2]], [texts[0]]]
    for texts_in_pass in model.passes:
        longest = max(len(t.split()) + 2 for t in texts_in_pass)
        assert len(texts_in_pass) == 1 or longest * len(texts_in_pass) <= 60


def test_a_text_past_the_input_limit_is_counted_at_the_limit_and_logged(monkeypatch) -> None:
    model = _Model(max_seq_length=20)
    service = InProcessEmbeddingService(default_model="m", max_batch_tokens=40)
    monkeypatch.setattr(service, "_get_model", lambda name: model)
    warnings: List[Dict[str, Any]] = []
    monkeypatch.setattr(backends.logger, "warning", lambda event, **kw: warnings.append({"event": event, **kw}))

    service.embed_batch([_words(500, "x"), _words(500, "y")])
    service.embed(_words(30, "z"), kind="query")

    # Two truncated texts count 20 tokens each, so they share one 40-token pass.
    assert [len(p) for p in model.passes] == [2]
    assert [(w["event"], w["count"], w["longest_tokens"]) for w in warnings] == [
        ("embedding_texts_truncated", 2, 502), ("embedding_texts_truncated", 1, 32)]


def test_the_budget_must_be_positive() -> None:
    with pytest.raises(ValueError, match="max_batch_tokens"):
        InProcessEmbeddingService(default_model="m", max_batch_tokens=0)
    assert InProcessEmbeddingService(default_model="m").max_batch_tokens == DEFAULT_MAX_BATCH_TOKENS == 8192


def test_arm_runs_the_int8_backbone_on_qnnpack_and_x86_keeps_its_default() -> None:
    assert text_backbone_engine("aarch64") == "qnnpack"
    assert text_backbone_engine("arm64") == "qnnpack"
    assert text_backbone_engine("x86_64") is None
    assert text_backbone_engine("AMD64") is None


def test_the_embedding_server_encodes_one_batch_at_a_time_by_default() -> None:
    import importlib
    import os

    server_app = importlib.import_module("motet.core.embedding.server.app")

    if os.environ.get("MOTET_EMBEDDING_SERVER_MAX_CONCURRENT_BATCHES"):
        pytest.skip("the slot count is set in this environment")
    assert server_app._BATCH_SLOTS._initial_value == 1


def test_each_encode_sets_its_own_thread_count(monkeypatch) -> None:
    model = _Model(max_seq_length=100)
    service = InProcessEmbeddingService(default_model="m", text_threads=1, batch_threads=4)
    monkeypatch.setattr(service, "_get_model", lambda name: model)
    calls: List[Any] = []
    monkeypatch.setattr(backends, "use_encode_threads", calls.append)

    service.embed("one text", kind="query")
    service.embed_batch(["a b", "c d e"])

    assert calls == [1, 4]


def test_thread_counts_must_be_positive() -> None:
    with pytest.raises(ValueError, match="text_threads"):
        InProcessEmbeddingService(default_model="m", text_threads=0)
    with pytest.raises(ValueError, match="batch_threads"):
        InProcessEmbeddingService(default_model="m", batch_threads=0)
    service = InProcessEmbeddingService(default_model="m")
    assert service.text_threads is None and service.batch_threads is None


def test_use_encode_threads_sets_torch_only_when_it_differs(monkeypatch) -> None:
    import sys
    import types

    state = {"threads": 24, "sets": []}
    fake = types.SimpleNamespace(get_num_threads=lambda: state["threads"],
                                 set_num_threads=lambda n: (state["sets"].append(n), state.update(threads=n)))
    monkeypatch.setitem(sys.modules, "torch", fake)

    backends.use_encode_threads(None)
    backends.use_encode_threads(1)
    backends.use_encode_threads(1)
    backends.use_encode_threads(4)

    assert state["sets"] == [1, 4]


def test_the_embedding_server_encodes_a_text_on_one_thread_and_a_batch_on_four(monkeypatch) -> None:
    import importlib

    server_app = importlib.import_module("motet.core.embedding.server.app")
    built: Dict[str, Any] = {}

    class _Backend:
        default_model = "m"

        def __init__(self, **kwargs: Any) -> None:
            built.update(kwargs)

        def embed(self, text: str) -> List[float]:
            return [0.0]

    for name in ("MOTET_EMBEDDING_SERVER_TEXT_THREADS", "MOTET_EMBEDDING_SERVER_BATCH_THREADS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(server_app, "InProcessEmbeddingService", _Backend)
    server_app.get_embedding_backend.cache_clear()
    try:
        server_app.get_embedding_backend()
        assert (built["text_threads"], built["batch_threads"]) == (1, 4)

        built.clear()
        monkeypatch.setenv("MOTET_EMBEDDING_SERVER_TEXT_THREADS", "2")
        monkeypatch.setenv("MOTET_EMBEDDING_SERVER_BATCH_THREADS", "8")
        server_app.get_embedding_backend.cache_clear()
        server_app.get_embedding_backend()
        assert (built["text_threads"], built["batch_threads"]) == (2, 8)
    finally:
        server_app.get_embedding_backend.cache_clear()
