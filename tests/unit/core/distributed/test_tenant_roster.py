"""
Motet - Tenant roster tests: a seat routes from the part of the roster it may see

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-21

Description:
    The platform publishes one roster per tenant with trusted tenants
    applied; a seat's readiness service reads other workers only from its
    tenant's roster and the platform's. Pins the grouping (a lying seat and
    blank workers and rows with no assignment appear in no roster),
    whole-hash replacement and removal of emptied tenants, and that one
    tenant's publish (a seat start's) writes what the full publish writes
    for that tenant, from that tenant's workers alone.

Dependencies:
    - tests.fixtures.memory_redis, SeatRegistry over MemorySeatStore
    - motet.core.distributed.tenant_roster, worker_readiness

Usage:
    pytest tests/unit/core/distributed/test_tenant_roster.py -q
"""

from __future__ import annotations

import pytest

from motet.core.distributed import tenant_roster
from motet.core.distributed.seats.registry import MemorySeatStore, SeatRegistry
from motet.core.distributed.worker_readiness import WorkerInfo, WorkerReadinessService, WorkerState
from tests.fixtures.memory_redis import MemoryRedis

pytestmark = pytest.mark.unit


def _info(worker_id: str, assigned=None) -> WorkerInfo:
    return WorkerInfo(worker_id=worker_id, state=WorkerState.READY, serves=['core', 'mcp'], implements=['core', 'mcp', 'runtime'],
                      assigned_tenant_id=assigned, last_heartbeat=0.0,
                      warmup_completed=True, tools=[{"name": "a"}, {"name": "b"}])


class _Readiness:
    def __init__(self, workers, ready) -> None:
        self._workers, self._ready = workers, ready
        self.tenant_listings = []

    def get_all_workers(self, *, unread=None):
        return dict(self._workers)

    def get_ready_workers(self, *, unread=None):
        return list(self._ready)

    def _in_scopes_of(self, tenant_id):
        """The rows a one-tenant listing reads: those kept under the tenant, and the unprefixed ones."""
        from motet.core.distributed.tenant_keys import seat_scope

        return {w: i for w, i in self._workers.items() if seat_scope(i.assigned_tenant_id) in ("", tenant_id)}

    def get_tenant_workers(self, tenant_id):
        self.tenant_listings.append(tenant_id)
        return self._in_scopes_of(tenant_id)

    def get_tenant_ready_workers(self, tenant_id):
        return [w for w in self._ready if w in self._in_scopes_of(tenant_id)]


@pytest.fixture(autouse=True)
def _fresh_seat_state(monkeypatch) -> None:
    """The seat view state is process-wide: each test starts without it."""
    from motet.core.distributed import worker_readiness as wr

    monkeypatch.setattr(wr, "_SEAT_STATE", {"reader": None, "own_worker_id": None, "fleet": None})


@pytest.fixture
def registry(monkeypatch) -> SeatRegistry:
    reg = SeatRegistry(MemorySeatStore())
    reg.record_start("core_acme_1", role="worker", tenant_id="acme", host_id="h")
    reg.record_start("core_liar", role="worker", tenant_id="acme", host_id="h")
    reg.record_start("core_globex_1", role="worker", tenant_id="globex", host_id="h")
    monkeypatch.setattr("motet.core.distributed.seats.registry.get_seat_registry", lambda: reg)
    monkeypatch.setattr("motet.core.workers.worker_assignment.get_worker_assignment", lambda: "platform")
    return reg


def _fleet():
    workers = {
        "core_acme_1": _info("core_acme_1", "acme"),
        "core_liar": _info("core_liar", "globex"),        # registry says acme
        "platform_a": _info("platform_a", "platform"),
        "core_blank": _info("core_blank", "unassigned"),
        "worker-none": _info("worker-none", None),
        "core_globex_1": _info("core_globex_1", "globex"),
    }
    return _Readiness(workers, ["core_acme_1", "platform_a"])


def test_rosters_group_by_trusted_tenant(registry) -> None:
    groups = tenant_roster.build_rosters(_fleet())
    assert sorted(groups) == ["_platform", "acme", "globex"]
    assert list(groups["acme"]) == ["core_acme_1"]
    # A row with no assignment, and a blank, are in no roster.
    assert not any(w in group for group in groups.values() for w in ("worker-none", "core_blank"))
    assert list(groups["_platform"]) == ["platform_a"]
    assert list(groups["globex"]) == ["core_globex_1"]
    # A seat whose roster names another tenant than its record is in no roster.
    assert not any("core_liar" in group for group in groups.values())
    assert '"tools"' not in groups["acme"]["core_acme_1"]


