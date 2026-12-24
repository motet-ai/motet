"""
Motet - Embedding Subsystem Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-18

Description:
    Unit tests for the embedding subsystem: topology selection, the sibling
    HTTP client (retries, circuit, dimension cache, batch size and the batch
    timeout), retargeting a sibling
    service to a new endpoint in place, and server route behavior.

Dependencies:
    - pytest for test execution and monkeypatch fixtures
    - motet.core.embedding for the embedding facade and server functions

Usage:
    pytest tests/unit/core/test_embedding_subsystem.py

Notes:
    - Tests avoid loading real Hugging Face models by inspecting lazy backends
      and monkeypatching the embedding server backend.
"""

from __future__ import annotations

import importlib
import platform

import pytest

from motet._version import get_version
from motet.core import embedding
from motet.core.embedding import server
from motet.core.embedding import client as embedding_client
from motet.core.embedding.backends import InProcessEmbeddingService
from motet.core.embedding.client import EmbeddingServerCircuitOpenError, HttpEmbeddingServiceClient
from motet.core.embedding.server.models import TextBatchEmbedRequest, TextEmbedRequest

server_app = importlib.import_module("motet.core.embedding.server.app")


class _FakeEmbeddingBackend:
    default_model = "test-model"

    def embed(self, text: str, model: str | None = None, kind: str = "document") -> list[float]:
        return [float(len(text)), 1.0]

    def embed_batch(self, texts: list[str], model: str | None = None, kind: str = "document") -> list[list[float]]:
        return [self.embed(text, model=model, kind=kind) for text in texts]

    def get_embedding_dimension(self, model: str | None = None) -> int:
        return 2

    def text_backbone(self, model: str | None = None) -> str:
        return "int8-x86"


class _FakeResponse:
    def __init__(self, data: dict) -> None:
        self._data = data

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict:
        return self._data


class _FakeHttpClient:
    def __init__(self, outcomes: list[object]) -> None:
        self.outcomes = outcomes
        self.calls: list[tuple[str, str, dict]] = []

    def post(self, path: str, **kwargs) -> _FakeResponse:
        self.calls.append(("post", path, kwargs))
        return self._next_outcome()

    def get(self, path: str, **kwargs) -> _FakeResponse:
        self.calls.append(("get", path, kwargs))
        return self._next_outcome()

    def _next_outcome(self) -> _FakeResponse:
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def test_embedding_service_uses_in_process_backend_when_set(monkeypatch) -> None:
    """MOTET_EMBEDDING_TOPOLOGY=in_process loads the model in this process, endpoint or not."""

    monkeypatch.delenv("MOTET_EMBEDDING_ENDPOINT", raising=False)
    monkeypatch.setenv("MOTET_EMBEDDING_TOPOLOGY", "in_process")

    service = embedding.create_embedding_service(default_model="test-model")

    assert service.topology == "in_process"
    assert isinstance(service._backend, InProcessEmbeddingService)


def test_embedding_service_uses_sibling_backend_with_endpoint(monkeypatch) -> None:
    """The sibling topology (the default) uses the HTTP client at the configured endpoint."""

    monkeypatch.setenv("MOTET_EMBEDDING_ENDPOINT", "http://127.0.0.1:8091")
    monkeypatch.delenv("MOTET_EMBEDDING_TOPOLOGY", raising=False)

    service = embedding.create_embedding_service(default_model="test-model")

    assert service.topology == "sibling"
    assert isinstance(service._backend, HttpEmbeddingServiceClient)
    assert service._backend.endpoint == "http://127.0.0.1:8091"


def test_embedding_topology_is_a_setting_never_a_guess(monkeypatch) -> None:
    """Sibling without an endpoint, or a topology that is not a setting, fails at once."""

    monkeypatch.delenv("MOTET_EMBEDDING_ENDPOINT", raising=False)
    monkeypatch.setenv("MOTET_EMBEDDING_TOPOLOGY", "sibling")
    with pytest.raises(ValueError, match="MOTET_EMBEDDING_ENDPOINT is required"):
        embedding.create_embedding_service(default_model="test-model")

    monkeypatch.setenv("MOTET_EMBEDDING_ENDPOINT", "http://127.0.0.1:8091")
    monkeypatch.setenv("MOTET_EMBEDDING_TOPOLOGY", "auto")
    with pytest.raises(ValueError, match="must be one of: sibling, in_process"):
        embedding.create_embedding_service(default_model="test-model")


