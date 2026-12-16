"""
Motet - Valkey Gateway Lookup Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    The gateway's server-side lookups behind its rules: a seat dispatches
    only to workers the platform has a record of in its tenant (a worker or
    bundle seat), never on a worker's own roster claim. A
    bundle seat's registry record decides its tenant for routing, as a
    worker seat's does. A tenant's worker lists its own tenant's installs
    through a client that refuses every other tenant's keys.

Dependencies:
    - motet.core.valkey_gateway.server: _lookup_dispatch
    - motet.core.bundles.bundle_registry_ops: _list_all_bundles
    - motet.core.distributed.worker_tenancy: _record_tenants
    - SeatRegistry over MemorySeatStore, tests.fixtures.memory_redis.MemoryRedis

Usage:
    pytest tests/unit/core/valkey_gateway/test_gateway_lookups.py -q
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
import redis

from motet.core.distributed.seats import registry as sr
from motet.core.valkey_gateway import server
from tests.fixtures.memory_redis import MemoryRedis


@pytest.fixture()
def registry(monkeypatch: pytest.MonkeyPatch):
    reg = sr.SeatRegistry(sr.MemorySeatStore())
    reg.record_start("core_w1", role="worker", tenant_id="acme", host_id="h1")
    reg.record_start("bundle_1", role="bundle", tenant_id="acme", host_id="h1", fields={"bundle_id": "sales"})
    reg.record_start("manager_acme", role="manager", tenant_id="acme", host_id="h1")
    reg.record_start("media_1", role="media", tenant_id="acme", host_id="h1")
    sr.set_seat_registry(reg)
    rows = {"core_w1": "acme", "bundle_1": "acme", "media_1": "acme", "compose-worker": "acme", "bundle_liar": "acme"}
    monkeypatch.setattr("motet.core.distributed.worker_readiness.get_readiness_service",
                        lambda: SimpleNamespace(get_worker_info=lambda wid, tenant_id=None: SimpleNamespace(
                            assigned_tenant_id=rows.get(wid))))
    yield reg
    sr.set_seat_registry(None)


def test_a_seat_dispatches_only_to_workers_the_platform_records_in_its_tenant(registry) -> None:
    assert server._lookup_dispatch("acme", "core_w1") is True
    assert server._lookup_dispatch("acme", "bundle_1") is True  # a bundle seat's record counts
    assert server._lookup_dispatch("acme", "media_1") is True  # and a media seat's
    assert server._lookup_dispatch("globex", "media_1") is False
    assert server._lookup_dispatch("acme", "compose-worker") is False  # only its own roster claim
    assert server._lookup_dispatch("globex", "core_w1") is False
    assert server._lookup_dispatch("acme", "platform") is True


def test_a_bundle_seats_record_decides_its_tenant() -> None:
    from motet.core.distributed import worker_tenancy

    reg = sr.SeatRegistry(sr.MemorySeatStore())
    reg.record_start("bundle_1", role="bundle", tenant_id="acme", host_id="h1", fields={"bundle_id": "sales"})
    reg.record_start("manager_acme", role="manager", tenant_id="acme", host_id="h1")
    tenants = worker_tenancy._record_tenants(["bundle_1", "manager_acme"], store=reg.store)
    assert tenants == {"bundle_1": "acme"}  # a record of another role is not a Taskiq worker
    # A bundle seat that claims another tenant on its own row is a mismatch, not that tenant.
    assert worker_tenancy.routing_tenants({"bundle_1": "globex"}, store=reg.store)["bundle_1"] == worker_tenancy.MISMATCH


def test_a_tenants_worker_lists_its_own_installs_and_no_other_tenants(monkeypatch: pytest.MonkeyPatch) -> None:
    """The registry is per tenant, so what a seat may read is its tenant's key prefix: no lookup decides it."""
    from motet.core.bundles.bundle_registry_ops import _list_all_bundles
    from motet.core.workers import worker_assignment
    from tests.fixtures.bundle_installs import install_bundle

    store = MemoryRedis()
    install_bundle(store, "sales", "1", tenants=["acme"])
    install_bundle(store, "crm", "1", tenants=["globex"])
    install_bundle(store, "shared", "1", tenants=["acme", "globex"])

    class _AcmeSeat:
        """Refuses every key outside acme's prefix, as the gateway does for acme's seats."""

        def __getattr__(self, name: str):
            def _call(key, *args, **kwargs):
                if not str(key).startswith("acme:"):
                    raise redis.exceptions.NoPermissionError(f"key {key!r} is not allowed")
                return getattr(store, name)(key, *args, **kwargs)
            return _call

    monkeypatch.setattr(worker_assignment, "get_worker_assignment", lambda: "acme")
    entries = _list_all_bundles(_AcmeSeat())
    assert [(e["bundle_id"], e["owner"], e["targeting"]["tenant_ids"]) for e in entries] == [
        ("sales", "acme", ["acme"]), ("shared", "acme", ["acme"])]
