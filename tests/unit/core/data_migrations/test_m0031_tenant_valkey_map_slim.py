"""
Motet - Stored-data migration 0031 Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-04

Description:
    Plan reports and changes nothing. Apply rewrites each full tenant
    Valkey map entry to its class and sealed password once its seat's
    record names where the Valkey serves, after which the entry reads as
    before. An entry whose record is missing, or names no gateway where the
    entry had one, is unreadable and left as it was. A second run finds
    everything current. It runs in the contract phase.

Dependencies:
    - pytest
    - motet.core.data_migrations.m0031_tenant_valkey_map_slim: the module under test
    - motet.core.distributed.tenant_valkeys: the map the migration rewrites
    - tests.fixtures.memory_redis: the store

Usage:
    pytest tests/unit/core/data_migrations/test_m0031_tenant_valkey_map_slim.py -q
"""

from __future__ import annotations

import json
from dataclasses import asdict

import pytest

from motet.core.data_migrations import m0031_tenant_valkey_map_slim as m
from motet.core.data_migrations.base import PHASE_CONTRACT, UNREADABLE
from motet.core.distributed import tenant_valkeys as tv
from motet.core.distributed.seats.registry import SeatRecord, record_key
from motet.core.distributed.seats.roles import valkey_seat_id
from tests.fixtures.memory_redis import MemoryRedis

pytestmark = pytest.mark.unit

_GATEWAY = {"gateway_host": "10.99.0.2", "gateway_port": "6390", "gateway_db": "0"}


def _full_entry(redis: MemoryRedis, tid: str) -> None:
    """An entry as the previous build wrote it: seat, host and addresses beside the class and password."""
    redis.set(tv.map_key(tid), json.dumps({
        "tenant_id": tid, "seat_id": valkey_seat_id(tid), "host_id": "h2", "local_host": "10.77.6.2",
        "local_port": 6379, "gateway_host": "10.99.0.2", "gateway_port": 6390, "gateway_db": 0,
        "size_class": "small", "password_sealed": f"sealed:{tid}"}))


def _record(redis: MemoryRedis, tid: str, **fields: str) -> None:
    record = SeatRecord(seat_id=valkey_seat_id(tid), role="valkey", tenant_id=tid, host_id="h2", fields=dict(fields))
    redis.set(record_key(record.seat_id), json.dumps(asdict(record)))


def test_full_entries_are_slimmed_only_where_the_record_holds_the_rest(monkeypatch: pytest.MonkeyPatch) -> None:
    redis = MemoryRedis()
    monkeypatch.setattr(tv, "_platform", lambda: redis)
    for tid in ("acme", "nogateway", "norecord"):
        _full_entry(redis, tid)
    _record(redis, "acme", service_host="10.77.6.2", service_port="6379", **_GATEWAY)
    _record(redis, "nogateway", service_host="10.77.7.2", service_port="6379")
    before = {tid: redis.get(tv.map_key(tid)) for tid in ("acme", "nogateway", "norecord")}

    plan = {r["key"]: r["status"] for r in m.slim(redis, apply=False)}
    assert plan == {tv.map_key("acme"): "would_slim", tv.map_key("nogateway"): UNREADABLE,
                    tv.map_key("norecord"): UNREADABLE}
    assert {tid: redis.get(tv.map_key(tid)) for tid in before} == before

    applied = {r["key"]: r["status"] for r in m.slim(redis, apply=True)}
    assert applied[tv.map_key("acme")] == "slimmed"
    assert json.loads(redis.get(tv.map_key("acme"))) == {"size_class": "small", "password_sealed": "sealed:acme"}
    entry = tv.read_entry("acme")
    assert entry is not None and (entry.host_id, entry.fleet_address, entry.size_class) == ("h2", ("10.99.0.2", 6390), "small")
    # What the record could not replace stays as it was.
    assert redis.get(tv.map_key("nogateway")) == before["nogateway"]
    assert redis.get(tv.map_key("norecord")) == before["norecord"]

    assert m.slim(redis, apply=True, tenants=["acme"])[0]["status"] == "current"
    assert m.MIGRATION.phase == PHASE_CONTRACT