def test_embedding_service_passes_retry_configuration_to_http_backend(monkeypatch) -> None:
    """Retry and circuit settings should flow from environment into the HTTP backend."""

    monkeypatch.setenv("MOTET_EMBEDDING_ENDPOINT", "http://127.0.0.1:8091")
    monkeypatch.setenv("MOTET_EMBEDDING_TOPOLOGY", "sibling")
    monkeypatch.setenv("MOTET_EMBEDDING_REQUEST_MAX_ATTEMPTS", "5")
    monkeypatch.setenv("MOTET_EMBEDDING_RETRY_BACKOFF_SECONDS", "0.75")
    monkeypatch.setenv("MOTET_EMBEDDING_CIRCUIT_BREAKER_FAILURE_THRESHOLD", "7")
    monkeypatch.setenv("MOTET_EMBEDDING_CIRCUIT_BREAKER_RECOVERY_TIMEOUT_SECONDS", "11")

    service = embedding.create_embedding_service(default_model="test-model")
    backend = service._backend

    assert isinstance(backend, HttpEmbeddingServiceClient)
    assert backend.max_attempts == 5
    assert backend.retry_backoff_seconds == 0.75
    assert backend.circuit_breaker_failure_threshold == 7
    assert backend.circuit_breaker_recovery_timeout_seconds == 11.0
    assert backend.max_batch_size == 8  # the default; MOTET_EMBEDDING_REQUEST_MAX_BATCH sets it
    assert backend.batch_timeout_seconds == 60.0  # the default; MOTET_EMBEDDING_BATCH_TIMEOUT_SECONDS sets it


def test_settings_defaults_match_the_embedding_client_defaults() -> None:
    """Workers and seats pass the settings explicitly, so a settings default overrides the client's."""

    from motet.core.config import Config
    from motet.core.embedding.client import DEFAULT_BATCH_TIMEOUT_SECONDS, DEFAULT_MAX_BATCH_SIZE

    fields = Config.model_fields
    assert fields["embedding_request_max_batch"].default == DEFAULT_MAX_BATCH_SIZE
    assert fields["embedding_batch_timeout_seconds"].default == DEFAULT_BATCH_TIMEOUT_SECONDS
    assert fields["embedding_request_timeout_seconds"].default == embedding.DEFAULT_REQUEST_TIMEOUT_SECONDS


def test_a_batch_request_has_the_batch_timeout_and_a_question_the_short_one(monkeypatch) -> None:
    from motet.core.tools.portal_http import PortalResponse

    timeouts: dict[str, object] = {}

    def _fake_portal(method: str, url: str, **kwargs: object) -> PortalResponse:
        timeouts[url.rsplit("/", 1)[-1]] = kwargs.get("timeout")
        text = '{"embeddings": [[0.5]]}' if url.endswith("/batch") else '{"embedding": [0.5]}'
        return PortalResponse(status_code=200, headers={"content-type": "application/json"}, text=text)

    monkeypatch.setattr("motet.core.tools.portal_http.portal_request", _fake_portal)
    client = HttpEmbeddingServiceClient(endpoint="http://embedding-server:8091", default_model="test-model",
                                        timeout_seconds=10.0, batch_timeout_seconds=45.0)

    client.embed("a question", kind="query")
    client.embed_batch(["a chunk"])

    assert timeouts == {"text": 10.0, "batch": 45.0}


def test_a_batch_that_times_out_is_not_resent_and_leaves_the_circuit_closed(monkeypatch) -> None:
    """The server is still encoding it: a resend queues the same work twice, and busy is not down."""

    import httpx

    monkeypatch.setattr(embedding_client, "_embedding_client_sleep", lambda seconds: None)
    fake_http = _FakeHttpClient([httpx.ReadTimeout("slow"), httpx.ReadTimeout("slow"), httpx.ReadTimeout("slow")])
    client = HttpEmbeddingServiceClient(endpoint="http://embedding-server:8091", default_model="test-model",
                                        max_attempts=3, circuit_breaker_failure_threshold=1)
    client._client = fake_http

    with pytest.raises(embedding.EmbeddingServerBusyError):
        client.embed_batch(["a chunk"])

    assert len(fake_http.calls) == 1
    assert client._circuit_state == "closed"


def test_a_question_that_times_out_is_retried_and_counts_toward_the_circuit(monkeypatch) -> None:
    import httpx

    monkeypatch.setattr(embedding_client, "_embedding_client_sleep", lambda seconds: None)
    fake_http = _FakeHttpClient([httpx.ReadTimeout("slow"), httpx.ReadTimeout("slow")])
    client = HttpEmbeddingServiceClient(endpoint="http://embedding-server:8091", default_model="test-model",
                                        max_attempts=2, circuit_breaker_failure_threshold=1)
    client._client = fake_http

    with pytest.raises(RuntimeError, match="embed_text request failed"):
        client.embed("a question", kind="query")

    assert len(fake_http.calls) == 2
    assert client._circuit_state == "open"