def test_publish_replaces_and_removes_and_a_seat_reads_its_part(registry, monkeypatch) -> None:
    redis = MemoryRedis()
    tenant_roster.publish_rosters(redis, _fleet())
    workers, ready = tenant_roster.RosterReader().read([tenant_roster.PLATFORM_GROUP, "acme"], redis)
    assert sorted(workers) == ["core_acme_1", "platform_a"]
    assert ready == {"core_acme_1", "platform_a"}
    assert workers["core_acme_1"].assigned_tenant_id == "acme"
    # globex's only worker leaves: globex's roster disappears.
    fleet = _fleet()
    fleet._workers.pop("core_globex_1")
    tenant_roster.publish_rosters(redis, fleet)
    assert not redis.exists("motet:roster:globex")
    assert "globex" not in redis.smembers("motet:roster:index")


def _roster_rows(redis, key):
    return {k: v for k, v in redis.hgetall(key).items() if k != "_updated_at"}


def test_one_tenants_publish_writes_what_the_full_publish_writes_for_it_and_nothing_else(registry) -> None:
    """A seat start publishes its tenant's roster alone: the same two hashes, from that tenant's workers."""
    full, one = MemoryRedis(), MemoryRedis()
    tenant_roster.publish_rosters(full, _fleet())
    fleet = _fleet()

    assert tenant_roster.publish_tenant_roster("acme", one, fleet) == 1

    assert fleet.tenant_listings == ["acme"]  # built from the tenant's listing, not the fleet's
    for key in ("acme:roster", "acme:roster:platform"):
        assert _roster_rows(one, key) and _roster_rows(one, key) == _roster_rows(full, key)
    assert one.get("acme:roster:ver") == full.get("acme:roster:ver")
    assert one.smembers("motet:roster:index") == {"acme"}
    # Another tenant's roster, the fleet's platform group and the publisher's mark are the publisher's.
    for key in ("globex:roster", "globex:roster:platform", "motet:roster:_platform", "motet:roster:published_at"):
        assert not one.exists(key)
    workers, ready = tenant_roster.RosterReader().read(["acme", tenant_roster.PLATFORM_GROUP], one, copy_in="acme")
    assert sorted(workers) == ["core_acme_1", "platform_a"] and ready == {"core_acme_1", "platform_a"}


def test_one_tenants_publish_moves_its_version_only_when_routing_changed(registry) -> None:
    redis = MemoryRedis()
    fleet = _fleet()
    tenant_roster.publish_tenant_roster("acme", redis, fleet)
    first = redis.get("acme:roster:ver")
    tenant_roster.publish_tenant_roster("acme", redis, fleet)
    assert redis.get("acme:roster:ver") == first
    registry.record_start("core_acme_2", role="worker", tenant_id="acme", host_id="h")
    fleet._workers["core_acme_2"] = _info("core_acme_2", "acme")
    assert tenant_roster.publish_tenant_roster("acme", redis, fleet) == 2
    assert redis.get("acme:roster:ver") != first
    # After the publisher's pass the tenant's roster is the same hash: the two write one content.
    before = _roster_rows(redis, "acme:roster")
    tenant_roster.publish_rosters(redis, fleet)
    assert _roster_rows(redis, "acme:roster") == before


def test_a_tenant_left_with_no_worker_has_its_own_roster_deleted_and_no_others_touched(registry) -> None:
    """A release to zero publishes its tenant alone too: the tenant's roster goes, as the full publish drops it."""
    redis = MemoryRedis()
    fleet = _fleet()
    tenant_roster.publish_rosters(redis, fleet)
    globex_before = _roster_rows(redis, "globex:roster")
    version = redis.get("acme:roster:ver")
    fleet._workers.pop("core_acme_1")
    fleet._workers["core_acme_2"] = _info("core_acme_2", "acme")  # a second seat: the group shrinks, then empties
    registry.record_start("core_acme_2", role="worker", tenant_id="acme", host_id="h")
    assert tenant_roster.publish_tenant_roster("acme", redis, fleet) == 1
    assert sorted(k for k in _roster_rows(redis, "acme:roster") if not k.startswith("_")) == ["core_acme_2"]
    fleet._workers.pop("core_acme_2")

    assert tenant_roster.publish_tenant_roster("acme", redis, fleet) == 0

    assert not redis.exists("acme:roster") and not redis.exists("acme:roster:platform")
    assert redis.get("acme:roster:ver") != version  # routers holding a copy re-read and find it gone
    assert "acme" not in redis.smembers("motet:roster:index")
    assert _roster_rows(redis, "globex:roster") == globex_before and "globex" in redis.smembers("motet:roster:index")


