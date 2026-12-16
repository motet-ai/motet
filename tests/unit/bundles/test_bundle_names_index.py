"""
Motet - Bundle Name Index Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-05

Description:
    The platform writes each owner's name index (``{owner}:bundle_names``)
    from the catalogs the owner sees, and a seat answers ``serving_bundle``
    from that index alone: a bundle seat may not read other bundles'
    registry rows. A change to the platform's registry rewrites every
    tenant's index, and a missing index reads as no names. The gateway lets
    every seat read the index and none write it, and grants a bundle seat
    the state of its namespace, not of its bundle id.

Dependencies:
    - motet.core.bundles.bundle_names: the index, its writer and its reader
    - motet.core.bundles.bundle_registry: publishing and installing records
    - motet.core.valkey_gateway.rules: the gateway's decisions
    - tests.fixtures.memory_redis: the registry's working store

Usage:
    pytest tests/unit/bundles/test_bundle_names_index.py -q
"""

from __future__ import annotations

from typing import Any, Dict, List

import pytest

from motet.core.bundles import bundle_names
from motet.core.bundles import bundle_registry as registry
from motet.core.bundles import registry_views
from tests.fixtures.memory_redis import MemoryRedis

pytestmark = pytest.mark.unit


def _publish(redis: MemoryRedis, owner: str, name: str, catalog: Dict[str, Any], *, install_for: str,
             shared: bool = False) -> None:
    registry.publish_package(redis, owner=owner, name=name, bundle_version=f"{name}-v1", artifact_bytes=None,
                             catalog=catalog, mode=registry.MODE_HOT, available_to=["*"])
    registry.install_package(redis, tenant_id=install_for, publisher=owner, name=name,
                             bundle_version=f"{name}-v1", shared=shared)
    if install_for != "platform":
        redis.sadd("motet:tenant:index", install_for)  # a tenant, as every install owner is


@pytest.fixture
def redis(monkeypatch: pytest.MonkeyPatch) -> MemoryRedis:
    store = MemoryRedis()
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", lambda *a, **k: store)
    bundle_names.invalidate()
    return store


def test_the_platform_writes_an_owners_index_and_a_seat_reads_only_it(redis: MemoryRedis,
                                                                      monkeypatch: pytest.MonkeyPatch) -> None:
    _publish(redis, "acme", "sales-tools", {"type": "tools", "namespace": "sales", "commands": ["sales.lookup"]},
             install_for="acme")
    _publish(redis, "acme", "sales", {"type": "app", "namespace": "sales", "agents": ["sales.assistant"]},
             install_for="acme")

    assert bundle_names.publish_index(redis, "acme") == 2
    assert redis.hgetall("acme:bundle_names") == {"sales.lookup": "sales-tools", "sales.assistant": "sales"}

    # A seat of acme: it reads the index, never the registry.
    monkeypatch.setattr(registry_views, "process_owner", lambda: "acme")

    def refused(*_args: Any, **_kwargs: Any) -> Dict[str, Any]:
        raise AssertionError("a seat read the registry")

    monkeypatch.setattr(registry_views, "catalogs", refused)
    assert bundle_names.serving_bundle("sales.assistant") == "sales"
    assert bundle_names.serving_bundle("sales.lookup") == "sales-tools"
    assert bundle_names.serving_bundle("sales.missing") is None


def test_a_change_to_the_platforms_registry_rewrites_every_tenants_index(redis: MemoryRedis) -> None:
    _publish(redis, "acme", "crm", {"type": "tools", "namespace": "crm", "tools": ["crm.find"]}, install_for="acme")
    bundle_names.publish_indexes(redis, ["acme"])
    _publish(redis, "platform", "news", {"type": "tools", "namespace": "news", "commands": ["news.fetch"]},
             install_for="platform", shared=True)

    written = bundle_names.publish_indexes(redis, ["platform"])

    assert set(written) >= {"platform", "acme"}
    assert redis.hgetall("acme:bundle_names") == {"crm.find": "crm", "news.fetch": "news"}