def test_http_embedding_client_sends_a_large_batch_as_requests_of_max_batch_size() -> None:
    """A whole document never goes as one request: each request stays small enough to finish in the timeout."""

    client = HttpEmbeddingServiceClient(endpoint="http://127.0.0.1:8091", default_model="test-model",
                                        max_batch_size=4)
    texts = [f"chunk {i}" for i in range(10)]
    client._client = _FakeHttpClient([
        _FakeResponse({"embeddings": [[float(i)] for i in range(start, min(start + 4, 10))]})
        for start in (0, 4, 8)
    ])

    embeddings = client.embed_batch(texts)

    assert embeddings == [[float(i)] for i in range(10)]
    sent = [call[2]["json"]["texts"] for call in client._client.calls]
    assert sent == [texts[0:4], texts[4:8], texts[8:10]]
    assert all(call[2]["json"]["kind"] == "document" for call in client._client.calls)


def test_http_embedding_client_refuses_a_short_batch_answer() -> None:
    client = HttpEmbeddingServiceClient(endpoint="http://127.0.0.1:8091", default_model="test-model",
                                        max_batch_size=4, max_attempts=1)
    client._client = _FakeHttpClient([_FakeResponse({"embeddings": [[0.1]]})])

    with pytest.raises(RuntimeError, match="1 embeddings for 3 texts"):
        client.embed_batch(["a", "b", "c"])


def test_embedding_server_runs_at_most_its_slots_of_batch_encodes_at_once(monkeypatch) -> None:
    """Batch requests past the slot count wait; one encode already uses every core."""

    import threading

    active = {"now": 0, "peak": 0}
    lock = threading.Lock()
    release = threading.Event()

    class _SlowBackend(_FakeEmbeddingBackend):
        def embed_batch(self, texts, model=None, kind="document"):
            with lock:
                active["now"] += 1
                active["peak"] = max(active["peak"], active["now"])
            release.wait(timeout=2)
            with lock:
                active["now"] -= 1
            return [[0.0] for _ in texts]

    monkeypatch.setattr(server_app, "get_embedding_backend", lambda: _SlowBackend())
    monkeypatch.setattr(server_app, "_BATCH_SLOTS", threading.BoundedSemaphore(2))
    request = TextBatchEmbedRequest(texts=["a", "b"])
    threads = [threading.Thread(target=server_app.embed_text_batch, args=(request,)) for _ in range(5)]
    for thread in threads:
        thread.start()
    threading.Event().wait(0.3)
    release.set()
    for thread in threads:
        thread.join(timeout=5)

    assert active["peak"] == 2


def test_http_embedding_client_retries_retryable_failures(monkeypatch) -> None:
    """Transient request failures should retry before surfacing to callers."""

    monkeypatch.setattr(embedding_client, "_embedding_client_sleep", lambda seconds: None)
    fake_http = _FakeHttpClient(
        [
            RuntimeError("temporary outage"),
            _FakeResponse({"embedding": [1.0, 2.0], "model": "test-model", "dimension": 2}),
        ]
    )
    client = HttpEmbeddingServiceClient(
        endpoint="http://embedding-server:8091",
        default_model="test-model",
        max_attempts=2,
        retry_backoff_seconds=0.0,
    )
    client._client = fake_http

    assert client.embed("hello") == [1.0, 2.0]
    assert len(fake_http.calls) == 2
    assert client._failure_count == 0
    assert client._circuit_state == "closed"


def test_http_embedding_client_get_requests_do_not_send_json_body() -> None:
    """GET metadata calls should not pass unsupported JSON kwargs to httpx."""

    fake_http = _FakeHttpClient(
        [
            _FakeResponse(
                {
                    "model": "test-model",
                    "dimension": 2,
                    "modality": "text",
                    "status": "ready",
                }
            ),
        ]
    )
    client = HttpEmbeddingServiceClient(
        endpoint="http://embedding-server:8091",
        default_model="test-model",
    )
    client._client = fake_http

    assert client.get_embedding_dimension() == 2
    assert fake_http.calls == [
        ("get", "/model_info", {"params": {"model": "test-model"}})
    ]


