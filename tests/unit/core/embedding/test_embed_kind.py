"""
Motet - Embedding kind tests: queries and documents through the model's own prompts

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-18

Description:
    The in-process backend encodes a query with ``encode_query`` and a
    document with ``encode_document`` (the model applies its prompts),
    loads a model in float32, caps a known model at its context window,
    quantises the configured text model's language backbone and nothing
    else, and refuses an unknown kind; the
    HTTP client sends ``kind`` with every request; the service's
    ``embed_query`` is the query path; the known-dimension table names
    EmbeddingGemma 2.

Dependencies:
    - motet.core.embedding.backends, client, service

Usage:
    pytest tests/unit/core/embedding/test_embed_kind.py -q
"""

from __future__ import annotations

import sys
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from motet.core.embedding import backends
from motet.core.embedding.backends import KNOWN_MODEL_DIMENSIONS, InProcessEmbeddingService, quantize_text_backbone
from motet.core.embedding.client import HttpEmbeddingServiceClient
from motet.core.embedding.service import EmbeddingService

pytestmark = pytest.mark.unit


class _Model:
    """A sentence-transformers stand-in that records which encode it was asked for."""

    prompts: Dict[str, str] = {}
    max_seq_length = 512

    def __init__(self) -> None:
        self.calls: List[tuple] = []

    def tokenizer(self, texts, add_special_tokens=True, **kw):  # noqa: ANN001
        return {"input_ids": [t.split() for t in texts]}

    def encode_query(self, text, **kw):  # noqa: ANN001
        self.calls.append(("query", text))
        return [[0.1, 0.2]] if isinstance(text, list) else [0.1, 0.2]

    def encode_document(self, text, **kw):  # noqa: ANN001
        self.calls.append(("document", text))
        return [[0.3, 0.4]] if isinstance(text, list) else [0.3, 0.4]

    def get_sentence_embedding_dimension(self) -> int:
        return 2


def test_the_backend_encodes_by_kind_and_refuses_an_unknown_one(monkeypatch) -> None:
    model = _Model()
    service = InProcessEmbeddingService(default_model="m")
    monkeypatch.setattr(service, "_get_model", lambda name: model)
    assert service.embed("what?", kind="query") == [0.1, 0.2]
    assert service.embed("stored text") == [0.3, 0.4]                 # a document unless said otherwise
    assert service.embed_batch(["a"], kind="query") == [[0.1, 0.2]]
    assert [c[0] for c in model.calls] == ["query", "document", "query"]
    with pytest.raises(RuntimeError, match="kind must be one of"):
        service.embed("x", kind="passage")  # type: ignore[arg-type]


def test_a_model_loads_in_float32_and_only_the_text_model_is_quantized(monkeypatch) -> None:
    loads: List[Dict[str, Any]] = []
    quantized: List[str] = []

    class _ST:
        max_seq_length = None

        def __init__(self, name, **kwargs):  # noqa: ANN001
            loads.append({"name": name, **kwargs})

    # The unit environment carries no real torch; the backend reads ``torch.float32`` and the quantized engine.
    fake_torch = SimpleNamespace(float32="float32", backends=SimpleNamespace(quantized=SimpleNamespace(engine="x86")))
    monkeypatch.setitem(sys.modules, "torch", fake_torch)
    monkeypatch.setitem(sys.modules, "sentence_transformers", SimpleNamespace(SentenceTransformer=_ST))
    monkeypatch.setattr(backends, "quantize_text_backbone", lambda model: quantized.append("language_model") or ["language_model"])
    service = InProcessEmbeddingService(default_model="google/embeddinggemma-2", int8_text_backbone="google/embeddinggemma-2")
    gemma = service._get_model("google/embeddinggemma-2")
    minilm = service._get_model("sentence-transformers/all-MiniLM-L12-v2")
    assert [l["model_kwargs"]["torch_dtype"] for l in loads] == ["float32", "float32"]
    assert quantized == ["language_model"]
    # EmbeddingGemma 2 ships with no input cap; the backend sets its 8,192-token window. Others keep their own.
    assert gemma.max_seq_length == 8192 and minilm.max_seq_length is None
    # Each loaded model says what its text backbone computes with: the quantized engine it was packed for.
    assert service.text_backbone() == "int8-x86"
    assert service.text_backbone("sentence-transformers/all-MiniLM-L12-v2") == "float32"


