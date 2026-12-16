"""
Motet - Discovery Catalog Rebuild Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-03

Description:
    A discovery catalog is its stored sources (a tenant's own; the
    platform's entries reach its seats as the platform blob).
    ``rebuild_catalog`` makes it from those, skipping
    tombstoned sources and marking each source applied; a publish into a
    catalog with no current manifest rebuilds it instead of publishing one
    source over an empty catalog (dev-ovh 2026-10-18: an entry schema bump
    left each tenant catalog holding one MCP service);
    ``sources_missing_from_catalog`` names the sources a manifest lacks
    documents of; migration 0008 rebuilds exactly the catalogs that lack
    some.

Dependencies:
    - motet.core.tools.catalog_publisher: rebuild_catalog, apply_source_intent,
      stored_source_ids, sources_missing_from_catalog
    - motet.core.data_migrations.m0008_discovery_catalog_sources
    - tests.fixtures.memory_redis.MemoryRedis: the source intent keys

Usage:
    pytest tests/unit/tools/test_catalog_rebuild.py -q

Notes:
    - The store is built with __new__ over a recording retriever, as in
      test_catalog_publisher.py; source intents live in a dict.
"""

from __future__ import annotations

import json

from typing import Any, Dict, List, Optional

import pytest

from motet.core.data_migrations import m0008_discovery_catalog_sources as migration
from motet.core.data_migrations.base import MigrationContext
from motet.core.tools import catalog_publisher as publisher
from motet.core.tools.function_discovery_vector_store import FunctionDiscoveryVectorStore
from tests.fixtures.memory_redis import MemoryRedis



class _Retriever:
    def __init__(self) -> None:
        self.added: List[str] = []

    def add_documents_batch(self, documents: List[str], *, doc_ids: List[str], mode: str) -> None:
        self.added.extend(doc_ids)

    def remove_documents_batch(self, doc_ids: List[str]) -> None:
        pass


def _store(tenant_id: Optional[str] = "acme") -> FunctionDiscoveryVectorStore:
    store = FunctionDiscoveryVectorStore.__new__(FunctionDiscoveryVectorStore)
    store.tenant_id = tenant_id
    store._initialized = True
    store._index_version = 0
    store._id_to_entry = {"tool:mcp.weather.get": {"source_id": "bundle:weather"}}  # what a wiped catalog kept
    store._removed_doc_ids = set()
    store._hybrid_retriever = _Retriever()
    store.embedding_model = "test-model"
    store._embedding_dim = 8
    store._redis_client = None
    store._valkey = lambda: None  # type: ignore[method-assign]
    store.saved: List[bool] = []

    def _init() -> None:
        store._hybrid_retriever = _Retriever()

    store._initialize_hybrid_retriever = _init  # type: ignore[method-assign]
    store._save_manifest = lambda *a, authoritative=False, **k: store.saved.append(authoritative)  # type: ignore[method-assign]
    return store


def _tool(name: str) -> Dict[str, Any]:
    return {"kind": "tool", "name": name, "description": f"{name} does a thing", "scope_keys": ["*:*:*:*"]}