def test_http_embedding_client_known_model_dimension_skips_http() -> None:
    """Shipped models resolve their dimension without a network round trip."""

    fake_http = _FakeHttpClient([])
    client = HttpEmbeddingServiceClient(
        endpoint="http://embedding-server:8091",
        default_model="sentence-transformers/all-MiniLM-L12-v2",
    )
    client._client = fake_http

    assert client.get_embedding_dimension() == 384
    assert fake_http.calls == []


def test_http_embedding_client_memoizes_model_info_dimension() -> None:
    """Unknown models ask /model_info once; repeat calls answer from cache."""

    fake_http = _FakeHttpClient(
        [
            _FakeResponse(
                {
                    "model": "custom-model",
                    "dimension": 7,
                    "modality": "text",
                    "status": "ready",
                }
            ),
        ]
    )
    client = HttpEmbeddingServiceClient(
        endpoint="http://embedding-server:8091",
        default_model="custom-model",
    )
    client._client = fake_http

    assert client.get_embedding_dimension() == 7
    assert client.get_embedding_dimension() == 7
    assert len(fake_http.calls) == 1


def test_in_process_backend_known_model_dimension_skips_model_load() -> None:
    """The in-process backend reports shipped-model dimensions without loading."""

    backend = InProcessEmbeddingService(
        default_model="sentence-transformers/all-MiniLM-L12-v2"
    )

    assert backend.get_embedding_dimension() == 384
    assert backend._models == {}


def test_http_embedding_client_uses_portal_request_without_injected_client(monkeypatch) -> None:
    """Production embed path awaits via portal_request, not a pooled httpx.Client."""

    from motet.core.tools.portal_http import PortalResponse

    seen: dict[str, object] = {}

    def _fake_portal(method: str, url: str, **kwargs: object) -> PortalResponse:
        seen["method"] = method
        seen["url"] = url
        seen["json"] = kwargs.get("json")
        return PortalResponse(
            status_code=200,
            headers={"content-type": "application/json"},
            text='{"embedding": [0.5, 1.5], "model": "test-model", "dimension": 2}',
        )

    monkeypatch.setattr(
        "motet.core.tools.portal_http.portal_request",
        _fake_portal,
    )
    client = HttpEmbeddingServiceClient(
        endpoint="http://embedding-server:8091",
        default_model="test-model",
    )

    assert client.embed("hello") == [0.5, 1.5]
    assert seen["method"] == "POST"
    assert seen["url"] == "http://embedding-server:8091/embed/text"
    assert seen["json"] == {"text": "hello", "model": "test-model", "kind": "document"}


def test_http_embedding_client_opens_circuit_after_failures(monkeypatch) -> None:
    """Repeated final request failures should open the local circuit."""

    monkeypatch.setattr(embedding_client, "_embedding_client_sleep", lambda seconds: None)
    fake_http = _FakeHttpClient(
        [
            RuntimeError("outage 1"),
            RuntimeError("outage 2"),
        ]
    )
    client = HttpEmbeddingServiceClient(
        endpoint="http://embedding-server:8091",
        default_model="test-model",
        max_attempts=1,
        circuit_breaker_failure_threshold=2,
        circuit_breaker_recovery_timeout_seconds=60.0,
    )
    client._client = fake_http

    with pytest.raises(RuntimeError, match="outage 1"):
        client.embed("hello")
    with pytest.raises(RuntimeError, match="outage 2"):
        client.embed("hello again")

    assert client._circuit_state == "open"
    assert len(fake_http.calls) == 2

    with pytest.raises(EmbeddingServerCircuitOpenError):
        client.embed("blocked")
    assert len(fake_http.calls) == 2


def test_retarget_swaps_the_client_in_place_and_keeps_its_settings(monkeypatch) -> None:
    """A held facade and its bound ``embed`` call the new endpoint; settings, cache and model carry over."""

    from motet.core.tools.portal_http import PortalResponse

    urls: list[str] = []

    def _fake_portal(method: str, url: str, **kwargs: object) -> PortalResponse:
        urls.append(url)
        return PortalResponse(
            status_code=200,
            headers={"content-type": "application/json"},
            text='{"embedding": [0.5, 1.5], "model": "custom-model", "dimension": 2}',
        )

    monkeypatch.setattr("motet.core.tools.portal_http.portal_request", _fake_portal)
    service = embedding.create_embedding_service(
        default_model="custom-model",
        topology="sibling",
        endpoint="http://192.0.2.10:8091",
        request_timeout_seconds=4.0,
        max_attempts=2,
        retry_backoff_seconds=0.5,
        circuit_breaker_failure_threshold=6,
        circuit_breaker_recovery_timeout_seconds=9.0,
        max_batch_size=5,
        batch_timeout_seconds=33.0,
    )
    held_embed = service.embed
    old_backend = service._backend
    old_backend._dimension_cache["custom-model"] = 2
    old_backend._circuit_state = "open"

    assert service.retarget("http://10.99.0.1:8091/") is True

    backend = service._backend
    assert backend is not old_backend and service.endpoint == "http://10.99.0.1:8091"
    assert (backend.default_model, backend.timeout_seconds, backend.max_attempts) == ("custom-model", 4.0, 2)
    assert backend.retry_backoff_seconds == 0.5
    assert backend.circuit_breaker_failure_threshold == 6
    assert backend.circuit_breaker_recovery_timeout_seconds == 9.0
    assert (backend.max_batch_size, backend.batch_timeout_seconds) == (5, 33.0)
    assert backend._circuit_state == "closed"
    assert service.get_embedding_dimension() == 2  # from the carried cache: no /model_info call
    assert held_embed("hello") == [0.5, 1.5]
    assert urls == ["http://10.99.0.1:8091/embed/text"]


