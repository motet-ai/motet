"""
Motet - Readers of the stopped seat state: unit tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-07

Description:
    A seat record can say ``stopped``: released, with its compute gone
    and its named volume kept (a workspace, a tenant Valkey). These tests
    write such a record the way a stopped writer will and check that every
    reader treats it as a released seat, as it treats ``hibernated``:
    - the registry: ``is_released``, a lost host keeps the record, and the
      observed state is ``stopped``;
    - the tenant Valkey reads as asleep, both one at a time and in the
      sweep's set;
    - a stopped workspace retires after the retire TTL;
    - its storage is metered;
    - a seat run it ended closes as ``stopped``;
    - a host stop that found nothing to stop keeps the record.

Dependencies:
    - motet.core.distributed.seats.registry: SeatRegistry over MemorySeatStore
    - motet.core.distributed.tenant_valkey_sleep, tenant_idle, seats.registry_hooks
    - motet.core.cost.workspace_storage_record, seat_usage_record
    - tests.fixtures.memory_redis.MemoryRedis

Usage:
    pytest tests/unit/distributed/test_seat_stopped_readers.py -q

Notes:
    - ``_as_stopped`` goes through the registry's own compare-and-swap
      write, so the index sets stay as a real writer leaves them.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any, List

import pytest

from motet.core.distributed.seats.registry import (
    RELEASED_STATES,
    STATE_STOPPED,
    MemorySeatStore,
    SeatHost,
    SeatRegistry,
    is_released,
)
from motet.core.distributed.seats.roles import valkey_seat_id


@pytest.fixture()
def registry() -> SeatRegistry:
    return SeatRegistry(MemorySeatStore())


def _as_stopped(registry: SeatRegistry, seat_id: str) -> None:
    def change(record: Any) -> bool:
        record.state, record.snapshot_id, record.lease_hash = STATE_STOPPED, "", ""
        return True

    registry._update(seat_id, change)


def _workspace(registry: SeatRegistry, seat_id: str = "workspace_k1", **fields: Any) -> None:
    registry.record_start(seat_id, role="workspace", tenant_id="acme", host_id="h1",
                          fields={"volume_id": "ws-acme-k1", "conversation_id": "c1", **fields})


def test_stopped_is_a_released_state_beside_hibernated() -> None:
    assert RELEASED_STATES == ("hibernated", "stopped")
    assert is_released("stopped") and is_released("hibernated")
    assert not any(is_released(s) for s in ("running", "starting", ""))


def test_a_lost_host_keeps_a_stopped_record_and_its_observed_state_is_stopped(registry: SeatRegistry) -> None:
    registry.upsert_host(SeatHost(host_id="h1", agent_url="http://a:9400"))
    _workspace(registry)
    _as_stopped(registry, "workspace_k1")
    registry.record_start("core_w", role="worker", tenant_id="acme", host_id="h1")

    assert registry.lose_host("h1")["retired"] == ["core_w"]
    record = registry.get("workspace_k1")
    assert record is not None and record.state == "stopped"
    assert registry.observed_state(record) == "stopped"


def test_a_stopped_tenant_valkey_reads_asleep_one_at_a_time_and_in_the_sweeps_set(registry: SeatRegistry, monkeypatch) -> None:
    from motet.core.distributed import tenant_valkey_sleep as sleep
    from motet.core.distributed import tenant_valkeys as tv
    from motet.core.distributed.seats.registry import record_key
    from tests.fixtures.memory_redis import MemoryRedis

    seat = valkey_seat_id("acme")
    registry.record_start(seat, role="valkey", tenant_id="acme", host_id="h1")
    assert sleep.valkey_asleep("acme", registry=registry) is False
    _as_stopped(registry, seat)
    assert sleep.valkey_asleep("acme", registry=registry) is True

    client = MemoryRedis()
    client.set(record_key(seat), json.dumps({"state": "stopped"}))
    client.set(record_key(valkey_seat_id("globex")), json.dumps({"state": "running"}))
    monkeypatch.setattr(tv, "mapped_tenants", lambda _client: ["acme", "globex"])
    assert sleep._released_mapped(client) == {"acme"}


def test_a_stopped_kept_workspace_retires_after_the_ttl_from_its_release(registry: SeatRegistry) -> None:
    from motet.core.distributed.tenant_idle import workspace_retires_at

    _workspace(registry)
    assert workspace_retires_at(registry.get("workspace_k1"), ttl=600, now=0.0) is None  # running: lives on
    _as_stopped(registry, "workspace_k1")
    record = registry.get("workspace_k1")
    assert workspace_retires_at(record, ttl=600, now=0.0) == pytest.approx(record.updated_at + 600)


def test_a_stopped_kept_workspaces_storage_is_metered(registry: SeatRegistry, monkeypatch) -> None:
    from motet.core.cost import workspace_storage_record as wsr

    _workspace(registry)
    _as_stopped(registry, "workspace_k1")
    seen: List[str] = []
    monkeypatch.setattr("motet.core.distributed.seats.workspace_usage.read_usage",
                        lambda tid: seen.append(tid) or {"workspace_k1": SimpleNamespace(used_bytes=4096)})
    held = wsr.held_bytes_by_tenant(registry.list(tenant_id="acme"), {})
    assert seen == ["acme"] and held.get("acme") == 4096


def test_a_seat_run_a_stopped_record_ended_closes_as_stopped(registry: SeatRegistry) -> None:
    from motet.core.cost import seat_usage_record as sur

    _workspace(registry)
    record = registry.get("workspace_k1")
    begun = float(record.run_started_at)
    _as_stopped(registry, "workspace_k1")

    from datetime import datetime, timezone

    updates: List[tuple] = []

    class _Cursor:
        def __enter__(self) -> "_Cursor":
            return self

        def __exit__(self, *exc: Any) -> None:
            return None

        def execute(self, sql: str, params: Any = None) -> None:
            if sql.lstrip().upper().startswith("UPDATE"):
                updates.append(params)

        def executemany(self, sql: str, rows: Any) -> None:
            updates.extend(rows)

        def fetchall(self) -> List[tuple]:
            return [("workspace_k1", datetime.fromtimestamp(begun, tz=timezone.utc))]

    class _Conn:
        def __enter__(self) -> "_Conn":
            return self

        def __exit__(self, *exc: Any) -> None:
            return None

        def cursor(self) -> _Cursor:
            return _Cursor()

        def transaction(self) -> _Cursor:
            return _Cursor()

        def commit(self) -> None:
            return None

        def close(self) -> None:
            return None

    report = sur.close_lost_runs(registry, connect=lambda *a, **k: _Conn(), url="postgresql://test", now=begun + 10_000)
    assert [c["stop"] for c in report["closed"]] == ["stopped"]
    assert [row[1] for row in updates] == ["stopped"]


def test_a_host_stop_that_found_nothing_keeps_a_stopped_record(registry: SeatRegistry) -> None:
    from motet.core.distributed.seats.registry_hooks import SeatRegistryHooks

    _workspace(registry)
    _as_stopped(registry, "workspace_k1")
    host = SimpleNamespace(_registry=lambda: registry, registry_host_id="h1")
    settled = SeatRegistryHooks._settle_release(host, "workspace_k1", {"success": True, "note": "not_running"}, "discarded")
    assert settled == ("stopped", [])
    assert registry.get("workspace_k1").state == "stopped"
