"""
Motet - Stored-data migration 0027 tests (MCP managers' catalog sources)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-31

Description:
    A stored ``mcp:<server>`` source (an MCP manager's own publication) is
    tombstoned and applied in every catalog, the platform's included; a
    dry run writes nothing, a bundle's source and a tombstone already
    stored are left alone, a second run is current, and the migration is
    registered after 0026.

Dependencies:
    - motet.core.data_migrations.m0027_mcp_manager_sources
    - motet.core.tools.catalog_publisher: the source intents, stored in a dict here
    - tests.fixtures.memory_redis.MemoryRedis: the keys the scan finds

Usage:
    pytest tests/unit/core/data_migrations/test_m0027_mcp_manager_sources.py -q
"""

from __future__ import annotations

import json

from typing import Any, Dict, List, Optional, Tuple

import pytest

from motet.core.data_migrations import REGISTRY
from motet.core.data_migrations import m0027_mcp_manager_sources as migration
from motet.core.data_migrations.base import MigrationContext
from motet.core.tools import catalog_publisher as publisher
from tests.fixtures.memory_redis import MemoryRedis



def _store_intents_in(redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    """The publisher's structured store over ``redis`` (JSON strings), as the platform scope uses it."""
    monkeypatch.setattr(publisher, "retrieve_structured_data_sync",
                        lambda _svc, key, **_k: json.loads(redis.get(key)) if redis.get(key) else None)
    monkeypatch.setattr(publisher, "store_structured_data_sync",
                        lambda _svc, key, data, **_k: redis.set(key, json.dumps(data)))

@pytest.fixture()
def catalogs(monkeypatch: pytest.MonkeyPatch) -> Tuple[MemoryRedis, List[Tuple[Optional[str], str]]]:
    """acme: a manager's ``mcp:weather``, a bundle source and a stale tombstone; the platform: ``mcp:playwright``."""
    redis = MemoryRedis()
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", lambda *_a, **_k: redis)
    _store_intents_in(redis, monkeypatch)
    for tenant_id, sid, tombstone in (("acme", "mcp:weather", False), ("acme", "bundle:weather", False),
                                      ("acme", "mcp:gone", True), (None, "mcp:playwright", False)):
        publisher.persist_source_intent(tenant_id=tenant_id, source_id=sid, descriptors=[], tombstone=tombstone)
    applied: List[Tuple[Optional[str], str]] = []
    monkeypatch.setattr(publisher, "apply_source_intent",
                        lambda *, tenant_id, source_id: applied.append((tenant_id, source_id)) or {"status": "applied"})
    monkeypatch.setattr(migration, "_catalogs", lambda tenants: list(tenants) if tenants else [None, "acme", "globex"])
    return redis, applied


def test_a_managers_sources_are_tombstoned_in_every_catalog_and_a_second_run_is_current(
    catalogs: Tuple[MemoryRedis, List[Tuple[Optional[str], str]]],
) -> None:
    redis, applied = catalogs
    ctx = MigrationContext(redis=redis, encryption_service=None)

    assert migration.run(ctx, apply=False) == [
        {"store": "discovery_sources", "key": "platform/mcp:playwright", "status": "would_tombstone"},
        {"store": "discovery_sources", "key": "acme/mcp:weather", "status": "would_tombstone"},
        {"store": "discovery_sources", "key": "globex", "status": "current"},
    ]
    assert applied == [] and not publisher.load_source_intent("acme", "mcp:weather").get("tombstone")

    rows = migration.run(ctx, apply=True)
    assert [(r["key"], r.get("applied")) for r in rows if r["status"] == "tombstoned"] == [
        ("platform/mcp:playwright", "applied"), ("acme/mcp:weather", "applied")]
    assert applied == [(None, "mcp:playwright"), ("acme", "mcp:weather")]
    assert publisher.load_source_intent("acme", "mcp:weather")["tombstone"] is True
    assert not publisher.load_source_intent("acme", "bundle:weather").get("tombstone")  # the bundle's stays

    assert {r["status"] for r in migration.run(ctx, apply=True)} == {"current"}


def test_a_tombstone_whose_apply_fails_stays_stored(catalogs: Tuple[MemoryRedis, List[Tuple[Optional[str], str]]],
                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    redis, _ = catalogs

    def _down(**_k: Any) -> Dict[str, Any]:
        raise ConnectionError("embedding endpoint down")

    monkeypatch.setattr(publisher, "apply_source_intent", _down)
    rows = migration.run(MigrationContext(redis=redis, encryption_service=None, tenants=["acme"]), apply=True)
    assert rows == [{"store": "discovery_sources", "key": "acme/mcp:weather", "status": "tombstoned",
                     "applied": "pending: ConnectionError: embedding endpoint down"}]
    assert publisher.load_source_intent("acme", "mcp:weather")["tombstone"] is True  # a rebuild leaves it out


def test_it_is_registered_after_0026() -> None:
    ids = [m.id for m in REGISTRY]
    assert ids.index(migration.MIGRATION_ID) == ids.index("0026_project_shared_files_index") + 1
