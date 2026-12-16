"""
Motet - Migration 0010 Tests: seats under an id that names no role are retired

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-19

Description:
    A seat record whose id has no role prefix is retired with the seats it
    owned (report rows keyed ``{tenant}:{seat_id}``), and the live inventory rows naming it are marked gone; records
    under role-named ids and rows of other seats stay; a plan changes
    nothing; a tenant filter narrows the pass; a second run finds nothing.

Dependencies:
    - motet.core.data_migrations.m0010_seat_ids_by_role
    - motet.core.distributed.seats.registry: ``SeatRegistry`` over ``MemorySeatStore``
    - tests.fixtures.memory_catalog: ``MemorySeatSnapshotRecord``

Usage:
    pytest tests/unit/core/data_migrations/test_m0010_seat_ids_by_role.py -q
"""

from __future__ import annotations

from typing import Iterator, Tuple

import pytest

from motet.core.data_migrations import m0010_seat_ids_by_role as migration
from motet.core.data_migrations.base import MigrationContext
from motet.core.distributed.seats import registry as registry_module
from motet.core.distributed.seats import snapshot_record
from motet.core.distributed.seats.registry import MemorySeatStore, SeatRegistry
from motet.core.distributed.seats.snapshot_record import SeatSnapshotRow
from tests.fixtures.memory_catalog import MemorySeatSnapshotRecord
from tests.fixtures.memory_redis import MemoryRedis


@pytest.fixture
def stores() -> Iterator[Tuple[SeatRegistry, MemorySeatSnapshotRecord]]:
    registry = SeatRegistry(MemorySeatStore())
    inventory = MemorySeatSnapshotRecord()
    registry_module.set_seat_registry(registry)
    snapshot_record.record_slot.set(inventory)
    try:
        registry.record_start("cloud_w1", role="worker", tenant_id="acme", host_id="h1")
        registry.record_start("cloud_ws_1", role="workspace", tenant_id="acme", host_id="h1", owner="cloud_w1")
        registry.record_start("cloud_mcp_mgr_beta", role="manager", tenant_id="beta", host_id="h1")
        registry.record_start("core_w2", role="worker", tenant_id="acme", host_id="h1")
        for n, (snapshot_id, seat_id, role, tenant) in enumerate([
            ("tenant-acme-1", "cloud_w1", "worker", "acme"), ("tenant-acme-2", "core_w2", "worker", "acme"),
            ("manager-beta-1", "cloud_mcp_mgr_beta", "manager", "beta"),
        ]):
            inventory.put(SeatSnapshotRow(snapshot_id=snapshot_id, host_id="h1", alias=f"{role}-{seat_id}",
                                          tenant_id=tenant, role=role, seat_id=seat_id, created_at=100.0 + n))
        yield registry, inventory
    finally:
        registry_module.set_seat_registry(None)
        snapshot_record.record_slot.set(None)


def _ctx(**kw: object) -> MigrationContext:
    return MigrationContext(redis=MemoryRedis(), encryption_service=None, **kw)  # type: ignore[arg-type]


def test_a_plan_names_each_old_id_and_retires_nothing(stores: Tuple[SeatRegistry, MemorySeatSnapshotRecord]) -> None:
    registry, inventory = stores
    rows = migration.run(_ctx(), apply=False)
    assert [(r["key"], r["role"], r["tenant_id"], r["snapshots"], r["status"]) for r in rows] == [
        ("beta:cloud_mcp_mgr_beta", "manager", "beta", 1, "would_retire"),
        ("acme:cloud_w1", "worker", "acme", 1, "would_retire"),
        ("acme:cloud_ws_1", "workspace", "acme", 0, "would_retire"),
    ]
    assert registry.get("cloud_w1").state == "running" and len(inventory.list()) == 3


def test_apply_retires_the_old_ids_with_their_rows_and_leaves_the_rest(
        stores: Tuple[SeatRegistry, MemorySeatSnapshotRecord]) -> None:
    registry, inventory = stores
    rows = migration.run(_ctx(), apply=True)
    assert [(r["seat_id"], r["status"]) for r in rows] == [
        ("cloud_mcp_mgr_beta", "retired"), ("cloud_w1", "retired"), ("cloud_ws_1", "retired")]
    assert rows[1]["owned_retired"] == ["cloud_ws_1"]
    assert registry.get("cloud_w1") is None and registry.get("cloud_ws_1") is None
    assert registry.get("cloud_mcp_mgr_beta") is None
    assert registry.get("core_w2").state == "running"
    assert [r.snapshot_id for r in inventory.list()] == ["tenant-acme-2"]
    assert [r.snapshot_id for r in inventory.list(live=False)] == ["manager-beta-1", "tenant-acme-1"]
    assert migration.run(_ctx(), apply=True) == []


def test_a_tenant_filter_narrows_the_pass(stores: Tuple[SeatRegistry, MemorySeatSnapshotRecord]) -> None:
    registry, _inventory = stores
    rows = migration.run(_ctx(tenants=["beta"]), apply=True)
    assert [r["key"] for r in rows] == ["beta:cloud_mcp_mgr_beta"]
    assert registry.get("cloud_w1").state == "running"
