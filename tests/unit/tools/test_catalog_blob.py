"""
Motet - Platform discovery catalog blob (unit)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-07

Description:
    The platform catalog reaches a tenant's seats as one versioned blob.
    A search over the blob (platform tools, in memory) and the tenant's own
    index (its tools) ranks exactly as one index holding both did, through
    both halves and the fusion; the blob round-trips through its wire
    format with the platform catalog's live bundle sources; a seat loads a new version once and keeps a version it holds;
    every key a tenant store reads for the blob is its tenant's; and the
    in-memory half searches 2,000 platform tools in microseconds.

Dependencies:
    - motet.core.tools.catalog_blob / function_discovery_vector_store: the blob and the store's search
    - tests.fixtures.memory_redis / plane_guard: the keyspace and the plane check

Usage:
    pytest tests/unit/tools/test_catalog_blob.py -q
"""

from __future__ import annotations

import math
import time
from array import array
from typing import Any, Dict, List, Sequence, Tuple

import pytest

from motet.core.tools import catalog_blob
from motet.core.tools.function_discovery_vector_store import FunctionDiscoveryVectorStore
from tests.fixtures.memory_redis import MemoryRedis
from tests.fixtures.plane_guard import PlaneGuard

pytestmark = pytest.mark.unit

DIM = 4


def _tool(name: str, description: str, **extra: Any) -> Dict[str, Any]:
    return {"type": "tool", "tool_name": name, "description": description, "keywords": [], **extra}


# A small fixed catalog: the platform's built-ins and one tenant's own tools, each with its vector.
PLATFORM: Dict[str, Tuple[Dict[str, Any], List[float]]] = {
    "tool:core.current_time": (_tool("core.current_time", "the current date and time"), [1.0, 0.1, 0.0, 0.0]),
    "tool:core.http_get": (_tool("core.http_get", "fetch a web page over http"), [0.1, 1.0, 0.2, 0.0]),
    "tool:core.memory_store": (_tool("core.memory_store", "remember a fact about the person"), [0.0, 0.2, 1.0, 0.1]),
    "tool:core.tools_search": (_tool("core.tools_search", "find a tool for a task"), [0.3, 0.3, 0.3, 0.3]),
}
TENANT: Dict[str, Tuple[Dict[str, Any], List[float]]] = {
    "tool:shop.order_status": (_tool("shop.order_status", "the status of a web shop order"), [0.2, 0.9, 0.0, 0.4]),
    "tool:shop.refund": (_tool("shop.refund", "refund an order"), [0.0, 0.1, 0.1, 1.0]),
}
QUERIES = {
    "what time is it": [0.9, 0.2, 0.0, 0.1],
    "fetch the web page of my shop order": [0.1, 1.0, 0.1, 0.3],
    "remember that I like tea": [0.0, 0.1, 1.0, 0.0],
}


def _cosine_distance(a: Sequence[float], b: Sequence[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    return 1.0 - dot / (math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b)))


class _ExactIndex:
    """A search index answering KNN exactly, as the Valkey index does for a catalog this small."""

    def __init__(self, docs: Dict[str, Tuple[Dict[str, Any], List[float]]]) -> None:
        self._docs = {doc_id: vector for doc_id, (_entry, vector) in docs.items()}

    def embed_query(self, text: str) -> List[float]:
        return QUERIES[text]

    def query(self, *, query_texts: List[str], n_results: int, **_: Any) -> Dict[str, List[List[Any]]]:
        query = self.embed_query(query_texts[0])
        ranked = sorted((_cosine_distance(query, v), doc_id) for doc_id, v in self._docs.items())[:n_results]
        return {"ids": [[doc_id for _d, doc_id in ranked]], "distances": [[d for d, _id in ranked]]}


def _store(tmp_path: Any, entries: Dict[str, Tuple[Dict[str, Any], List[float]]]) -> FunctionDiscoveryVectorStore:
    store = FunctionDiscoveryVectorStore(persist_dir=str(tmp_path), embedding_dim=DIM, tenant_id="acme",
                                         embedding_model="test-model")
    store._hybrid_retriever = _ExactIndex(entries)  # type: ignore[assignment]
    store._id_to_entry = {doc_id: dict(entry) for doc_id, (entry, _v) in entries.items()}
    store._initialized = True
    return store


def _platform_catalog(redis: MemoryRedis) -> None:
    redis.set(catalog_blob.PLATFORM_MANIFEST_KEY, FunctionDiscoveryVectorStore._encode_manifest({
        "embedding_model": "test-model", "entry_schema_version": FunctionDiscoveryVectorStore._ENTRY_SCHEMA_VERSION,
        "index_name": "imf_function_discovery_idx", "index_version": len(PLATFORM),
        "id_to_entry": {doc_id: entry for doc_id, (entry, _v) in PLATFORM.items()},
    }))
    for doc_id, (_entry, vector) in PLATFORM.items():
        redis.hset(f"motet:fd:{doc_id}", mapping={"doc_id": doc_id, "embedding": array("f", vector).tobytes()})


