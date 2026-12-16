"""
Motet - Stored-data migrations 0035 and 0036 unit tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-08

Description:
    0035 rewrites the ``hibernated`` seat records that keep no memory. On
    a backend that hibernates, a workspace or tenant Valkey naming a
    golden becomes ``stopped`` and one naming a warm version of its volume
    stays. On a backend that does not (Docker), a workspace or tenant
    Valkey becomes ``stopped`` naming its container, and any other seat is
    discarded through the backend. 0036 is the same rewrite in the
    contract phase.

Dependencies:
    - motet.core.data_migrations.m0035_seat_released_records / m0036_seat_released_records_after_roll
    - motet.core.distributed.seats.registry: SeatRegistry over MemorySeatStore

Usage:
    pytest tests/unit/core/data_migrations/test_m0035_seat_released_records.py -q

Notes:
    - The lifecycle backend is a stand-in that declares its capabilities
      and records the discards it is asked for.
"""

from __future__ import annotations

from typing import Any, Dict, List

import pytest

from motet.core.data_migrations import REGISTRY
from motet.core.data_migrations import m0035_seat_released_records as m35
from motet.core.data_migrations import m0036_seat_released_records_after_roll as m36
from motet.core.data_migrations.base import MigrationContext
from motet.core.distributed.seats.backends import Capability
from motet.core.distributed.seats.registry import MemorySeatStore, SeatRegistry, set_seat_registry

pytestmark = pytest.mark.unit

WORKSPACE_FIELDS = {"volume_id": "ws-acme-k1", "image_stack": "py", "workspace_key": "k1", "owner_seat_id": "core_w1"}


class _Backend:
    def __init__(self, registry: SeatRegistry, *, hibernates: bool) -> None:
        self.registry = registry
        self.capabilities = frozenset({Capability.HIBERNATE}) if hibernates else frozenset()
        self.discarded: List[str] = []

    def discard_seat(self, seat_id: str, volume_id: str = "") -> Dict[str, Any]:
        self.discarded.append(seat_id)
        self.registry.record_discard(seat_id)
        return {"success": True, "outcome": "discarded"}


@pytest.fixture()
def registry() -> SeatRegistry:
    reg = SeatRegistry(MemorySeatStore())
    set_seat_registry(reg)
    yield reg
    set_seat_registry(None)


def _hibernated(registry: SeatRegistry, seat_id: str, role: str, snapshot_id: str, fields: Dict[str, str]) -> None:
    registry.record_start(seat_id, role=role, tenant_id="acme", host_id="h1", fields=fields)
    registry.record_release(seat_id, "hibernated", snapshot_id=snapshot_id)


def _run(monkeypatch: pytest.MonkeyPatch, backend: _Backend, apply: bool) -> List[Dict[str, Any]]:
    monkeypatch.setattr("motet.core.distributed.seats.backends.get_lifecycle_backend", lambda: backend)
    return m35.rewrite_released_records(MigrationContext(redis=None, encryption_service=None), apply)


def test_on_firecracker_only_a_volume_seat_naming_a_golden_becomes_stopped(registry: SeatRegistry,
                                                                           monkeypatch: pytest.MonkeyPatch) -> None:
    _hibernated(registry, "workspace_k1", "workspace", "workspace.small-1", WORKSPACE_FIELDS)  # a golden
    _hibernated(registry, "workspace_k2", "workspace", "workspace-ws-acme-k2-1726400000",
                {**WORKSPACE_FIELDS, "volume_id": "ws-acme-k2", "workspace_key": "k2"})  # its memory file
    _hibernated(registry, "core_w1", "worker", "tenant-acme-1", {})
    backend = _Backend(registry, hibernates=True)

    planned = _run(monkeypatch, backend, apply=False)
    assert [(r["seat_id"], r["status"]) for r in planned] == [("workspace_k1", "would_be_stopped")]
    assert registry.get("workspace_k1").state == "hibernated"  # a plan changes nothing

    done = _run(monkeypatch, backend, apply=True)
    assert [(r["seat_id"], r["status"]) for r in done] == [("workspace_k1", "stopped")]
    stopped = registry.get("workspace_k1")
    assert stopped.state == "stopped" and stopped.snapshot_id == "" and "container" not in stopped.fields
    assert registry.get("workspace_k2").state == "hibernated" and registry.get("core_w1").state == "hibernated"
    assert backend.discarded == [] and _run(monkeypatch, backend, apply=True) == []  # a second run finds nothing


def test_on_docker_a_volume_seat_is_stopped_on_its_container_and_any_other_seat_discarded(
        registry: SeatRegistry, monkeypatch: pytest.MonkeyPatch) -> None:
    _hibernated(registry, "workspace_k1", "workspace", "motet-seat-workspace_k1", WORKSPACE_FIELDS)
    _hibernated(registry, "valkey_acme", "valkey", "motet-seat-valkey_acme", {"volume_id": "valkey_acme"})
    _hibernated(registry, "core_w1", "worker", "motet-seat-core_w1", {})
    _hibernated(registry, "bundle_b1", "bundle", "motet-seat-bundle_b1", {"bundle_id": "reports"})
    backend = _Backend(registry, hibernates=False)

    done = {r["seat_id"]: r["status"] for r in _run(monkeypatch, backend, apply=True)}
    assert done == {"workspace_k1": "stopped", "valkey_acme": "stopped", "core_w1": "discarded", "bundle_b1": "discarded"}
    for seat_id in ("workspace_k1", "valkey_acme"):
        record = registry.get(seat_id)
        assert record.state == "stopped" and record.snapshot_id == "" and record.fields["container"] == f"motet-seat-{seat_id}"
    assert sorted(backend.discarded) == ["bundle_b1", "core_w1"]
    assert registry.get("core_w1") is None and registry.get("bundle_b1") is None


def test_a_tenant_filter_limits_the_rewrite(registry: SeatRegistry, monkeypatch: pytest.MonkeyPatch) -> None:
    _hibernated(registry, "core_w1", "worker", "motet-seat-core_w1", {})
    monkeypatch.setattr("motet.core.distributed.seats.backends.get_lifecycle_backend",
                        lambda: _Backend(registry, hibernates=False))
    ctx = MigrationContext(redis=None, encryption_service=None, tenants=["globex"])
    assert m35.rewrite_released_records(ctx, True) == [] and registry.get("core_w1") is not None


def test_both_are_registered_in_order_the_second_after_the_roll() -> None:
    assert REGISTRY.index(m36.MIGRATION) == REGISTRY.index(m35.MIGRATION) + 1
    assert (m35.MIGRATION.phase, m36.MIGRATION.phase) == ("expand", "contract")
    assert m35.MIGRATION.reaches_tenant_valkeys is False and m36.MIGRATION.reaches_tenant_valkeys is False
    assert m36.MIGRATION.run is m35.rewrite_released_records