def test_a_tenant_never_published_and_with_no_worker_writes_nothing(registry) -> None:
    redis = MemoryRedis()
    assert tenant_roster.publish_tenant_roster("initech", redis, _fleet()) == 0
    assert not list(redis.scan_iter(match="*"))


def test_the_platform_itself_publishes_the_fleet(registry) -> None:
    """Nothing narrower than the fleet to publish for the platform's own group."""
    redis = MemoryRedis()
    tenant_roster.publish_tenant_roster("platform", redis, _fleet())
    assert redis.exists("globex:roster") and redis.exists("motet:roster:_platform")
    assert redis.exists("motet:roster:published_at")


def test_a_one_tenant_build_leaves_out_a_row_that_names_another_tenant(registry) -> None:
    """A row in the unprefixed scope that routing trusts for another tenant is not a part of that tenant's group."""
    fleet = _fleet()
    fleet._in_scopes_of = lambda tenant_id: dict(fleet._workers)  # every row, as if all were unprefixed
    groups = tenant_roster.build_rosters(fleet, tenant_id="acme")
    assert sorted(groups) == ["_platform", "acme"]


def test_publish_now_for_a_tenant_publishes_that_tenant_alone(monkeypatch) -> None:
    calls = []
    monkeypatch.setattr("motet.core.workers.worker_assignment.serves_whole_fleet", lambda: True)
    monkeypatch.setattr(tenant_roster, "publish_tenant_roster", lambda tenant: calls.append(("tenant", tenant)))
    monkeypatch.setattr(tenant_roster, "publish_rosters", lambda: calls.append(("fleet",)))
    tenant_roster.publish_now("ensure_tenant_seat", tenant_id="acme")
    tenant_roster.publish_now("release_tenant_seats")
    assert calls == [("tenant", "acme"), ("fleet",)]


def test_a_seats_readiness_service_sees_only_its_tenant_and_the_platform(registry, monkeypatch) -> None:
    redis = MemoryRedis()
    tenant_roster.publish_rosters(redis, _fleet())
    monkeypatch.setattr("motet.core.workers.worker_assignment.get_worker_assignment", lambda: "acme")
    monkeypatch.setattr("motet.core.workers.worker_utils.get_worker_id", lambda: "core_acme_1")
    svc = WorkerReadinessService.__new__(WorkerReadinessService)
    svc.redis_client = redis
    assert sorted(svc.get_all_workers()) == ["core_acme_1", "platform_a"]
    assert sorted(svc.get_ready_workers()) == ["core_acme_1", "platform_a"]
    assert svc.get_worker_info("core_liar") is None
    assert svc.get_worker_info("core_globex_1") is None
    assert svc.get_worker_info("platform_a").assigned_tenant_id == "platform"


def test_a_tenant_falling_asleep_does_not_stop_the_others_rosters(registry, monkeypatch) -> None:
    """globex's Valkey is going to sleep when its roster is dropped: skipped for the next pass, the rest published."""
    redis = MemoryRedis()
    tenant_roster.publish_rosters(redis, _fleet())
    fleet = _fleet()
    fleet._workers.pop("core_globex_1")
    real_drop = tenant_roster._drop_rosters

    def _drop(client, dropped):
        if any("globex" in key for pair in dropped for key in pair):
            raise RuntimeError("ASLEEP tenant 'globex''s Valkey is going to sleep")
        real_drop(client, dropped)

    monkeypatch.setattr(tenant_roster, "_drop_rosters", _drop)
    counts = tenant_roster.publish_rosters(redis, fleet)
    assert counts["acme"] == 1
    assert "globex" in redis.smembers("motet:roster:index")  # still listed: the next pass drops it
    monkeypatch.setattr(tenant_roster, "_drop_rosters", real_drop)
    tenant_roster.publish_rosters(redis, fleet)
    assert "globex" not in redis.smembers("motet:roster:index")