def test_a_platform_change_skips_a_sleeping_tenant_and_one_falling_asleep_is_no_failure(
    redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The tenants whose Valkey sleeps are written by the first pass after they wake; none is an error."""
    from motet.core.distributed import tenant_valkey_sleep

    for tenant in ("acme", "globex", "initech"):
        _publish(redis, tenant, f"{tenant}-crm", {"type": "tools", "namespace": tenant, "tools": [f"{tenant}.find"]},
                 install_for=tenant)
    monkeypatch.setattr(tenant_valkey_sleep, "asleep_tenants", lambda: frozenset({"globex"}))
    real = bundle_names.publish_index

    def falls_asleep(client: Any, owner: str) -> int:
        if owner == "initech":
            raise RuntimeError("ASLEEP tenant 'initech''s Valkey is going to sleep")
        return real(client, owner)

    monkeypatch.setattr(bundle_names, "publish_index", falls_asleep)
    errors: List[str] = []
    monkeypatch.setattr(bundle_names.logger, "error", lambda event, **kw: errors.append(event))
    written = bundle_names.publish_indexes(redis, ["platform"])
    assert "acme" in written and "globex" not in written and "initech" not in written
    assert errors == []


def test_a_missing_index_reads_as_no_names(redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    _publish(redis, "acme", "crm", {"type": "tools", "namespace": "crm", "tools": ["crm.find"]}, install_for="acme")
    monkeypatch.setattr(registry_views, "process_owner", lambda: "acme")

    assert bundle_names.serving_bundle("crm.find") is None
    bundle_names.publish_indexes(redis, ["acme"])
    bundle_names.invalidate()
    assert bundle_names.serving_bundle("crm.find") == "crm"


def test_a_tenants_index_holds_the_platforms_shared_installs_and_it_never_reads_the_platforms(
    redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.fixtures.plane_guard import PlaneGuard

    _publish(redis, "platform", "news", {"type": "tools", "namespace": "news", "commands": ["news.fetch"]},
             install_for="platform", shared=True)
    bundle_names.publish_indexes(redis, ["platform"])  # globex is no known tenant yet: no index of its own
    assert bundle_names.serving_bundle("news.fetch", tenant_id="globex") is None

    bundle_names.publish_indexes(redis, ["globex"])  # what provisioning globex writes
    bundle_names.invalidate("globex")
    guard = PlaneGuard(redis)
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", lambda *_a, **_k: guard)
    assert bundle_names.serving_bundle("news.fetch", tenant_id="globex") == "news"
    assert guard.planes_seen() == {"tenant:globex"}


def _decide(identity: Any, args: List[bytes]) -> bool:
    from motet.core.valkey_gateway.commands import CommandTable
    from motet.core.valkey_gateway.rules import RuleEngine

    table = CommandTable.recorded()
    return RuleEngine().decide(identity, args, table.lookup(args)).allowed


def test_every_seat_reads_the_index_and_none_writes_it() -> None:
    from motet.core.valkey_gateway.rules import Identity

    bundle_seat = Identity(seat_id="bundle_1", tenant_id="acme", role="bundle", bundle_id="sales-tools",
                           namespace="sales")
    worker = Identity(seat_id="core_1", tenant_id="acme", role="worker")
    for seat in (bundle_seat, worker):
        assert _decide(seat, [b"HGETALL", b"acme:bundle_names"])
        assert not _decide(seat, [b"HSET", b"acme:bundle_names", b"sales.lookup", b"other"])
        assert not _decide(seat, [b"DEL", b"acme:bundle_names"])
    # The registry rows the index is built from stay closed to a bundle seat.
    assert not _decide(bundle_seat, [b"HGETALL", b"acme:bundle_registry:installs"])


def test_a_bundle_seat_reaches_its_namespaces_state_not_its_bundle_ids() -> None:
    from motet.core.valkey_gateway.rules import Identity

    seat = Identity(seat_id="bundle_1", tenant_id="acme", role="bundle", bundle_id="sales-tools", namespace="sales")
    assert _decide(seat, [b"SET", b"acme:bundle_state:sales:b:plan", b"x"])
    assert not _decide(seat, [b"SET", b"acme:bundle_state:sales-tools:b:plan", b"x"])
    assert not _decide(seat, [b"GET", b"acme:bundle_state:crm:b:plan"])
    # A lease without a namespace reaches no state.
    bare = Identity(seat_id="bundle_2", tenant_id="acme", role="bundle", bundle_id="sales-tools")
    assert not _decide(bare, [b"GET", b"acme:bundle_state:sales:b:plan"])
