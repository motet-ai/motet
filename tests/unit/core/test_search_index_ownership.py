"""
Motet - Search index ownership tests: seats never create discovery indexes

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-17

Description:
    The function discovery retriever creates its Valkey Search index only
    on the platform worker; a tenant or blank worker (a
    seat) that finds it missing raises instead of sending FT.CREATE. The
    platform's index pass ends with the MULTI-queue drain, which logs an
    index it skipped and never raises. ``create_tenant_indexes`` creates
    both indexes a tenant's seats read and reports one it could not.

Dependencies:
    - motet.core.tools.fd_vector_retriever: _ValkeyVectorRetriever

Usage:
    pytest tests/unit/core/test_search_index_ownership.py -q
"""

from __future__ import annotations

import pytest

from motet.core.tools.fd_vector_retriever import _ValkeyVectorRetriever

pytestmark = pytest.mark.unit


def _retriever(sent):
    retriever = _ValkeyVectorRetriever.__new__(_ValkeyVectorRetriever)
    retriever._index_name = "imf_function_discovery_idx_acme"
    retriever._key_prefix = "acme:fd:"
    retriever._dim = 3

    def _execute(*command):
        sent.append(command[0])
        if command[0] == "FT.INFO":
            raise RuntimeError("Unknown index name")
        return "OK"

    retriever._portal_execute = _execute
    return retriever


@pytest.mark.parametrize("assignment,creates", [("acme", False), ("unassigned", False), ("platform", True), (None, True)])
def test_only_the_platform_creates_the_index(monkeypatch, assignment, creates) -> None:
    monkeypatch.setattr("motet.core.workers.worker_assignment.get_worker_assignment", lambda: assignment)
    sent: list = []
    retriever = _retriever(sent)
    if creates:
        retriever._ensure_index()
        assert sent == ["FT.INFO", "FT.CREATE"]
    else:
        with pytest.raises(RuntimeError, match="platform creates it"):
            retriever._ensure_index()
        assert sent == ["FT.INFO"]


def test_background_helpers_start_real_threads(monkeypatch) -> None:
    """Both background helpers construct WorkerThread with arguments it accepts."""
    import threading

    from motet.core.tenancy import search_indexes

    done = threading.Event()
    monkeypatch.setattr(search_indexes, "ensure_tenant_search_indexes", lambda **kw: done.set())
    search_indexes.ensure_tenant_search_indexes_in_background(embedding_dim=3)
    assert done.wait(5)

    from motet.core.tools.function_discovery_vector_store import FunctionDiscoveryVectorStore

    store = FunctionDiscoveryVectorStore.__new__(FunctionDiscoveryVectorStore)
    store.tenant_id = "acme"
    store._initialized = False
    adopted = threading.Event()

    def _load() -> bool:
        adopted.set()
        store._initialized = True
        return True

    store._load_existing_index = _load
    monkeypatch.setattr("motet.core.workers.concurrency_primitives.worker_sleep", lambda s: None)
    store._adopt_in_background(interval_seconds=0, max_seconds=5)
    assert adopted.wait(5)


def _memory_store(sent):
    from motet.core.memory.valkey_vector_store import ValkeyVectorStore

    store = ValkeyVectorStore.__new__(ValkeyVectorStore)
    store._index_name = "imf_memory_vectors_idx"
    store._key_prefix = "memvec:"
    store._dim = 3
    store._embedding_fn = None
    store._query_embedding_fn = None

    def _execute(*command):
        sent.append((command[0], command[1] if len(command) > 1 else None))
        if command[0] == "FT.INFO":
            raise RuntimeError("Unknown index name")
        return [0]

    store._portal_execute = _execute
    return store


def test_the_boot_drain_reports_every_index_and_never_raises(monkeypatch) -> None:
    from motet.core.distributed import valkey_search
    from motet.core.tenancy import search_indexes

    monkeypatch.setattr(valkey_search, "drain_multi_queues",
                        lambda _client: {"a": "drained", "b": "skipped: fork in progress"})
    assert search_indexes.drain_search_multi_queues(object()) == {"a": "drained", "b": "skipped: fork in progress"}

    def broken(_client):
        raise ConnectionError("valkey down")

    monkeypatch.setattr(valkey_search, "drain_multi_queues", broken)
    assert search_indexes.drain_search_multi_queues(object()) == {}


def test_a_tenant_gets_both_of_its_indexes_and_one_failure_is_reported(monkeypatch) -> None:
    """Provision once created only the artifact index, so a new tenant's facts all failed to save (dev-ovh, 2026-12-17)."""
    from motet.core.memory import valkey_vector_store
    from motet.core.tenancy import search_indexes

    monkeypatch.setattr("motet.core.workers.worker_assignment.get_worker_assignment", lambda: "platform")
    monkeypatch.setattr("motet.core.rag.ensure_tenant_artifact_indexes",
                        lambda tids, **_kw: {t: "ready" for t in tids})
    sent: list = []
    store = _memory_store(sent)
    monkeypatch.setattr(valkey_vector_store, "ValkeyVectorStore", lambda **_kw: store)
    both = {"artifact_index": "ready", "memory_index": "ready"}
    assert search_indexes.create_tenant_indexes(["acme", "globex"], embedding_dim=3) == {"acme": both, "globex": both}
    assert [index for command, index in sent if command == "FT.CREATE"] == [
        "imf_memory_vectors_idx:acme", "imf_memory_vectors_idx:globex"]

    def refused(*_command):
        raise ConnectionError("valkey down")

    store._portal_execute = refused
    assert search_indexes.create_tenant_indexes(["acme"], embedding_dim=3) == {
        "acme": {"artifact_index": "ready", "memory_index": "failed: ConnectionError"}}


def test_a_seat_never_creates_memory_indexes(monkeypatch) -> None:
    monkeypatch.setattr("motet.core.workers.worker_assignment.get_worker_assignment", lambda: "acme")
    sent: list = []
    store = _memory_store(sent)
    store._ensure_tenant_index("acme")
    assert [c for c, _ in sent] == ["FT.INFO"]


def test_tenant_memory_operations_use_only_the_tenant_index(monkeypatch) -> None:
    monkeypatch.setattr("motet.core.workers.worker_assignment.get_worker_assignment", lambda: "acme")
    sent: list = []
    store = _memory_store(sent)
    store._result_cache_enabled = False
    store._embed_cache_enabled = False
    store._query_embedding_fn = lambda _text: [0.0, 0.0, 0.0]
    store.query("notes", top_k=3, tenant_id="acme")
    store.clear_all(tenant_id="acme", principal_id="ada")
    searched = {index for command, index in sent if command == "FT.SEARCH"}
    assert searched == {"imf_memory_vectors_idx:acme"}
    with pytest.raises(ValueError):
        store._index_for(None)  # there is no shared memory index