def _store_intents_in(redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    """The publisher's structured store over ``redis`` (JSON strings), as the platform scope uses it."""
    monkeypatch.setattr(publisher, "retrieve_structured_data_sync",
                        lambda _svc, key, **_k: json.loads(redis.get(key)) if redis.get(key) else None)
    monkeypatch.setattr(publisher, "store_structured_data_sync",
                        lambda _svc, key, data, **_k: redis.set(key, json.dumps(data)))

@pytest.fixture()
def intents(monkeypatch: pytest.MonkeyPatch) -> Dict[str, Dict[str, Any]]:
    """Source intents by key, as the publisher stores them; acme has a bundle, an MCP service and a tombstone."""
    redis = MemoryRedis()
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", lambda *_a, **_k: redis)
    _store_intents_in(redis, monkeypatch)
    for sid, descriptors, tombstone in (("bundle:shop", [_tool("shop.table_tool")], False),
                                        ("bundle:weather", [_tool("mcp.weather.get")], False),
                                        ("bundle:gone", [_tool("gone.tool")], True)):
        publisher.persist_source_intent(tenant_id="acme", source_id=sid, descriptors=descriptors, tombstone=tombstone)
    return {key: json.loads(redis.get(key)) for key in redis.scan_iter(match="acme:function_discovery:source:*")}


def test_the_stored_sources_are_the_scanned_intent_keys(intents: Dict[str, Dict[str, Any]]) -> None:
    assert publisher.stored_source_ids("acme") == ["bundle:gone", "bundle:shop", "bundle:weather"]
    assert publisher.stored_source_ids("globex") == []


def test_a_tenant_rebuild_is_every_live_source_and_no_platform_entry(intents: Dict[str, Dict[str, Any]]) -> None:
    store = _store()
    rebuilt = publisher.rebuild_catalog("acme", store=store)
    assert sorted(rebuilt) == ["bundle:shop", "bundle:weather"]  # the tombstone stays out
    # The platform's entries reach the tenant's seats as the platform blob, not in its catalog.
    assert set(store._id_to_entry) == {"tool:shop.table_tool", "tool:mcp.weather.get"}
    assert store.saved[-1] is True  # the rebuilt set replaces what was published
    for sid in ("bundle:shop", "bundle:weather"):
        assert publisher.load_source_intent("acme", sid)["status"] == "applied"


def test_a_publish_into_a_catalog_without_a_current_manifest_rebuilds_it(
    intents: Dict[str, Dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _store()
    store._load_existing_index = lambda *a, **k: False  # type: ignore[method-assign]

    class _Lock:
        def release_sync(self) -> None:
            pass

    monkeypatch.setattr(publisher, "acquire_distributed_lock_sync", lambda *a, **k: _Lock())
    monkeypatch.setattr(FunctionDiscoveryVectorStore, "writer_lock_key", property(lambda self: "lock"))
    publisher.persist_source_intent(tenant_id="acme", source_id="bundle:weather", descriptors=[_tool("mcp.weather.get")])
    answer = publisher.apply_source_intent(tenant_id="acme", source_id="bundle:weather", store=store)
    assert answer["status"] == "rebuilt" and answer["sources"] == 2
    assert "tool:shop.table_tool" in store._id_to_entry  # not only the source that was published


def test_the_sources_a_catalog_lacks_and_migration_0008(intents: Dict[str, Dict[str, Any]],
                                                        monkeypatch: pytest.MonkeyPatch) -> None:
    store = _store()
    assert publisher.sources_missing_from_catalog("acme", store=store) == {"bundle:shop": 1}
    store._shared_manifest_key = "acme:function_discovery:manifest"
    monkeypatch.setattr(FunctionDiscoveryVectorStore, "writer_lock_key", property(lambda self: "lock"))
    monkeypatch.setattr(publisher, "open_discovery_store", lambda scope: store)
    rebuilt: List[Optional[str]] = []
    monkeypatch.setattr(publisher, "rebuild_catalog", lambda scope, *, store: rebuilt.append(scope) or {"bundle:shop": {}})

    class _Lock:
        def release_sync(self) -> None:
            pass

    monkeypatch.setattr("motet.core.distributed.redis_manager.acquire_distributed_lock_sync", lambda *a, **k: _Lock())
    redis = MemoryRedis()
    redis.sadd("motet:tenant:index", "acme")  # the migration passes over the known tenants
    redis.set("acme:function_discovery:source:bundle:shop", "1")
    redis.set("motet:function_discovery:source:bundle:platform-thing", "1")
    assert migration.catalog_scopes(redis) == ["acme", None]
    assert migration.catalog_scopes(redis, ["acme"]) == ["acme"]
    ctx = MigrationContext(redis=redis, encryption_service=None, tenants=["acme"])
    planned = migration.run(ctx, apply=False)
    assert [(r["tenant_id"], r["status"], r["sources_missing"]) for r in planned] == [
        ("acme", "would_rebuild", {"bundle:shop": 1})]
    assert rebuilt == []
    applied = migration.run(ctx, apply=True)
    assert applied[0]["status"] == "rebuilt" and rebuilt == ["acme"]


def test_migration_0008_is_registered_after_0007() -> None:
    from motet.core.data_migrations import REGISTRY

    ids = [m.id for m in REGISTRY]
    assert ids.index(migration.MIGRATION_ID) == ids.index("0007_global_surfaces_dropped") + 1
