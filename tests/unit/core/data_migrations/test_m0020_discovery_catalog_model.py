"""
Motet - Tests: stored-data migration 0020 (discovery catalogs at the catalog model's dimension)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-03

Description:
    A catalog whose index is at another dimension is cleared and rebuilt
    (the platform's first, a tenant's with the platform copied in); one at
    the model's dimension is current; a dry run changes nothing; a
    tenant-limited run leaves the platform catalog alone; the migration is
    registered after 0019.

Dependencies:
    - fakes for the index listing, the live dimension and the publisher

Usage:
    pytest tests/unit/core/data_migrations/test_m0020_discovery_catalog_model.py -q

Notes:
    - The rebuild itself (``clear_all``, ``materialize_tenant_catalog``,
      ``rebuild_catalog``) is replaced by fakes that record the order.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from motet.core.data_migrations import REGISTRY
from motet.core.data_migrations import m0020_discovery_catalog_model as migration
from motet.core.data_migrations.base import MigrationContext

pytestmark = pytest.mark.unit


class _Redis:
    def __init__(self, indexes: List[str]) -> None:
        self.indexes = indexes

    def execute_command(self, *args: Any) -> Any:
        assert args == ("FT._LIST",)
        return [n.encode() for n in self.indexes]


def _world(monkeypatch, live: Dict[str, int]):
    calls: List[tuple] = []
    monkeypatch.setattr(migration, "model_dimension", lambda: 768)
    monkeypatch.setattr(migration, "live_dimension", lambda redis, index: live.get(index))

    class _Retriever:
        def clear_all(self) -> None:
            calls.append(("clear", current_scope[0]))

    current_scope: List[Any] = [None]

    def open_store(scope):
        current_scope[0] = scope
        store = SimpleNamespace(writer_lock_key=f"lock:{scope}", _id_to_entry={"a": {}, "b": {}})
        store._initialize_hybrid_retriever = lambda: None
        store._hybrid_retriever = _Retriever()
        return store

    def rebuild(scope, *, store):
        calls.append(("rebuild", scope))
        return {"builtin:core": {}, "mcp:x": {}}

    publisher = SimpleNamespace(open_discovery_store=open_store, rebuild_catalog=rebuild)
    monkeypatch.setitem(__import__("sys").modules, "motet.core.tools.catalog_publisher", publisher)
    import motet.core.tools as tools_pkg
    monkeypatch.setattr(tools_pkg, "catalog_publisher", publisher, raising=False)
    tenant_catalog = SimpleNamespace(
        base_index_name=lambda: "imf_function_discovery_idx",
        tenant_index_name=lambda t: f"imf_function_discovery_idx_{t}",
        materialize_tenant_catalog=lambda tenant, embedding_dim: calls.append(("materialize", tenant, embedding_dim)),
        refresh_tenant_catalogs=lambda embedding_dim: calls.append(("refresh_tenants", embedding_dim)),
    )
    monkeypatch.setitem(__import__("sys").modules, "motet.core.tools.tenant_catalog", tenant_catalog)
    monkeypatch.setattr("motet.core.distributed.redis_manager.acquire_distributed_lock_sync",
                        lambda *a, **k: SimpleNamespace(release_sync=lambda: None))
    redis = _Redis(["imf_function_discovery_idx", "imf_function_discovery_idx_acme", "imf_function_discovery_idx_examples",
                    "imf_memory_vectors_idx:acme"])
    return redis, calls


def test_a_dry_run_names_the_catalogs_to_rebuild_and_changes_nothing(monkeypatch) -> None:
    redis, calls = _world(monkeypatch, {"imf_function_discovery_idx": 384, "imf_function_discovery_idx_acme": 384,
                                        "imf_function_discovery_idx_examples": 768})
    reports = {r["key"]: r for r in migration.run(MigrationContext(redis=redis, redis_binary=redis, encryption_service=None), apply=False)}
    assert reports["imf_function_discovery_idx"]["status"] == "would_rebuild" and reports["imf_function_discovery_idx"]["from_dim"] == 384
    assert reports["imf_function_discovery_idx_examples"]["status"] == "current"
    assert calls == []


def test_an_apply_rebuilds_the_platform_first_gives_every_tenant_its_blob_then_each_tenant(monkeypatch) -> None:
    redis, calls = _world(monkeypatch, {"imf_function_discovery_idx": 384, "imf_function_discovery_idx_acme": 384,
                                        "imf_function_discovery_idx_examples": 768})
    reports = {r["key"]: r for r in migration.run(MigrationContext(redis=redis, redis_binary=redis, encryption_service=None), apply=True)}
    assert reports["imf_function_discovery_idx"]["status"] == "rebuilt" and reports["imf_function_discovery_idx"]["sources"] == 2
    assert reports["imf_function_discovery_idx_acme"]["status"] == "rebuilt"
    assert calls == [("clear", None), ("rebuild", None), ("refresh_tenants", 768),
                     ("clear", "acme"), ("materialize", "acme", 768), ("rebuild", "acme")]


def test_a_tenant_limited_run_leaves_the_platform_catalog_alone(monkeypatch) -> None:
    redis, calls = _world(monkeypatch, {"imf_function_discovery_idx": 384, "imf_function_discovery_idx_acme": 384})
    reports = migration.run(MigrationContext(redis=redis, redis_binary=redis, encryption_service=None, tenants=["acme"]), apply=True)
    assert [r["key"] for r in reports] == ["imf_function_discovery_idx_acme"]
    assert ("clear", None) not in calls


def test_it_is_registered_after_0019() -> None:
    ids = [m.id for m in REGISTRY]
    assert ids.index("0020_discovery_catalog_model") == ids.index("0019_vector_transform") + 1
