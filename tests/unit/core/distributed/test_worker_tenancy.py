"""
Motet - Worker tenancy tests: routing trusts the seat registry, not the roster

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-05

Description:
    A seat writes its own roster row, so its ``assigned_tenant_id`` is a
    claim. Pins: a worker the seat registry knows routes as the registry's
    tenant once its roster agrees; a roster naming another tenant,
    ``platform`` or nothing is excluded from tenant and platform work
    (``MISMATCH``); a still-unassigned roster stays unassigned; a worker
    without a record keeps its roster value; ``set_tenant`` moves a claimed
    blank between tenant sets; the router's worker list carries the
    trusted value into ``TenantDomainFilter``; and
    ``apply_trusted_identity`` overwrites a row's own tenant.

Dependencies:
    - motet.core.distributed.worker_tenancy: the resolver under test
    - motet.core.distributed.seats.registry: SeatRegistry over MemorySeatStore
    - motet.core.workers.routing.filters.tenant: eligibility and the filter

Usage:
    pytest tests/unit/core/distributed/test_worker_tenancy.py -q
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from motet.core.distributed.seats.registry import MemorySeatStore, SeatRegistry, _key
from motet.core.distributed.worker_tenancy import (
    MISMATCH,
    apply_trusted_identity,
    resolve,
    routing_tenants,
)
from motet.core.workers.routing.filters.tenant import TenantDomainFilter, worker_eligible_for_tenant

pytestmark = pytest.mark.unit


@pytest.fixture
def registry() -> SeatRegistry:
    reg = SeatRegistry(MemorySeatStore())
    reg.record_start("core_acme_1", role="worker", tenant_id="acme", host_id="h1")
    reg.record_start("core_blank_1", role="worker", tenant_id="", host_id="h1")
    reg.record_start("mgr_acme", role="manager", tenant_id="acme", host_id="h1")
    return reg


def test_resolve_matrix() -> None:
    assert resolve("acme", None) == "acme"  # no record: the operator's roster value
    assert resolve(None, None) is None
    assert resolve("acme", "acme") == "acme"
    assert resolve("unassigned", "acme") == "unassigned"  # woken for acme, claim not landed yet
    for roster in ("globex", "platform", None, ""):
        assert resolve(roster, "acme") == MISMATCH
    assert resolve("acme", "") == MISMATCH  # a blank woken for nobody claiming a tenant


def test_mismatch_is_eligible_for_nothing() -> None:
    for tenant in ("acme", "globex", None, "platform"):
        assert not worker_eligible_for_tenant(MISMATCH, tenant)


def test_routing_tenants_uses_the_registry_for_seats_and_the_roster_otherwise(registry) -> None:
    roster = {
        "core_acme_1": "globex",   # a seat claiming another tenant
        "core_blank_1": "acme",    # a blank claiming a tenant it was not claimed for
        "worker-1": "acme",          # Compose worker: no record
        "mgr_acme": "acme",          # not a worker record: roster as is
    }
    assert routing_tenants(roster, store=registry.store) == {
        "core_acme_1": MISMATCH,
        "core_blank_1": MISMATCH,
        "worker-1": "acme",
        "mgr_acme": "acme",
    }
    assert routing_tenants({"core_acme_1": "acme"}, store=registry.store) == {"core_acme_1": "acme"}


def test_an_unreadable_registry_falls_back_to_the_roster() -> None:
    class _Broken:
        def mget(self, keys):
            raise ConnectionError("down")

    assert routing_tenants({"core_acme_1": "acme"}, store=_Broken()) == {"core_acme_1": "acme"}


def test_set_tenant_moves_a_claimed_blank(registry) -> None:
    registry.set_tenant("core_blank_1", "Globex")
    assert registry.get("core_blank_1").tenant_id == "globex"
    assert "core_blank_1" in registry.store.smembers(_key("tenant", "globex"))
    assert "core_blank_1" not in registry.store.smembers(_key("tenant", "-"))
    assert routing_tenants({"core_blank_1": "globex"}, store=registry.store) == {"core_blank_1": "globex"}
    assert registry.set_tenant("no_such_seat", "acme") is None


def test_the_filter_drops_a_seat_that_lies_about_its_tenant(registry, monkeypatch) -> None:
    monkeypatch.setattr("motet.core.distributed.seats.registry.get_seat_registry", lambda: registry)
    roster = [
        {"worker_id": "core_acme_1", "assigned_tenant_id": "globex"},
        {"worker_id": "core_globex_1", "assigned_tenant_id": "globex"},
    ]
    registry.record_start("core_globex_1", role="worker", tenant_id="globex", host_id="h1")
    trusted = routing_tenants({w["worker_id"]: w["assigned_tenant_id"] for w in roster})
    workers = [{**w, "assigned_tenant_id": trusted[w["worker_id"]]} for w in roster]
    ctx = SimpleNamespace(tenant_id="globex", target_worker_id=None, require_specific_worker=False)
    kept = TenantDomainFilter().filter_workers(workers, ctx)
    assert [w["worker_id"] for w in kept] == ["core_globex_1"]


def test_apply_trusted_identity_overwrites_what_a_worker_says(registry) -> None:
    rows = [
        {"worker_id": "core_acme_1", "assigned_tenant_id": "globex"},
        {"worker_id": "core_blank_1", "assigned_tenant_id": "unassigned"},
        {"worker_id": "worker-1", "assigned_tenant_id": "acme"},
    ]
    apply_trusted_identity(rows, store=registry.store)
    assert [r["assigned_tenant_id"] for r in rows] == [MISMATCH, "unassigned", "acme"]
    assert not worker_eligible_for_tenant(rows[0]["assigned_tenant_id"], "globex")


def test_a_worker_reading_its_tenant_roster_keeps_the_rows_the_platform_published(registry, monkeypatch) -> None:
    """A tenant seat's roster rows already carry the platform's records."""
    monkeypatch.setattr("motet.core.workers.worker_assignment.get_worker_assignment", lambda: "acme")
    rows = [{"worker_id": "core_acme_2", "assigned_tenant_id": "acme"}]
    before = [dict(r) for r in rows]
    apply_trusted_identity(rows)
    assert rows == before