def test_text_backbone_loads_a_model_it_has_not_loaded(monkeypatch) -> None:
    class _ST:
        max_seq_length = None

        def __init__(self, name, **kwargs):  # noqa: ANN001
            pass

    fake_torch = SimpleNamespace(float32="float32", backends=SimpleNamespace(quantized=SimpleNamespace(engine="qnnpack")))
    monkeypatch.setitem(sys.modules, "torch", fake_torch)
    monkeypatch.setitem(sys.modules, "sentence_transformers", SimpleNamespace(SentenceTransformer=_ST))
    monkeypatch.setattr(backends, "quantize_text_backbone", lambda model: ["language_model"])
    # The answer is what this process embeds with, so asking loads the model rather than reading the setting.
    assert InProcessEmbeddingService(default_model="m", int8_text_backbone="m").text_backbone() == "int8-qnnpack"
    assert InProcessEmbeddingService(default_model="m").text_backbone() == "float32"


def test_quantize_text_backbone_targets_the_language_tower_or_the_whole_model() -> None:
    torch = pytest.importorskip("torch")
    if not hasattr(torch, "nn"):
        pytest.skip("the unit environment stubs torch; the real quantisation runs in the embedding sidecar")

    class _Auto(torch.nn.Module):
        def __init__(self) -> None:
            super().__init__()
            self.vision_tower = torch.nn.Linear(4, 4)
            self.language_model = torch.nn.Sequential(torch.nn.Linear(4, 4))

    engine_before = torch.backends.quantized.engine
    try:
        auto = _Auto()
        assert quantize_text_backbone({0: SimpleNamespace(auto_model=auto)}) == ["language_model"]
        assert type(auto.language_model[0]) is not torch.nn.Linear and type(auto.vision_tower) is torch.nn.Linear
        # ARM packs for qnnpack (the default engine there caches buffers per input shape); x86 keeps its default.
        assert torch.backends.quantized.engine == (backends.text_backbone_engine() or engine_before)
        assert auto.language_model(torch.ones(2, 4)).shape == (2, 4)
        plain = torch.nn.Sequential(torch.nn.Linear(4, 4))
        assert quantize_text_backbone({0: SimpleNamespace(auto_model=plain)}) == ["auto_model"]
    finally:
        torch.backends.quantized.engine = engine_before


def test_the_http_client_sends_the_kind_and_the_service_has_a_query_path(monkeypatch) -> None:
    sent: List[Dict[str, Any]] = []
    client = HttpEmbeddingServiceClient(endpoint="http://embed:8091", default_model="google/embeddinggemma-2")

    def _request(method, path, *, operation, json=None, log_context=None, params=None, **_):  # noqa: ANN001
        sent.append({"path": path, **(json or {})})
        return {"embedding": [1.0], "embeddings": [[1.0]] * len((json or {}).get("texts", []))}

    monkeypatch.setattr(client, "_request_json", _request)
    client.embed("q", kind="query"); client.embed("d"); client.embed_batch(["a", "b"], kind="query")
    assert [(s["path"], s["kind"]) for s in sent] == [("/embed/text", "query"), ("/embed/text", "document"),
                                                      ("/embed/text/batch", "query")]
    service = EmbeddingService.__new__(EmbeddingService)
    service._backend = client
    service.embed_query("q2")
    assert sent[-1] == {"path": "/embed/text", "text": "q2", "model": "google/embeddinggemma-2", "kind": "query"}
    assert KNOWN_MODEL_DIMENSIONS["google/embeddinggemma-2"] == 768