@pytest.fixture()
def keyspace(monkeypatch: pytest.MonkeyPatch) -> MemoryRedis:
    """One keyspace for the platform's binary client and a seat's portal client."""
    from motet.core.tools import catalog_publisher as publisher

    redis = MemoryRedis()
    stored: Dict[str, Dict[str, Any]] = {}
    for name in ("get_sync_binary_redis_client", "get_portal_redis_client", "get_sync_redis_client"):
        monkeypatch.setattr(f"motet.core.distributed.redis_manager.{name}", lambda *_a, **_k: redis)
    monkeypatch.setattr(publisher, "retrieve_structured_data_sync", lambda _svc, key, **_k: stored.get(key))
    monkeypatch.setattr(publisher, "store_structured_data_sync",
                        lambda _svc, key, data, **_k: stored.__setitem__(key, dict(data)))
    _platform_catalog(redis)
    for sid, descriptors, tombstone in (("bundle:get-news", [{"kind": "command", "name": "get-news.fetch"},
                                                             {"kind": "workflow", "name": "get-news.digest"}], False),
                                        ("bundle:gone", [{"kind": "tool", "name": "gone.tool"}], True),
                                        ("builtin:core", [], False)):
        publisher.persist_source_intent(tenant_id=None, source_id=sid, descriptors=descriptors, tombstone=tombstone)
        redis.set(publisher.source_intent_key(None, sid), "1")  # the key the scan finds
    prepared = catalog_blob.prepare_platform_blob()
    assert prepared is not None
    catalog_blob.copy_blob_to_tenants(["acme"])
    return redis


def _names(results: List[Dict[str, Any]]) -> List[str]:
    return [r["name"] for r in results]


@pytest.mark.parametrize("query", sorted(QUERIES))
def test_the_blob_and_the_tenant_index_rank_as_one_index_of_both_did(tmp_path: Any, keyspace: MemoryRedis,
                                                                      query: str) -> None:
    one_index = _store(tmp_path / "before", {**PLATFORM, **TENANT})
    blob_and_index = _store(tmp_path / "after", TENANT)
    blob_and_index.refresh_catalog_blob(force=True)

    assert blob_and_index._catalog_blob is not None and set(blob_and_index._id_to_entry) == set(TENANT)
    before = one_index.search_functions(query, top_k=6)
    after = blob_and_index.search_functions(query, top_k=6)
    assert _names(after) == _names(before)
    assert [round(r["similarity_score"], 9) for r in after] == [round(r["similarity_score"], 9) for r in before]


def test_the_blob_round_trips_and_its_version_follows_its_content(keyspace: MemoryRedis) -> None:
    built = catalog_blob.build_platform_blob(keyspace)
    assert built is not None
    decoded = catalog_blob.decode_blob(catalog_blob.encode_blob(built))
    assert (decoded.version, decoded.ids, decoded.dim, decoded.entries) == (built.version, built.ids, DIM, built.entries)
    assert all(entry["origin"] == "platform" for entry in decoded.entries.values())
    # The live platform bundle sources ride along, commands and tools only; a tombstone does not.
    assert decoded.sources == {"bundle:get-news": [{"kind": "command", "name": "get-news.fetch"}]}
    again = catalog_blob.build_platform_blob(keyspace)
    assert again is not None and again.version == built.version  # unchanged catalog, same version
    keyspace.hset("motet:fd:tool:core.http_get", "embedding", array("f", [0.0, 1.0, 0.0, 0.0]).tobytes())
    changed = catalog_blob.build_platform_blob(keyspace)
    assert changed is not None and changed.version != built.version
    with pytest.raises(ValueError):
        catalog_blob.decode_blob(b"not a blob")


