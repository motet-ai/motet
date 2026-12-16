"""
Motet - Stored-data migration 0030 Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-04

Description:
    Plan reports and changes nothing. Apply puts each map entry's gateway on
    its Valkey seat's record where the record names none; a record that
    names one keeps it, and a record on another host than the entry names is
    unreadable and left alone. A second run finds everything current. It
    runs in the expand phase.

Dependencies:
    - pytest
    - motet.core.data_migrations.m0030_tenant_valkey_gateway_on_seat_records: the module under test
    - motet.core.distributed.seats.registry: SeatRegistry over MemorySeatStore
    - tests.fixtures.memory_redis: the map's store

Usage:
    pytest tests/unit/core/data_migrations/test_m0030_tenant_valkey_gateway_on_seat_records.py -q
"""

from __future__ import annotations

import json

import pytest

from motet.core.data_migrations import m0030_tenant_valkey_gateway_on_seat_records as m
from motet.core.data_migrations.base import PHASE_EXPAND, UNREADABLE
from motet.core.distributed import tenant_valkeys as tv
from motet.core.distributed.seats.registry import MemorySeatStore, SeatRegistry
from motet.core.distributed.seats.roles import valkey_seat_id
from tests.fixtures.memory_redis import MemoryRedis

pytestmark = pytest.mark.unit


def _entry(redis: MemoryRedis, tid: str, host_id: str) -> None:
    redis.set(tv.map_key(tid), json.dumps({
        "tenant_id": tid, "seat_id": valkey_seat_id(tid), "host_id": host_id, "local_host": "10.77.6.2",
        "local_port": 6379, "gateway_host": "10.99.0.2", "gateway_port": 6390, "gateway_db": 0,
        "size_class": "small", "password_sealed": "sealed:pw"}))


def test_each_record_without_a_gateway_gets_its_entrys() -> None:
    redis, registry = MemoryRedis(), SeatRegistry(MemorySeatStore())
    for tid, host, fields in (("acme", "h2", {"service_host": "10.77.6.2", "service_port": "6379"}),
                              ("kept", "h2", {"gateway_host": "10.99.0.9", "gateway_port": "6390"}),
                              ("moved", "h3", {})):
        _entry(redis, tid, "h2")
        registry.record_start(valkey_seat_id(tid), role="valkey", tenant_id=tid, host_id=host, fields=fields)

    plan = {r["key"]: r["status"] for r in m.record_gateways(redis, apply=False, registry=registry)}
    assert plan == {valkey_seat_id("acme"): "would_record", valkey_seat_id("kept"): "current",
                    valkey_seat_id("moved"): UNREADABLE}
    assert "gateway_host" not in registry.get(valkey_seat_id("acme")).fields

    m.record_gateways(redis, apply=True, registry=registry)
    fields = registry.get(valkey_seat_id("acme")).fields
    assert (fields["gateway_host"], fields["gateway_port"], fields["gateway_db"], fields["service_host"]) == (
        "10.99.0.2", "6390", "0", "10.77.6.2")
    assert registry.get(valkey_seat_id("kept")).fields["gateway_host"] == "10.99.0.9"
    assert "gateway_host" not in registry.get(valkey_seat_id("moved")).fields
    again = {r["key"]: r["status"] for r in m.record_gateways(redis, apply=True, registry=registry, tenants=["acme"])}
    assert again == {valkey_seat_id("acme"): "current"}
    assert m.MIGRATION.phase == PHASE_EXPAND