def test_retarget_to_the_same_endpoint_keeps_the_client() -> None:
    service = embedding.create_embedding_service(
        default_model="test-model", topology="sibling", endpoint="http://10.99.0.1:8091"
    )
    backend = service._backend

    assert service.retarget(" http://10.99.0.1:8091/ ") is False
    assert service._backend is backend


def test_retarget_refuses_an_in_process_service_or_an_empty_endpoint(monkeypatch) -> None:
    monkeypatch.delenv("MOTET_EMBEDDING_ENDPOINT", raising=False)
    in_process = embedding.create_embedding_service(default_model="test-model", topology="in_process")
    with pytest.raises(ValueError, match="sibling"):
        in_process.retarget("http://10.99.0.1:8091")
    assert in_process.endpoint is None

    sibling = embedding.create_embedding_service(
        default_model="test-model", topology="sibling", endpoint="http://10.99.0.1:8091"
    )
    with pytest.raises(ValueError):
        sibling.retarget("  ")
    assert sibling.endpoint == "http://10.99.0.1:8091"


def test_embedding_server_routes_use_cached_backend(monkeypatch) -> None:
    """Server route functions should expose text embedding and model metadata."""

    fake_backend = _FakeEmbeddingBackend()
    monkeypatch.setattr(server_app, "get_embedding_backend", lambda: fake_backend)

    assert server.app is server_app.app

    health = server_app.healthz()
    assert health.ready is True
    assert health.model == "test-model"
    assert health.dimension == 2
    assert health.motet_version == get_version()
    # What this process embeds with: a search-quality run is comparable only on the same pair.
    assert health.machine == platform.machine().lower() and health.text_backbone == "int8-x86"

    model_info = server_app.model_info()
    assert model_info.model == "test-model"
    assert model_info.dimension == 2
    assert model_info.modality == "text"

    models = server_app.models()
    assert models.default_model == "test-model"
    assert len(models.models) == 1

    single = server_app.embed_text(TextEmbedRequest(text="abc"))
    assert single.embedding == [3.0, 1.0]
    assert single.dimension == 2

    batch = server_app.embed_text_batch(TextBatchEmbedRequest(texts=["a", "abcd"]))
    assert batch.embeddings == [[1.0, 1.0], [4.0, 1.0]]
    assert batch.count == 2


def test_embedding_server_loads_the_model_at_startup(monkeypatch) -> None:
    """The server runs one embedding while it starts, before any request reaches it."""

    from fastapi.testclient import TestClient

    calls: list[str] = []

    class _RecordingBackend(_FakeEmbeddingBackend):
        def __init__(self, default_model: str, *, int8_text_backbone: str | None = None,
                     max_batch_tokens: int = 0, text_threads: int | None = None,
                     batch_threads: int | None = None) -> None:
            self.default_model = default_model
            self.int8_text_backbone = int8_text_backbone
            self.max_batch_tokens = max_batch_tokens

        def embed(self, text: str, model: str | None = None, kind: str = "document") -> list[float]:
            calls.append(text)
            return super().embed(text, model=model, kind=kind)

    monkeypatch.setattr(server_app, "InProcessEmbeddingService", _RecordingBackend)
    server_app.get_embedding_backend.cache_clear()
    try:
        with TestClient(server_app.app) as client:
            assert calls == ["ready"]
            assert server_app.get_embedding_backend().max_batch_tokens == 8192  # the per-pass token budget
            assert client.get("/healthz").json()["ready"] is True
            client.post("/embed/text", json={"text": "abc"})
        assert calls == ["ready", "abc"]
    finally:
        server_app.get_embedding_backend.cache_clear()
