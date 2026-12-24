"""
Motet - Roster Version Tests: routers see roster changes at once

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-21

Description:
    Each published roster group carries a version that moves when what
    routing reads of the group changes, and not for load figures. A
    router's reader re-reads a group only when its version moved or its
    copy passed the max age. A fleet process routes from the command's
    tenant's and the platform's groups, and from the full
    roster until a publisher has published. A fleet process's roster
    writes signal the publisher; a seat's do not. The publisher publishes
    at once on a signal.

Dependencies:
    - tests.fixtures.memory_redis.MemoryRedis
    - motet.core.distributed.tenant_roster, worker_readiness

Usage:
    pytest tests/unit/core/distributed/test_roster_versions.py -q

Notes:
    - The fleet stand-in serves WorkerInfo rows; trusted tenants are the
      rows' own (the seat registry is patched to have no records).
"""

from __future__ import annotations

from typing import Any, Dict, List

import pytest

from motet.core.distributed import tenant_roster
from motet.core.distributed.worker_readiness import WorkerInfo, WorkerReadinessService, WorkerState
from tests.fixtures.memory_redis import MemoryRedis

pytestmark = pytest.mark.unit


def _info(worker_id: str, assigned: Any, *, active: int = 0, state: WorkerState = WorkerState.READY) -> WorkerInfo:
    return WorkerInfo(worker_id=worker_id, state=state, serves=['core', 'mcp'], implements=['core', 'mcp', 'runtime'], assigned_tenant_id=assigned,
                      last_heartbeat=0.0, warmup_completed=True, active_commands=active)


class _Fleet:
    def __init__(self, workers: Dict[str, WorkerInfo]) -> None:
        self.workers = workers

    def get_all_workers(self, *, unread: Any = None) -> Dict[str, WorkerInfo]:
        return dict(self.workers)

    def get_ready_workers(self, *, unread: Any = None) -> List[str]:
        return [w for w, i in self.workers.items() if i.state == WorkerState.READY]


@pytest.fixture(autouse=True)
def _no_records(monkeypatch) -> None:
    from motet.core.distributed import worker_readiness as wr
    from motet.core.distributed.seats.registry import MemorySeatStore, SeatRegistry

    reg = SeatRegistry(MemorySeatStore())
    monkeypatch.setattr("motet.core.distributed.seats.registry.get_seat_registry", lambda: reg)
    monkeypatch.setattr("motet.core.workers.worker_assignment.get_worker_assignment", lambda: "platform")
    monkeypatch.setattr(wr, "_SEAT_STATE", {"reader": None, "own_worker_id": None, "fleet": None})


def _fleet() -> _Fleet:
    return _Fleet({
        "core_acme_1": _info("core_acme_1", "acme"),
        "core_globex_1": _info("core_globex_1", "globex"),
        "platform_a": _info("platform_a", "platform"),
        "worker-none": _info("worker-none", None),  # names no assignment: in no group
    })


def _versions(redis: MemoryRedis) -> Dict[str, str]:
    return {g: redis.get(tenant_roster.version_key(g)) for g in ("acme", "globex", "_platform")}


def test_a_version_moves_with_routing_changes_not_with_load() -> None:
    redis, fleet = MemoryRedis(), _fleet()
    tenant_roster.publish_rosters(redis, fleet)
    first = _versions(redis)
    assert all(first.values()) and redis.get(tenant_roster.PUBLISHED_AT_KEY)

    fleet.workers["core_acme_1"] = _info("core_acme_1", "acme", active=3)  # load only
    tenant_roster.publish_rosters(redis, fleet)
    assert _versions(redis) == first

    fleet.workers["core_acme_2"] = _info("core_acme_2", "acme")  # a woken seat
    tenant_roster.publish_rosters(redis, fleet)
    moved = _versions(redis)
    assert moved["acme"] != first["acme"] and {k: moved[k] for k in ("globex", "_platform")} == {
        k: first[k] for k in ("globex", "_platform")}

    del fleet.workers["core_globex_1"]  # the tenant's last seat parks: its group empties
    tenant_roster.publish_rosters(redis, fleet)
    assert _versions(redis)["globex"] != moved["globex"] and not redis.exists("motet:roster:globex")


def test_the_reader_rereads_a_group_only_when_its_version_moves(monkeypatch) -> None:
    redis, fleet = MemoryRedis(), _fleet()
    tenant_roster.publish_rosters(redis, fleet)
    reads: List[str] = []
    real = tenant_roster._read_group
    monkeypatch.setattr(tenant_roster, "_read_group", lambda g, c, copy_in: reads.append(g) or real(g, c, copy_in))
    reader = tenant_roster.RosterReader()
    workers, ready = reader.read(["acme", "_platform"], redis)
    assert sorted(workers) == ["core_acme_1", "platform_a"] and ready == set(workers)
    reader.read(["acme", "_platform"], redis)
    assert reads == ["acme", "_platform"]  # the second route read nothing but the versions

    fleet.workers["core_acme_1"] = _info("core_acme_1", "acme", state=WorkerState.STOPPED)
    tenant_roster.publish_rosters(redis, fleet)
    workers, ready = reader.read(["acme", "_platform"], redis)
    assert reads == ["acme", "_platform", "acme"] and "core_acme_1" not in ready

    monkeypatch.setenv("MOTET_ROSTER_MAX_AGE_SECONDS", "0.5")
    now = {"t": 1000.0}
    monkeypatch.setattr(tenant_roster.time, "monotonic", lambda: now["t"])
    reader.clear()
    reader.read(["acme"], redis)
    now["t"] += 0.6  # past the max age: load figures refresh
    reader.read(["acme"], redis)
    assert reads[-2:] == ["acme", "acme"]


