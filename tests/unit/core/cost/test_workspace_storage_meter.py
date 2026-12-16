"""
Motet - Workspace storage meter tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-07

Description:
    The meter's arithmetic without a database: an interval split at UTC
    midnight, and which tenants a pass charges (parked kept workspaces by
    their last reports; a running or fresh one, or one with no report,
    holds nothing; a tenant whose reports cannot be read is left out), and
    a tenant whose Valkey sleeps beside an awake one: billed every pass
    from its last per-workspace reading, read without waking it, a
    workspace retired while it sleeps dropped, its reports read again on
    wake. A small in-memory stand-in plays the two tables.
    The SQL is exercised against Postgres in
    ``tests/integration/test_workspace_storage_postgres.py``.

Dependencies:
    - motet.core.cost.workspace_storage_record: day_slices, held_by_workspace, carried_forward, meter_held_storage
    - motet.core.distributed.seats.registry: an in-memory registry
    - tests.fixtures.memory_redis.MemoryRedis: the usage reports

Usage:
    pytest tests/unit/core/cost/test_workspace_storage_meter.py -q
"""

from __future__ import annotations

import json
from datetime import date, datetime, timezone
from typing import Any, Dict, List, Optional, Set, Tuple

import pytest

from motet.core.cost import workspace_storage_record as wsr
from motet.core.distributed.seats import workspace_usage
from motet.core.distributed.seats.registry import MemorySeatStore, SeatRegistry
from tests.fixtures.memory_redis import MemoryRedis


def test_an_interval_is_split_at_utc_midnight() -> None:
    start = datetime(2026, 10, 6, 23, 0, tzinfo=timezone.utc).timestamp()
    assert wsr.day_slices(start, start + 7200) == [(date(2026, 10, 6), 3600.0), (date(2026, 10, 7), 3600.0)]
    assert wsr.day_slices(start, start + 60) == [(date(2026, 10, 6), 60.0)]
    assert wsr.day_slices(start, start) == []


def test_a_pass_counts_parked_kept_workspaces_by_their_reports(monkeypatch: pytest.MonkeyPatch) -> None:
    redis = MemoryRedis()
    monkeypatch.setattr(workspace_usage, "_client", lambda: redis)
    reg = SeatRegistry(MemorySeatStore())
    for seat_id, tenant, parked, call_id in (("workspace_a", "acme", True, ""), ("workspace_b", "acme", False, ""),
                                             ("workspace_c", "acme", True, "cmd-1"), ("workspace_d", "acme", True, ""),
                                             ("workspace_g", "globex", True, "")):
        reg.record_start(seat_id, role="workspace", tenant_id=tenant, host_id="h1",
                         fields={"conversation_id": "c1", "call_id": call_id})
        if parked:
            reg.record_release(seat_id, "hibernated", snapshot_id="workspace.small")
    for seat_id in ("workspace_a", "workspace_b", "workspace_c"):
        workspace_usage.note_usage("acme", seat_id, {"used_bytes": 100, "total_bytes": 1000})
    errors: dict = {}
    real_read = workspace_usage.read_usage
    monkeypatch.setattr(workspace_usage, "read_usage",
                        lambda tid: (_ for _ in ()).throw(ConnectionError("down")) if tid == "globex" else real_read(tid))
    # a: parked and reported; b running; c fresh; d parked with no report; globex unreadable.
    assert wsr.held_bytes_by_tenant(reg.list(role="workspace"), errors) == {"acme": 100}
    assert errors == {"globex": "down"}


class _Samples:
    """The meter's two tables in memory, behind psycopg's connection, cursor and transaction shapes."""

    def __init__(self) -> None:
        self.samples: Dict[str, Tuple[int, datetime, Dict[str, int]]] = {}
        self.byte_seconds: Dict[str, int] = {}
        self._result: List[tuple] = []

    # connect(url, autocommit=True) -> self; conn.cursor() / conn.transaction() -> self
    def __call__(self, _url: str, autocommit: bool = True) -> "_Samples":
        return self

    def __enter__(self) -> "_Samples":
        return self

    def __exit__(self, *_exc: object) -> None:
        return None

    def cursor(self) -> "_Samples":
        return self

    def transaction(self) -> "_Samples":
        return self

    def execute(self, sql: str, params: tuple = ()) -> None:
        if sql.startswith(f"SELECT tenant_id FROM {wsr.SAMPLES_TABLE}"):
            self._result = [(t,) for t, (held, _, _) in sorted(self.samples.items()) if held > 0]
        elif sql.startswith("SELECT held_bytes, sampled_at, seat_bytes"):
            row = self.samples.get(params[0])
            self._result = [row] if row else []
        elif sql.startswith(f"INSERT INTO {wsr.DAYS_TABLE} "):
            tenant, _day, amount = params
            self.byte_seconds[tenant] = self.byte_seconds.get(tenant, 0) + amount
        elif sql.startswith(f"INSERT INTO {wsr.SAMPLES_TABLE} "):
            tenant, held, seat_bytes, at = params
            self.samples[tenant] = (held, at, json.loads(seat_bytes))
        else:
            raise AssertionError(f"unexpected SQL: {sql}")

    def fetchall(self) -> List[tuple]:
        return self._result

    def fetchone(self) -> Optional[tuple]:
        return self._result[0] if self._result else None


def _sleeping_reports(monkeypatch: pytest.MonkeyPatch, asleep: Set[str]) -> None:
    from redis.exceptions import ResponseError

    real_read = workspace_usage.read_usage

    def read(tid: str) -> Dict[str, Any]:
        if tid in asleep:
            raise ResponseError(f"ASLEEP tenant '{tid}''s Valkey is asleep")
        return real_read(tid)

    monkeypatch.setattr(workspace_usage, "read_usage", read)