def test_a_seat_loads_a_new_version_once_and_keeps_one_it_holds(tmp_path: Any, keyspace: MemoryRedis,
                                                                monkeypatch: pytest.MonkeyPatch) -> None:
    reads: List[str] = []
    real_get = keyspace.get
    monkeypatch.setattr(keyspace, "get", lambda key: reads.append(key) or real_get(key))
    store = _store(tmp_path, TENANT)
    first = store.refresh_catalog_blob(force=True)
    store.refresh_catalog_blob()  # within the recheck window: no read at all
    store.refresh_catalog_blob(force=True)  # same version: the version key only
    assert reads.count(catalog_blob.tenant_blob_key("acme")) == 1

    keyspace.hset("motet:fd:tool:core.http_get", "embedding", array("f", [0.0, 1.0, 0.0, 0.0]).tobytes())
    prepared = catalog_blob.prepare_platform_blob()
    assert prepared is not None and prepared.version != first
    catalog_blob.copy_blob_to_tenants(["acme"])
    assert store.refresh_catalog_blob(force=True) == prepared.version
    assert reads.count(catalog_blob.tenant_blob_key("acme")) == 2  # loaded once more, for the new version
    assert catalog_blob.current_platform_version() == prepared.version


def test_a_tenant_stores_blob_reads_are_all_its_tenants_keys(tmp_path: Any, keyspace: MemoryRedis,
                                                             monkeypatch: pytest.MonkeyPatch) -> None:
    guard = PlaneGuard(keyspace)
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_portal_redis_client", lambda *_a, **_k: guard)
    store = _store(tmp_path, TENANT)
    store.refresh_catalog_blob(force=True)
    store.search_functions("what time is it", top_k=3)
    assert guard.violations == []
    assert guard.planes_seen() == {"tenant:acme"}


def test_the_in_memory_half_searches_two_thousand_tools_in_microseconds() -> None:
    import numpy as np

    rng = np.random.default_rng(7)
    n, dim = 2000, 768
    vectors = rng.standard_normal((n, dim)).astype(np.float32)
    blob = catalog_blob.CatalogBlob(version="v", embedding_model="m", dim=dim, ids=[f"tool:t{i}" for i in range(n)],
                                    entries={}, vectors=vectors.tobytes())
    query = list(vectors[42])
    assert blob.search(query, 60)[0][0] == "tool:t42"  # warms the normalized matrix
    # The fastest of five rounds: a loaded machine (the suite runs in parallel) slows some rounds, not the code.
    runs, rounds = 40, []
    for _ in range(5):
        started = time.perf_counter()
        for _ in range(runs):
            blob.search(query, 60)
        rounds.append((time.perf_counter() - started) / runs * 1e6)
    per_search_us = min(rounds)
    assert per_search_us < 1000, f"{per_search_us:.0f} us per search (rounds {[round(r) for r in rounds]})"


@pytest.mark.parametrize("model,dim", [("another-model", DIM), ("test-model", DIM + 1)], ids=["model", "dimension"])
def test_a_blob_from_another_embedding_is_kept_out_of_the_vector_half(tmp_path: Any, keyspace: MemoryRedis,
                                                                       model: str, dim: int) -> None:
    store = _store(tmp_path, TENANT)
    store.refresh_catalog_blob(force=True)
    held = store._catalog_blob
    store._catalog_blob = catalog_blob.CatalogBlob(
        version="other", embedding_model=model, dim=dim, ids=held.ids, entries=held.entries,
        vectors=held.vectors if dim == DIM else b"\0" * (4 * dim * len(held.ids)))
    results = store.search_functions("what time is it", top_k=6)  # a mismatched blob must not raise
    vector_ids = store._vector_half(store._hybrid_retriever.query(query_texts=["what time is it"], n_results=6),
                                    "what time is it", 6)
    assert set(vector_ids) <= set(TENANT)  # only the tenant index's KNN
    assert results  # the keyword half still ranks the platform entries
    assert store._blob_mismatch_logged == "other"


def test_a_seat_keeps_the_blob_it_holds_when_the_tenants_copy_is_gone(tmp_path: Any, keyspace: MemoryRedis) -> None:
    store = _store(tmp_path, TENANT)
    version = store.refresh_catalog_blob(force=True)
    keyspace.delete(catalog_blob.tenant_blob_key("acme"), catalog_blob.tenant_blob_version_key("acme"))
    assert store.refresh_catalog_blob(force=True) == version
    assert store._catalog_blob is not None and store._catalog_blob.version == version


def test_a_tenant_copy_left_behind_is_repaired_by_the_copies_reconcile(keyspace: MemoryRedis) -> None:
    from motet.core.tenancy import platform_copies

    keyspace.sadd("motet:tenant:index", "acme", "globex")
    keyspace.set(catalog_blob.tenant_blob_version_key("globex"), "stale")  # a write that stopped halfway
    report = platform_copies.reconcile_copies(redis=keyspace)
    assert "fd_blob" in report["refreshed"]["globex"] and "acme" not in report["refreshed"]
    assert catalog_blob.tenant_copy_version("globex") == catalog_blob.current_platform_version()
    assert keyspace.get(catalog_blob.tenant_blob_key("globex")) == keyspace.get(catalog_blob.PLATFORM_BLOB_KEY)
