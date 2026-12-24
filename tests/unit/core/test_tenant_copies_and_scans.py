"""
Motet - Copies, scans and passes over the fleet's tenants (unit)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-17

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


class _SleepsMidScan:
    """``client`` with one tenant's Valkey falling asleep after a pass listed the tenants."""

    def __init__(self, client: MemoryRedis, tenant_id: str) -> None:
        self._client, self._tenant = client, tenant_id

    def __getattr__(self, name: str) -> Any:
        return getattr(self._client, name)

    def _check(self, key: str) -> None:
        import redis as redis_lib

        if key.startswith(f"{self._tenant}:"):
            raise redis_lib.ResponseError(f"ASLEEP tenant {self._tenant!r}'s Valkey is asleep")

    def scan_iter(self, match: str = "*", **kwargs: Any) -> Any:
        self._check(match)
        return self._client.scan_iter(match=match, **kwargs)

    def smembers(self, key: str) -> Any:
        self._check(key)
        return self._client.smembers(key)


def test_a_tenant_that_falls_asleep_under_a_scan_is_passed_over_unless_the_scan_is_its_own(
        redis: MemoryRedis) -> None:
    import redis as redis_lib

    from motet.core.distributed.plane_router import covering
    from motet.core.distributed.tenant_valkey_sleep import waking
    from motet.core.tenancy.tenant_projection import scan_each_tenant

    redis.set(f"{TENANT}:mem:a", "1")
    redis.set("globex:mem:b", "1")
    sleepy = _SleepsMidScan(redis, TENANT)
    assert list(scan_each_tenant(sleepy, "mem:*")) == ["globex:mem:b"]
    with pytest.raises(redis_lib.ResponseError):
        list(scan_each_tenant(sleepy, "mem:*", tenant_ids=[TENANT]))
    with covering(TENANT), pytest.raises(redis_lib.ResponseError):
        list(scan_each_tenant(sleepy, "mem:*"))
    with waking(TENANT), pytest.raises(redis_lib.ResponseError):
        list(scan_each_tenant(sleepy, "mem:*"))
    with covering("globex"):  # work for one tenant asks no other
        assert list(scan_each_tenant(sleepy, "mem:*")) == ["globex:mem:b"]


def test_the_locator_reconcile_passes_over_a_tenant_that_falls_asleep(redis: MemoryRedis) -> None:
    from motet.core.devices.registry import DeviceRegistry, reconcile_device_locators

    for number, tenant in enumerate((TENANT, "globex")):
        DeviceRegistry(client=redis).register(principal_id="alice", tenant_id=tenant, device_name="laptop",
                                              public_key=base64.b64encode(bytes([number + 1]) * 32).decode())
    locators = list(redis.scan_iter(match="motet:device_registry:token:*"))
    redis.delete(*locators)
    assert reconcile_device_locators(_SleepsMidScan(redis, TENANT))["written"] == 1
    assert [redis.get(k) for k in redis.scan_iter(match="motet:device_registry:token:*")] == ["globex"]


def test_orphan_locators_are_read_one_valkey_at_a_time_and_a_sleepers_stand(monkeypatch: pytest.MonkeyPatch) -> None:
    """Two organizations' rows are on two Valkeys: one pipeline for both is refused, and an unread row is no orphan."""
    import redis as redis_lib

    from motet.core.devices.registry import _drop_orphan_locators
    from motet.core.distributed import plane_router

    monkeypatch.setenv("MOTET_TENANT_VALKEY_SLEEP", "1")
    monkeypatch.setattr("motet.core.distributed.tenant_valkey_sleep.asleep_not_woken", frozenset)
    monkeypatch.setattr(plane_router, "tenant_valkey_url", lambda tenant: f"redis://{tenant}/0")
    monkeypatch.setattr(plane_router, "plane_url", lambda plane, **_k: f"redis://{plane.tenant_id or 'platform'}/0")
    platform = MemoryRedis()
    prefix = "motet:device_registry:token:"
    for hashed, tenant in (("h1", TENANT), ("h2", "globex"), ("h3", "globex")):
        platform.set(f"{prefix}{hashed}", tenant)
    globex = MemoryRedis()
    globex.set("globex:device_registry:token:h2", "d2")

    class _AsleepPipe:
        def exists(self, key: str) -> "_AsleepPipe":
            self.queued = getattr(self, "queued", 0) + 1
            return self

        def execute(self, raise_on_error: bool = True) -> list:
            return [redis_lib.ResponseError(f"ASLEEP tenant {TENANT!r}'s Valkey is asleep")] * self.queued

    class _Client:
        get = platform.get

        def delete(self, *keys: str) -> int:
            return platform.delete(*keys)

        def pipeline(self, transaction: bool = True) -> Any:
            return _Pipe()

    class _Pipe:
        def __init__(self) -> None:
            self.urls: set = set()
            self.pipe: Any = None

        def _on(self, key: str) -> Any:
            owner = key.split(":", 1)[0]
            self.urls.add(owner)
            assert len(self.urls) == 1, f"one pipeline for {sorted(self.urls)}"
            if self.pipe is None:
                self.pipe = _AsleepPipe() if owner == TENANT else (globex if owner == "globex" else platform).pipeline()
            return self.pipe

        def get(self, key: str) -> None:
            self._on(key).get(key)

        def exists(self, key: str) -> None:
            self._on(key).exists(key)

        def execute(self, raise_on_error: bool = True) -> Any:
            return self.pipe.execute() if self.pipe is not None else []

    assert _drop_orphan_locators(_Client(), [f"{prefix}h1", f"{prefix}h2", f"{prefix}h3"], prefix) == 1
    assert sorted(platform.scan_iter(match=f"{prefix}*")) == [f"{prefix}h1", f"{prefix}h2"]