def test_each_tenant_gets_a_copy_of_the_platform_group_and_no_write_spans_planes() -> None:
    from tests.fixtures.plane_guard import PlaneGuard

    redis, fleet = PlaneGuard(MemoryRedis()), _fleet()
    tenant_roster.publish_rosters(redis, fleet)
    assert redis.violations == []
    for tenant in ("acme", "globex"):
        assert set(redis.hkeys(f"{tenant}:roster:platform")) >= {"platform_a"}
        assert redis.get(f"{tenant}:roster:platform:ver")
    platform_ver = redis.get("acme:roster:platform:ver")

    fleet.workers["platform_b"] = _info("platform_b", "platform")  # the platform group changes
    tenant_roster.publish_rosters(redis, fleet)
    assert redis.get("acme:roster:platform:ver") != platform_ver
    assert "platform_b" in set(redis.hkeys("globex:roster:platform"))

    del fleet.workers["core_globex_1"]  # the tenant's group empties: its copy goes too
    tenant_roster.publish_rosters(redis, fleet)
    assert not redis.exists("globex:roster:platform") and redis.violations == []


def test_a_seat_reads_the_platform_group_from_its_tenants_copy() -> None:
    from tests.fixtures.plane_guard import PlaneGuard

    store, fleet = MemoryRedis(), _fleet()
    tenant_roster.publish_rosters(store, fleet)
    seat_view = PlaneGuard(store)
    workers, _ready = tenant_roster.RosterReader().read(["_platform", "acme"], seat_view, copy_in="acme")
    assert sorted(workers) == ["core_acme_1", "platform_a"]
    assert seat_view.planes_seen() == {"tenant:acme"}


def test_a_reader_that_needs_a_publisher_says_when_there_is_none() -> None:
    redis = MemoryRedis()
    assert tenant_roster.RosterReader().read(["acme"], redis, need_publisher=True) is None
    assert tenant_roster.RosterReader().read(["acme"], redis) == ({}, set())


def _fleet_service(redis: MemoryRedis) -> WorkerReadinessService:
    svc = WorkerReadinessService()
    svc.redis_client = redis
    return svc


def test_a_fleet_router_reads_the_commands_tenant_and_the_platform(monkeypatch) -> None:
    redis, fleet = MemoryRedis(), _fleet()
    svc = _fleet_service(redis)
    monkeypatch.setattr(svc, "get_all_workers", fleet.get_all_workers)
    # No publisher yet: the full roster, tenants for the router to apply.
    workers, trusted = svc.routing_workers("acme")
    assert sorted(workers) == sorted(fleet.workers) and trusted is False

    tenant_roster.publish_rosters(redis, fleet)
    workers, trusted = svc.routing_workers("acme")
    assert sorted(workers) == ["core_acme_1", "platform_a"] and trusted is True
    workers, _ = svc.routing_workers(None)
    assert sorted(workers) == ["platform_a"]


def test_a_fleet_processes_roster_writes_signal_the_publisher_and_a_seats_do_not(monkeypatch) -> None:
    redis = MemoryRedis()
    svc = _fleet_service(redis)
    monkeypatch.setattr("motet.core.workers.worker_assignment.serves_whole_fleet", lambda: True)
    svc._forget_worker_membership("acme", "core_acme_1")
    assert redis.get(tenant_roster.CHANGES_KEY) == "1"
    monkeypatch.setattr("motet.core.workers.worker_assignment.serves_whole_fleet", lambda: False)
    svc._forget_worker_membership("acme", "core_acme_1")
    assert redis.get(tenant_roster.CHANGES_KEY) == "1"


def test_the_publisher_publishes_at_once_on_a_change(monkeypatch) -> None:
    redis = MemoryRedis()
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", lambda *a, **k: redis)
    monkeypatch.setenv("MOTET_TENANT_ROSTER_PUBLISH_SECONDS", "60")
    now = {"t": 1000.0}
    monkeypatch.setattr(tenant_roster.time, "monotonic", lambda: now["t"])
    published: List[float] = []
    ticks = {"n": 0}

    class _Stop:
        def is_set(self) -> bool:
            return ticks["n"] >= 6

    def _sleep(seconds: float) -> None:
        ticks["n"] += 1
        now["t"] += 0.1
        if ticks["n"] == 3:
            redis.incr(tenant_roster.CHANGES_KEY)  # a seat parked

    monkeypatch.setattr(tenant_roster, "_publish_once", lambda interval: published.append(now["t"]))
    monkeypatch.setattr("motet.core.workers.concurrency_primitives.worker_sleep", _sleep)
    tenant_roster.run_publisher(_Stop())
    # At start, then on the change the next poll sees, not 60 s later.
    assert len(published) == 2 and published[1] - published[0] == pytest.approx(0.3)
