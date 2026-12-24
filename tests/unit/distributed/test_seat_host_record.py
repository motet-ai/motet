"""
Motet - Seat host record tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-17

Description:
    The seat hosts' durable record (``catalog.seat_hosts``) beside the live
    registry in Valkey: a change to a host's URL, state, fence or hardware
    is recorded, an observation alone is not; an operator's write fails
    when the record cannot take it and the registry's own writes go on;
    the rebuild puts back the hosts Valkey lost and records the ones the
    record lacks, once per lost sentinel; the agent's hardware reaches the
    host's row through the observation; a forgotten host leaves the record
    first, and stays everywhere when the record cannot take it.

Dependencies:
    - pytest; the unit tests' autouse in-memory records (``seat_hosts``)
    - motet.core.distributed.seats.registry / host_record / backends_firecracker

Usage:
    pytest tests/unit/distributed/test_seat_host_record.py -q

Notes:
    - dev-ovh 2026-10-07: an in-place Postgres restore rebuilt Valkey and the
      platform forgot dev-ovh-seat-2, which only the deployer had registered.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any, Dict

import pytest

from motet.core.distributed.seats import host_record as hr
from motet.core.distributed.seats.registry import MemorySeatStore, SeatHost, SeatRegistry
from motet.core.records.catalog import CatalogUnavailable
from tests.fixtures.memory_redis import MemoryRedis

HARDWARE = {"cpu_model": "AMD EPYC 7413 24-Core Processor", "cpus": 48, "cores": 24, "sockets": 1,
            "memory_mib": 128599, "shelf_disk_gib": 493, "kernel": "6.8.0-85-generic"}


@pytest.fixture
def record(memory_records: Dict[str, Any]) -> Any:
    return memory_records["seat_hosts"]


def _seat2() -> SeatHost:
    return SeatHost(host_id="dev-ovh-seat-2", agent_url="http://10.99.0.2:9400")


def test_a_host_is_recorded_when_its_durable_fields_change_and_not_when_it_is_observed(record: Any) -> None:
    registry = SeatRegistry(MemorySeatStore())
    registry.upsert_host(_seat2(), required=True)
    assert record.get("dev-ovh-seat-2") == hr.SeatHostRow("dev-ovh-seat-2", "http://10.99.0.2:9400", "active")
    assert record.puts == 1
    # What the reconcile sees every pass: no write to the record.
    registry.refresh_host("dev-ovh-seat-2", stamp={"rootfs": "a"}, capacity={"seats": 3})
    registry.note_host_silent("dev-ovh-seat-2", now=100.0)
    registry.note_host_answered("dev-ovh-seat-2")
    assert record.puts == 1
    # Hardware the host reports is recorded once; an empty report keeps it.
    registry.refresh_host("dev-ovh-seat-2", hardware=HARDWARE)
    registry.refresh_host("dev-ovh-seat-2", hardware=HARDWARE)
    registry.refresh_host("dev-ovh-seat-2", hardware={})
    assert record.puts == 2 and record.get("dev-ovh-seat-2").hardware == HARDWARE
    assert registry.get_host("dev-ovh-seat-2").hardware == HARDWARE
    # Draining, losing and unfencing are durable.
    registry.set_host_state("dev-ovh-seat-2", "draining")
    assert record.get("dev-ovh-seat-2").state == "draining"
    registry.lose_host("dev-ovh-seat-2")
    assert (record.get("dev-ovh-seat-2").state, record.get("dev-ovh-seat-2").fence) == ("lost", True)
    registry.unfence_host("dev-ovh-seat-2")
    assert (record.get("dev-ovh-seat-2").state, record.get("dev-ovh-seat-2").fence) == ("active", False)


class _Down(hr.SeatHostRecord):
    def __init__(self, exc: Exception) -> None:
        self.exc = exc

    def put(self, row: hr.SeatHostRow) -> None:
        raise self.exc

    def delete(self, host_id: str) -> None:
        raise self.exc


@pytest.mark.parametrize("exc", [CatalogUnavailable("no catalog URL"), RuntimeError("connection refused")])
def test_an_operators_write_fails_without_the_record_and_the_registrys_own_go_on(exc: Exception) -> None:
    registry = SeatRegistry(MemorySeatStore(), host_record=_Down(exc))
    with pytest.raises(type(exc)):
        registry.upsert_host(_seat2(), required=True)
    assert registry.get_host("dev-ovh-seat-2") is None
    # The registry's own writes: the host is still declared lost when the record is down.
    registry.upsert_host(_seat2())
    registry.lose_host("dev-ovh-seat-2")
    assert registry.get_host("dev-ovh-seat-2").state == "lost"
    with pytest.raises(type(exc)):
        registry.set_host_state("dev-ovh-seat-2", "draining")


def test_the_rebuild_puts_back_what_valkey_lost_and_records_what_the_record_lacks(record: Any) -> None:
    redis = MemoryRedis()
    registry = SeatRegistry(MemorySeatStore())
    registry.upsert_host(replace(_seat2(), hardware=HARDWARE), required=True)
    registry.lose_host("dev-ovh-seat-2")
    # Valkey is rebuilt (an in-place restore): the host is gone from the live registry.
    fresh = SeatRegistry(MemorySeatStore())
    # A host only Valkey knows (added while the record was down).
    fresh.store.set("motet:seats:host:fc-host-1", '{"host_id": "fc-host-1", "agent_url": "http://host.docker.internal:9400"}')
    fresh.store.sadd("motet:seats:hosts", "fc-host-1")
    report = hr.rebuild_seat_hosts(redis, fresh, record, force=True)
    assert report == {"status": "rebuilt", "restored": ["dev-ovh-seat-2"], "recorded": ["fc-host-1"]}
    back = fresh.get_host("dev-ovh-seat-2")
    assert (back.agent_url, back.state, back.fence, back.hardware) == ("http://10.99.0.2:9400", "lost", True, HARDWARE)
    assert record.get("fc-host-1").agent_url == "http://host.docker.internal:9400"
    # Once per lost sentinel: with it standing, the 15 s pass is one EXISTS.
    assert redis.get(hr.SENTINEL_KEY)
    assert hr.rebuild_seat_hosts(redis, fresh, record) == {"status": "current"}
    # A second rebuild finds nothing to do.
    assert hr.rebuild_seat_hosts(redis, fresh, record, force=True) == {"status": "rebuilt", "restored": [], "recorded": []}


def test_a_forgotten_host_is_not_brought_back_by_a_rebuild(record: Any) -> None:
    registry = SeatRegistry(MemorySeatStore())
    registry.upsert_host(_seat2(), required=True)
    registry.record_observation("dev-ovh-seat-2", {"running_seat_ids": []})
    registry.record_start("core_1", role="worker", tenant_id="acme", host_id="dev-ovh-seat-2")
    assert registry.forget_host("dev-ovh-seat-2") is False and record.get("dev-ovh-seat-2") is not None
    registry.record_discard("core_1")
    assert registry.forget_host("dev-ovh-seat-2") is True
    assert registry.list_hosts() == [] and registry.host_observation("dev-ovh-seat-2") is None
    assert hr.rebuild_seat_hosts(MemoryRedis(), registry, record, force=True) == {"status": "rebuilt", "restored": [], "recorded": []}
    assert registry.forget_host("dev-ovh-seat-2") is False  # already gone


def test_a_host_the_record_cannot_drop_stays_listed() -> None:
    registry = SeatRegistry(MemorySeatStore(), host_record=_Down(RuntimeError("connection refused")))
    registry.upsert_host(_seat2())
    with pytest.raises(RuntimeError):
        registry.forget_host("dev-ovh-seat-2")
    assert [h.host_id for h in registry.list_hosts()] == ["dev-ovh-seat-2"]


def test_the_agents_hardware_reaches_the_hosts_row_through_the_observation() -> None:
    from motet.core.distributed.seats.backends_firecracker import FirecrackerSeatBackend

    observation = FirecrackerSeatBackend.shelf_observation({"seats": [], "snapshots": [], "hardware": HARDWARE})
    assert observation["hardware"] == HARDWARE


def test_an_operator_re_adding_a_host_keeps_its_fence_and_hardware(record: Any) -> None:
    """The API and the deployer replace the URL and state on the row they find, not a new row."""
    registry = SeatRegistry(MemorySeatStore())
    registry.upsert_host(replace(_seat2(), hardware=HARDWARE), required=True)
    registry.lose_host("dev-ovh-seat-2")
    found = registry.get_host("dev-ovh-seat-2")
    registry.upsert_host(replace(found, agent_url="http://10.99.0.9:9400", state="active"), required=True)
    row = record.get("dev-ovh-seat-2")
    assert (row.agent_url, row.fence, row.hardware) == ("http://10.99.0.9:9400", True, HARDWARE)


def test_the_agents_substrate_and_offers_reach_the_hosts_row_through_the_observation() -> None:
    from motet.core.distributed.seats.backends_firecracker import FirecrackerSeatBackend

    observation = FirecrackerSeatBackend.shelf_observation(
        {"seats": [], "snapshots": [], "hardware": HARDWARE, "substrate": "firecracker", "offers": ["gpu", "nvme"]})
    assert (observation["substrate"], observation["offers"]) == ("firecracker", ["gpu", "nvme"])
    registry = SeatRegistry(MemorySeatStore())
    registry.upsert_host(_seat2())
    row = registry.refresh_host("dev-ovh-seat-2", substrate=observation["substrate"], offers=observation["offers"])
    assert (row.substrate, row.offers) == ("firecracker", ["gpu", "nvme"])
    assert registry.refresh_host("dev-ovh-seat-2", stamp={"kernel": "k"}).offers == ["gpu", "nvme"]  # a report without them keeps them
    assert registry.refresh_host("dev-ovh-seat-2", offers=[]).offers == []  # an empty report is a report
    assert SeatHost(host_id="h", agent_url="u").substrate == "firecracker"  # the default a row written before had
