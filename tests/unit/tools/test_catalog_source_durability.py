"""
Motet - Catalog source intents survive a lost Valkey (unit)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-12

Description:
    A tenant's function-discovery source intents are change-logged with
    their write (family ``catalog_source``) and come back from a rebuild;
    the platform's are not logged. After a tenant's rows are restored its
    catalog is rebuilt from the intents when it lacks their documents. The
    one-off republish writes a tenant's own installs' sources from the
    install records (shared platform installs reach it in the blob) and is
    refused during a cutover.

Dependencies:
    - motet.core.tools.catalog_publisher / motet.core.records: the code under test
    - tests.fixtures.memory_redis: the keyspace

Usage:
    pytest tests/unit/tools/test_catalog_source_durability.py -q
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from motet.core.records import change_log
from motet.core.tools import catalog_publisher as publisher
from tests.fixtures.memory_redis import MemoryRedis

pytestmark = pytest.mark.unit


@pytest.fixture
def redis(monkeypatch: pytest.MonkeyPatch) -> MemoryRedis:
    client = MemoryRedis()
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", lambda *_a, **_k: client)
    monkeypatch.setattr(publisher, "retrieve_structured_data_sync",
                        lambda _svc, key, format_type="json_string": json.loads(client.get(key) or "null"))
    monkeypatch.setattr(publisher, "store_structured_data_sync",
                        lambda _svc, key, data, format_type="json_string": client.set(key, json.dumps(data)))
    return client


def _stream_rows(redis: MemoryRedis, tenant: str) -> List[Dict[str, Any]]:
    return [fields for _id, fields in redis.xrange(change_log.stream_key(tenant))]


def test_a_tenants_source_intent_is_change_logged_and_the_platforms_is_not(redis: MemoryRedis) -> None:
    publisher.persist_source_intent(tenant_id="acme", source_id="bundle:shop", descriptors=[{"name": "shop.buy"}])
    publisher.mark_source_applied(tenant_id="acme", source_id="bundle:shop", revision=1)
    publisher.persist_source_intent(tenant_id=None, source_id="builtin:core", descriptors=[{"name": "core.help"}])
    rows = _stream_rows(redis, "acme")
    assert [(r["family"], r["key"]) for r in rows] == [("catalog_source", "function_discovery:source:bundle:shop")] * 2
    assert json.loads(json.loads(rows[-1]["value"]))["status"] == "applied"
    assert not redis.exists(change_log.stream_key("platform"))


def test_a_rebuild_brings_a_tenants_source_intents_back(redis: MemoryRedis, monkeypatch) -> None:
    from tests.unit.core.test_records_durability import _lose_and_rebuild

    publisher.persist_source_intent(tenant_id="acme", source_id="bundle:shop", descriptors=[{"name": "shop.buy"}])
    counts = _lose_and_rebuild(redis, "acme")
    intent = json.loads(redis.get("acme:function_discovery:source:bundle:shop"))
    assert counts["restored"] >= 1 and intent["descriptors"] == [{"name": "shop.buy"}]


def test_a_catalog_missing_a_sources_documents_is_rebuilt_under_its_lock(monkeypatch) -> None:
    store = SimpleNamespace(writer_lock_key="acme:lock:function_discovery:index_writer")
    calls: List[str] = []
    monkeypatch.setattr(publisher, "open_discovery_store", lambda tid: store)
    monkeypatch.setattr(publisher, "sources_missing_from_catalog", lambda tid, store: {"bundle:shop": 3})
    monkeypatch.setattr(publisher, "acquire_distributed_lock_sync",
                        lambda *_a, **_k: SimpleNamespace(release_sync=lambda: calls.append("released")))
    monkeypatch.setattr(publisher, "rebuild_catalog", lambda tid, store: calls.append("rebuilt") or {"bundle:shop": {}})
    assert publisher.rebuild_catalog_if_missing("acme") == {"status": "rebuilt", "sources_missing": {"bundle:shop": 3},
                                                            "sources": 1}
    assert calls == ["rebuilt", "released"]
    monkeypatch.setattr(publisher, "sources_missing_from_catalog", lambda tid, store: {})
    assert publisher.rebuild_catalog_if_missing("acme") == {"status": "whole"}


def test_a_restore_rebuilds_the_tenants_catalog_after_its_rows(monkeypatch) -> None:
    from motet.core.records import tenant_restore

    order: List[str] = []
    monkeypatch.setattr("motet.core.cost.budget_record.rebuild_budget_counters", lambda *a, **k: None)
    monkeypatch.setattr("motet.core.records.change_log.rebuild_if_lost",
                        lambda redis, conn, tid, before: order.append("rows") or {"restored": 2})
    monkeypatch.setattr("motet.core.devices.registry.reconcile_device_locators", lambda *a, **k: None)
    monkeypatch.setattr(publisher, "rebuild_catalog_if_missing",
                        lambda tid, lock_owner="": order.append("catalog") or {"status": "rebuilt"})

    class _Cur:
        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return None

    conn = SimpleNamespace(cursor=lambda: _Cur())
    rebuilt = tenant_restore.restore_tenant_records(object(), conn, "acme", ensure_indexes=lambda: None)
    assert order == ["rows", "catalog"] and rebuilt == {"restored": 2, "catalog": "rebuilt"}

    # The platform's own tenants have no catalog of their own: none is opened for them.
    for own in ("platform", "discovery-tenant"):
        order.clear()
        rebuilt = tenant_restore.restore_tenant_records(object(), conn, own, ensure_indexes=lambda: None)
        assert order == ["rows"] and rebuilt == {"restored": 2, "catalog": "none"}


def test_republish_writes_only_the_tenants_own_installs_and_drops_a_stale_marker(monkeypatch) -> None:
    from motet.core.bundles import bundle_discovery, deploy

    entries = [
        {"bundle_id": "shop", "bundle_version": "v2", "tenant_ids": ["acme"], "shared": False, "owner": "acme"},
        {"bundle_id": "notes", "bundle_version": "v1", "tenant_ids": ["platform"], "shared": True, "owner": "platform"},
    ]
    monkeypatch.setattr("motet.core.bundles.registry_views.entries", lambda redis, tid: entries)
    monkeypatch.setattr(bundle_discovery, "has_source", lambda scope, bid: False)
    monkeypatch.setattr(deploy, "entry_discovery", lambda redis, bid, entry: ({}, [{"name": f"{bid}.tool"}]))
    published: List[Any] = []
    monkeypatch.setattr(bundle_discovery, "publish_version",
                        lambda redis, scope, bid, version, descriptors, **k: published.append((scope, bid, version,
                                                                                               descriptors)) or "published")
    redis = MemoryRedis()
    redis.hset(bundle_discovery.versions_key("acme"), mapping={"shop": "v2"})
    assert deploy.republish_tenant_discovery(redis, "acme") == {"shop": "published"}
    assert published == [("acme", "shop", "v2", [{"name": "shop.tool"}])]
    assert not redis.hget(bundle_discovery.versions_key("acme"), "shop")
