"""
Motet - On-Demand Side Seat Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-07

Description:
    A tenant's media seats and its device broker seat are the two on-demand
    roles of the role table (``ON_DEMAND_ROLES`` in
    motet.core.distributed.seats.roles). The same ensure starts each role
    through ``start_seat`` and waits until it serves its component: the
    media seats as many as the tenant's record names (capped), each with
    its job count, the device broker as one seat. A seat that fails is
    reported and the ensure fails only when none started. Park and drain
    shelve each, and the wake picks the ensure command for a seat kind from
    one table.

Dependencies:
    - pytest: test runner
    - motet.core.distributed.seats.registry: SeatRegistry over MemorySeatStore
    - motet.core.workers.tenant_wake: wake_command

Usage:
    pytest tests/unit/distributed/test_side_seats.py -q

Notes:
    - The seat locks, readiness and the lifecycle backend are fakes; the
      tenant's compute domain is a namespace with ``media_seats``.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, List
from unittest.mock import Mock

import pytest

from motet.core.distributed.seats import tenant as seats
from motet.core.distributed.seats.backends import Capability, SeatStart
from motet.core.distributed.seats.registry import MemorySeatStore, SeatRegistry, set_seat_registry
from motet.core.distributed.worker_readiness import WorkerState

pytestmark = pytest.mark.unit


class _Info:
    def __init__(self, worker_id: str, serves: List[str]) -> None:
        self.worker_id = worker_id
        self.assigned_tenant_id = "acme"
        self.serves = serves
        self.state = WorkerState.READY


class _Backend:
    registry_host_id = "docker-local"
    capabilities = frozenset({Capability.HIBERNATE})

    def seat_capabilities(self, seat_id):
        return frozenset(self.capabilities)

    def __init__(self, fail: tuple = ()) -> None:
        self.started: List[Dict[str, Any]] = []
        self.hibernated: List[str] = []
        self.fail = fail

    def start_seat(self, start: SeatStart) -> Dict[str, Any]:
        record = {"kind": start.role, "seat_id": start.seat_id, "tenant_id": start.tenant_id}
        if start.concurrency:
            record["concurrency"] = start.concurrency
        self.started.append(record)
        if start.seat_id in self.fail:
            return {"success": False, "error": "no room"}
        return {"success": True, "method": "docker_run"}

    def hibernate_seat(self, seat_id: str, tenant_id: str, *, force: bool = False) -> Dict[str, Any]:
        self.hibernated.append(seat_id)
        return {"success": True, "outcome": "hibernated"}


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Dict[str, Any]:
    backend = _Backend()
    lifecycle = Mock()
    lifecycle._backend = backend
    workers: Dict[str, _Info] = {}
    readiness = Mock()
    readiness.get_worker_info.side_effect = lambda wid: workers.get(wid)
    published: List[Any] = []
    monkeypatch.setattr("motet.core.distributed.seats.lifecycle.get_lifecycle_service", lambda: lifecycle)
    monkeypatch.setattr("motet.core.distributed.worker_readiness.get_readiness_service", lambda: readiness)
    monkeypatch.setattr(seats, "_acquire_one_seat_lock", lambda sid, _ttl: Mock())
    monkeypatch.setattr(seats, "publish_now", lambda reason, tenant_id=None: published.append((reason, tenant_id)))
    monkeypatch.setattr(seats, "unread_commands", lambda sid, redis_client=None: 0)
    monkeypatch.setattr("motet.core.tenancy.tenant_domains.TenantDomainRegistry.__init__", lambda self, *a, **k: None)
    monkeypatch.setattr("motet.core.tenancy.tenant_domains.TenantDomainRegistry.get_domain",
                        lambda self, tid: SimpleNamespace(tenant_id=tid, media_seats=3) if tid == "acme" else None)
    monkeypatch.setenv(seats.ENV_MAX_MEDIA_SEATS, "2")
    monkeypatch.setenv(seats.ENV_MEDIA_SEAT_JOBS, "3")
    return {"backend": backend, "lifecycle": lifecycle, "workers": workers, "published": published,
            "readiness": readiness}


def test_media_seats_start_as_many_as_the_record_names_capped_each_with_its_jobs(world: Dict[str, Any]) -> None:
    ids = seats.media_seat_ids("acme", 2)
    for seat_id in ids:
        world["workers"][seat_id] = _Info(seat_id, ["core.media"])

    out = seats.ensure_media_seats(tenant_id="ACME", wait_timeout_seconds=1)

    assert sorted(s["worker_id"] for s in out["seats"]) == sorted(ids) and out["errors"] == {}
    assert sorted(world["backend"].started, key=lambda s: s["seat_id"]) == sorted(
        [{"kind": "media", "seat_id": sid, "tenant_id": "acme", "concurrency": 3} for sid in ids],
        key=lambda s: s["seat_id"])
    assert world["published"] == [("ensure_media_seat", "acme")]


def test_a_media_seat_that_fails_is_reported_and_the_ensure_fails_only_when_none_started(
    world: Dict[str, Any],
) -> None:
    first, second = seats.media_seat_ids("acme", 2)
    world["workers"][first] = _Info(first, ["core.media"])
    world["backend"].fail = (second,)

    out = seats.ensure_media_seats(tenant_id="acme", wait_timeout_seconds=1)
    assert [s["worker_id"] for s in out["seats"]] == [first] and "no room" in out["errors"][second]

    world["backend"].fail = (first, second)
    with pytest.raises(RuntimeError, match="no media seat of tenant 'acme' started"):
        seats.ensure_media_seats(tenant_id="acme", wait_timeout_seconds=1)


def test_the_device_broker_is_one_seat_started_with_its_own_method(world: Dict[str, Any]) -> None:
    seat_id = seats.device_broker_seat_id("acme")
    world["workers"][seat_id] = _Info(seat_id, ["core.device"])

    out = seats.ensure_device_broker_seat(tenant_id="acme", requested_by="wake_on_demand", wait_timeout_seconds=1)

    assert out["worker_id"] == seat_id and seat_id.startswith("broker_")
    assert world["backend"].started == [{"kind": "device_broker", "seat_id": seat_id, "tenant_id": "acme"}]
    assert world["published"] == [("ensure_device_broker_seat", "acme")]


def test_a_side_seat_must_serve_its_component(world: Dict[str, Any]) -> None:
    seat_id = seats.device_broker_seat_id("acme")
    world["workers"][seat_id] = _Info(seat_id, ["core.media"])
    with pytest.raises(RuntimeError, match="does not serve core.device"):
        seats.ensure_device_broker_seat(tenant_id="acme", wait_timeout_seconds=1)


def test_an_ensure_refuses_a_tenant_without_a_domain(world: Dict[str, Any]) -> None:
    with pytest.raises(RuntimeError, match="provision it before ensuring a device broker seat"):
        seats.ensure_device_broker_seat(tenant_id="globex")


def test_each_kind_is_released_and_drained_with_its_own_hibernate(world: Dict[str, Any]) -> None:
    assert set(seats.ON_DEMAND_ROLES) == {seats.MEDIA_SEAT_ROLE, seats.DEVICE_BROKER_SEAT_ROLE}
    registry = SeatRegistry(MemorySeatStore())
    set_seat_registry(registry)
    try:
        media = seats.media_seat_ids("acme", 1)[0]
        broker = seats.device_broker_seat_id("acme")
        registry.record_start(media, role="media", tenant_id="acme", host_id="docker-local")
        registry.record_start(broker, role="device_broker", tenant_id="acme", host_id="docker-local")

        assert seats.release_side_seats("acme", world["backend"], role="media")["media"] == {
            "released": [media], "outcomes": {media: "hibernated"}, "errors": {}}
        assert seats.release_side_seats("acme", world["backend"], role="device_broker")["device_broker"] == {
            "released": [broker], "outcomes": {broker: "hibernated"}, "errors": {}}
        assert world["backend"].hibernated == [media, broker]

        world["backend"].hibernated.clear()
        out = seats.drain_side_seat(seats.ON_DEMAND_ROLES["device_broker"], "acme", broker)
        assert out["success"] and world["backend"].hibernated == [broker]
    finally:
        set_seat_registry(None)


@pytest.mark.parametrize("kind,command_type,data_type", [
    ("media", "core.ensure_media_seat", "EnsureMediaSeatData"),
    ("device_broker", "core.ensure_device_broker_seat", "EnsureDeviceBrokerSeatData"),
])
def test_the_wake_picks_the_side_seats_ensure_from_its_kind(kind: str, command_type: str, data_type: str) -> None:
    from motet.core.commands.command_data_classes import EnsureSideSeatData
    from motet.core.workers import tenant_wake as tw

    command = tw.wake_command("acme", seat=tw.SeatWake(kind))

    assert command.get_command_type() == command_type
    data = command.data
    assert type(data).__name__ == data_type and isinstance(data, EnsureSideSeatData)
    assert (data.tenant_id, data.requested_by) == ("acme", "wake_on_demand")


def test_one_loop_releases_every_side_role_in_the_tables_order(world: Dict[str, Any]) -> None:
    """Bundle, then media, then the device broker (``release_order``); one report and one timing per role."""
    from motet.core.distributed.seats.roles import SIDE_RELEASE_ROLES

    assert [(spec.name, spec.report_key) for spec in SIDE_RELEASE_ROLES] == [
        ("bundle", "bundles"), ("media", "media"), ("device_broker", "device_broker")]
    registry = SeatRegistry(MemorySeatStore())
    set_seat_registry(registry)
    try:
        broker = seats.device_broker_seat_id("acme")
        media = seats.media_seat_ids("acme", 1)[0]
        for seat_id, role in ((broker, "device_broker"), (media, "media"), ("bundle_b1", "bundle")):
            registry.record_start(seat_id, role=role, tenant_id="acme", host_id="docker-local")
        timings: Dict[str, float] = {}
        reports = seats.release_side_seats("acme", world["backend"], timings=timings)
        assert list(reports) == ["bundle", "media", "device_broker"]
        assert world["backend"].hibernated == ["bundle_b1", media, broker]
        assert set(timings) == {"bundles", "media", "device_broker"}
        assert all(report["released"] for report in reports.values())
    finally:
        set_seat_registry(None)
