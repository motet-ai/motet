"""
Motet - Copies, scans and passes over the fleet's tenants (unit)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-04

Description:
    The periodic and per-write work that goes one tenant at a time: the
    device token locators' full reconcile (gated, batched), a scan limited
    to the tenants a caller names, the platform catalog refresh that skips
    a tenant already at the blob's version and runs outside the catalog
    writer lock, a bundle seat's blob loaded once per version, and the
    tenantless command-meta lookup reading every tenant in one round trip.

Dependencies:
    - motet.core.devices.registry, motet.core.tenancy.tenant_projection,
      motet.core.tools.tenant_catalog / catalog_publisher, motet.core.bundles.tenant_proxies,
      motet.core.distributed.redis_command_data_manager
    - tests.fixtures.memory_redis: the keyspace

Usage:
    pytest tests/unit/core/test_tenant_copies_and_scans.py -q
"""

from __future__ import annotations

import base64
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from tests.fixtures.memory_redis import MemoryRedis

pytestmark = pytest.mark.unit

TENANT = "acme"


@pytest.fixture
def redis(monkeypatch: pytest.MonkeyPatch) -> MemoryRedis:
    client = MemoryRedis()
    client.sadd("motet:tenant:index", TENANT, "globex")
    for target in ("get_sync_redis_client", "get_portal_redis_client", "get_sync_binary_redis_client"):
        monkeypatch.setattr(f"motet.core.distributed.redis_manager.{target}", lambda *_a, **_k: client)
    return client


def test_the_full_locator_reconcile_runs_once_per_window_and_a_restore_is_never_gated(redis: MemoryRedis) -> None:
    from motet.core.devices.registry import DeviceRegistry, reconcile_device_locators

    DeviceRegistry(client=redis).register(principal_id="alice", tenant_id=TENANT, device_name="laptop",
                                          public_key=base64.b64encode(b"\x01" * 32).decode())
    redis.set("motet:device_registry:token:feed", TENANT)  # no device row names it
    assert reconcile_device_locators(redis)["dropped"] == 1
    redis.set("motet:device_registry:token:feed2", TENANT)
    assert reconcile_device_locators(redis) == {"written": 0, "dropped": 0, "skipped": 1}
    assert redis.exists("motet:device_registry:token:feed2")  # left for the next window
    assert "skipped" not in reconcile_device_locators(redis, tenant_ids=[TENANT])


def test_a_scan_limited_to_named_tenants_reads_no_other(redis: MemoryRedis) -> None:
    from motet.core.tenancy.tenant_projection import scan_each_tenant

    for key in ("acme:mem:1", "globex:mem:1", "platform:mem:1"):
        redis.set(key, "v")
    assert sorted(scan_each_tenant(redis, "mem:*", tenant_ids=["globex"])) == ["globex:mem:1"]
    assert sorted(scan_each_tenant(redis, "mem:*")) == ["acme:mem:1", "globex:mem:1"]


def test_the_catalog_refresh_skips_a_tenant_already_at_the_blobs_version(redis: MemoryRedis,
                                                                        monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.tools import catalog_blob, tenant_catalog

    monkeypatch.setattr(catalog_blob, "prepare_platform_blob", lambda: SimpleNamespace(version="v7"))
    redis.set(catalog_blob.tenant_blob_version_key(TENANT), "v7")
    made: List[str] = []
    monkeypatch.setattr(tenant_catalog, "materialize_tenant_catalog",
                        lambda tid, **_kw: made.append(tid) or {"blob_version": "v7"})
    results = tenant_catalog.refresh_tenant_catalogs(redis_client=redis, embedding_dim=4)
    assert made == ["globex"]
    assert results[TENANT] == {"blob_version": "v7", "unchanged": True}


def test_the_tenant_refresh_runs_after_the_writer_lock_and_its_failure_is_reported(
    redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from motet.core.tools import catalog_publisher as publisher
    from motet.core.tools import tenant_catalog

    events: List[str] = []
    store = SimpleNamespace(writer_lock_key="lock:platform:function_discovery:index_writer", _embedding_dim=4,
                            _load_existing_index=lambda: True)
    monkeypatch.setattr(publisher, "acquire_distributed_lock_sync",
                        lambda *a, **k: SimpleNamespace(release_sync=lambda: events.append("released")))
    monkeypatch.setattr(publisher, "load_source_intent",
                        lambda tid, sid: {"desired_revision": 2, "applied_revision": 1, "descriptors": []})
    monkeypatch.setattr(publisher, "_publish_latest",
                        lambda *a, **k: events.append("published") or {"status": "applied", "desired_revision": 2})

    def _refresh(**_kw: Any) -> Dict[str, Any]:
        events.append("refresh")
        raise RuntimeError("one tenant's Valkey is down")

    monkeypatch.setattr(tenant_catalog, "refresh_tenant_catalogs", _refresh)
    result = publisher.apply_source_intent(tenant_id=None, source_id="builtin:core", store=store)
    assert events == ["published", "released", "refresh"]
    assert result["status"] == "applied" and "one tenant's Valkey is down" in result["tenants_refresh_error"]


def test_a_bundle_seat_loads_the_tenants_blob_once_per_version(redis: MemoryRedis,
                                                               monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.bundles import tenant_proxies
    from motet.core.tools import catalog_blob

    monkeypatch.setattr(tenant_proxies, "_BLOB_CACHE", {})
    blob = catalog_blob.CatalogBlob(version="v1", embedding_model="m", dim=0, ids=[], entries={}, vectors=b"",
                                    sources={"bundle:get-news": [{"kind": "command", "name": "get-news.fetch"}]})
    redis.set(catalog_blob.tenant_blob_key(TENANT), catalog_blob.encode_blob(blob))
    redis.set(catalog_blob.tenant_blob_version_key(TENANT), "v1")
    reads: List[str] = []
    real_get = redis.get
    monkeypatch.setattr(redis, "get", lambda key: reads.append(key) or real_get(key))
    assert tenant_proxies._platform_blob(TENANT).sources == blob.sources
    assert tenant_proxies._platform_blob(TENANT).sources == blob.sources
    assert reads.count(catalog_blob.tenant_blob_key(TENANT)) == 1
    redis.delete(catalog_blob.tenant_blob_key(TENANT), catalog_blob.tenant_blob_version_key(TENANT))
    assert tenant_proxies._platform_blob(TENANT) is not None  # a lost copy leaves the held one


def test_a_tenantless_meta_lookup_reads_every_tenant_one_pipeline_per_valkey(redis: MemoryRedis,
                                                                       monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.distributed.redis_command_data_manager import RedisCommandDataManager

    monkeypatch.setattr("motet.core.workers.worker_assignment.serves_whole_fleet", lambda: True)
    redis.hset("globex:cmd:meta:c1", mapping={"status": "executing"})
    manager = RedisCommandDataManager.__new__(RedisCommandDataManager)
    manager.redis = redis
    pipelines: List[bool] = []
    real_pipeline = redis.pipeline
    monkeypatch.setattr(redis, "pipeline", lambda transaction=True: pipelines.append(transaction) or
                        real_pipeline(transaction=transaction))
    key, row = manager._resolve_cmd_meta_key("c1", None)
    assert key == "globex:cmd:meta:c1" and row
    # The platform's key in one pipeline, the tenants' (one shared Valkey here) in another: none spans planes.
    assert pipelines == [False, False]