def _parked(reg: SeatRegistry, seat_id: str, tenant: str, used: int) -> None:
    reg.record_start(seat_id, role="workspace", tenant_id=tenant, host_id="h1",
                     fields={"conversation_id": "c1", "call_id": ""})
    reg.record_release(seat_id, "stopped")  # released without a memory file
    workspace_usage.note_usage(tenant, seat_id, {"used_bytes": used, "total_bytes": 10 * GIB})


GIB = 1 << 30
T0 = datetime(2026, 11, 7, 2, 0, tzinfo=timezone.utc).timestamp()


def test_a_sleeping_tenant_is_billed_from_its_last_reading_beside_an_awake_one(monkeypatch: pytest.MonkeyPatch) -> None:
    redis = MemoryRedis()
    monkeypatch.setattr(workspace_usage, "_client", lambda: redis)
    reg = SeatRegistry(MemorySeatStore())
    _parked(reg, "workspace_a1", "acme", GIB)
    _parked(reg, "workspace_a2", "acme", GIB)
    _parked(reg, "workspace_g1", "globex", 2 * GIB)
    db = _Samples()
    asleep: Set[str] = set()
    _sleeping_reports(monkeypatch, asleep)

    first = wsr.meter_held_storage(reg, connect=db, url="pg", now=T0)
    assert first["held"] == {"acme": 2 * GIB, "globex": 2 * GIB} and first["charged"] == {}
    assert db.samples["acme"][2] == {"workspace_a1": GIB, "workspace_a2": GIB}

    asleep.add("acme")
    # Three hours of passes while acme sleeps: billed in full as it goes, never capped at MAX_GAP_S.
    for step in range(1, 37):
        report = wsr.meter_held_storage(reg, connect=db, url="pg", now=T0 + step * wsr.METER_INTERVAL_S)
        assert "errors" not in report
        assert report["asleep"] == ["acme"]
        assert report["charged"] == {"acme": 2 * GIB * wsr.METER_INTERVAL_S, "globex": 2 * GIB * wsr.METER_INTERVAL_S}
    assert db.byte_seconds == {"acme": 2 * GIB * 3 * 3600, "globex": 2 * GIB * 3 * 3600}

    # A workspace retired while acme sleeps drops out of its bill; the other keeps its last reading.
    reg.record_discard("workspace_a2")
    later = T0 + 37 * wsr.METER_INTERVAL_S
    wsr.meter_held_storage(reg, connect=db, url="pg", now=later)
    assert db.samples["acme"][0] == GIB and db.samples["acme"][2] == {"workspace_a1": GIB}
    report = wsr.meter_held_storage(reg, connect=db, url="pg", now=later + wsr.METER_INTERVAL_S)
    assert report["charged"]["acme"] == GIB * wsr.METER_INTERVAL_S

    # On wake its reports are read again.
    asleep.clear()
    workspace_usage.note_usage("acme", "workspace_a1", {"used_bytes": 3 * GIB, "total_bytes": 10 * GIB})
    woke = wsr.meter_held_storage(reg, connect=db, url="pg", now=later + 2 * wsr.METER_INTERVAL_S)
    assert woke["held"]["acme"] == 3 * GIB and "asleep" not in woke


def test_a_sleeping_tenants_reads_wake_nothing_and_log_at_info(monkeypatch: pytest.MonkeyPatch) -> None:
    from structlog.testing import capture_logs

    from motet.core.distributed.tenant_valkey_sleep import waking, waking_scope

    reg = SeatRegistry(MemorySeatStore())
    redis = MemoryRedis()
    monkeypatch.setattr(workspace_usage, "_client", lambda: redis)
    _parked(reg, "workspace_a1", "acme", GIB)
    scopes: List[frozenset] = []

    def read(tid: str) -> Dict[str, Any]:
        from redis.exceptions import ResponseError

        scopes.append(waking_scope())
        raise ResponseError("ASLEEP tenant 'acme''s Valkey is asleep")

    monkeypatch.setattr(workspace_usage, "read_usage", read)
    errors: dict = {}
    asleep: dict = {}
    with waking("acme"), capture_logs() as logs:
        assert wsr.held_by_workspace(reg.list(role="workspace"), errors, asleep) == {}
    assert scopes == [frozenset()]  # read inside a sweep, even within acme's own work
    assert errors == {} and asleep == {"acme": ["workspace_a1"]}
    assert [(e["event"], e["log_level"]) for e in logs] == [("workspace_storage_tenant_asleep", "info")]


def test_a_sleeping_sample_without_per_workspace_bytes_carries_its_total() -> None:
    at = datetime(2026, 11, 7, tzinfo=timezone.utc)
    assert wsr.carried_forward((5 * GIB, at, {}), ["workspace_a1"]) == (5 * GIB, {})
    assert wsr.carried_forward((5 * GIB, at, {"workspace_a1": GIB, "workspace_a2": 4 * GIB}), ["workspace_a1"]) == (
        GIB, {"workspace_a1": GIB})
    assert wsr.carried_forward((5 * GIB, at, '{"workspace_a1": 7}'), ["workspace_a1"]) == (7, {"workspace_a1": 7})
    assert wsr.carried_forward((5 * GIB, at, {"workspace_a1": GIB}), []) == (0, {})
    assert wsr.carried_forward(None, ["workspace_a1"]) == (0, {})
