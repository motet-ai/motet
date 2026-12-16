"""
Motet - Seat usage record against Postgres (integration)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-04

Description:
    ``audit.seat_usage`` on the real schema (migration 0015), fed with the
    entries the seat registry appends: a run's start and stop meet on one
    row in either order; a reconcile's orphaned close is overwritten by a
    stop that arrives later; seat time is clipped to the window asked, an
    open run counting to now; per-day rows split a run across midnight;
    the reconcile closes what no stop reached; the reader role sees its
    own tenant only; retention deletes ended runs only.

Dependencies:
    - pytest, psycopg; MOTET_POSTGRES_URL (the Docker test stack)
    - motet.core.cost.seat_usage_record, motet.core.distributed.seats.registry / usage

Usage:
    docker-compose -f tests/docker-compose.test.yml run --rm test-runner \\
        pytest tests/integration/test_seat_usage_postgres.py -q

Notes:
    - Rows use per-test tenants and seat ids and are deleted after each test.
"""

from __future__ import annotations

import os
import uuid
from datetime import datetime, timedelta, timezone
from typing import Dict, Iterator, List

import pytest

pytestmark = [pytest.mark.integration]

PG = os.environ.get("MOTET_POSTGRES_URL", "")
if not PG:
    pytest.skip("MOTET_POSTGRES_URL is not set (run in the Docker test stack)", allow_module_level=True)

psycopg = pytest.importorskip("psycopg")

from motet.core.cost import seat_usage_record as sur  # noqa: E402
from motet.core.distributed.seats import usage  # noqa: E402
from motet.core.distributed.seats.registry import MemorySeatStore, SeatRegistry  # noqa: E402

DAY = datetime(2026, 10, 6, tzinfo=timezone.utc)


@pytest.fixture(scope="module", autouse=True)
def _schema() -> None:
    from motet.core.audit.migrate import upgrade

    upgrade(PG)


@pytest.fixture()
def tenants() -> Iterator[List[str]]:
    names = [f"su-it-{uuid.uuid4().hex[:8]}" for _ in range(2)]
    yield names
    with psycopg.connect(PG, autocommit=True) as conn:
        conn.execute("DELETE FROM audit.seat_usage WHERE tenant_id = ANY(%s)", (names,))


def _write(entries: List[Dict[str, str]]) -> None:
    with psycopg.connect(PG, autocommit=True) as conn:
        sur.write_seat_usage(conn, [sur.row_from_usage_event("0-0", e) for e in entries])


def _rows(tenant: str) -> List[tuple]:
    with psycopg.connect(PG, autocommit=True) as conn:
        return conn.execute("SELECT seat_id, started_at, stopped_at, stop, wake, wake_seconds, mem_mib, role "
                            "FROM audit.seat_usage WHERE tenant_id = %s ORDER BY started_at", (tenant,)).fetchall()


def _run(seat: str, tenant: str, start: datetime, **kw: str) -> Dict[str, str]:
    return {"seat_id": seat, "tenant_id": tenant, "role": kw.pop("role", "worker"), "host_id": "fc-host-1",
            "size_class": "large", "mem_mib": kw.pop("mem_mib", "2048"), "started_at": repr(start.timestamp()), **kw}


def test_a_start_and_its_stop_meet_in_either_order_and_a_late_stop_overrides_an_orphaned_close(
        tenants: List[str]) -> None:
    acme, _ = tenants
    t0 = DAY + timedelta(hours=1)
    seat = f"core_{acme}"
    stop = _run(seat, acme, t0, stopped_at=repr((t0 + timedelta(hours=1)).timestamp()), stop="hibernated")
    _write([stop])  # the stop first: a whole row anyway
    _write([_run(seat, acme, t0, wake="warm", wake_seconds="1.64")])
    [(sid, started, stopped, kind, wake, secs, mib, role)] = _rows(acme)
    assert (sid, kind, wake, secs, mib, role) == (seat, "hibernated", "warm", 1.64, 2048, "worker")
    assert started == t0 and stopped == t0 + timedelta(hours=1)
    # A run the reconcile closed as orphaned takes the real stop when it lands.
    t1 = t0 + timedelta(hours=2)
    _write([_run(seat, acme, t1)])
    with psycopg.connect(PG, autocommit=True) as conn:
        conn.execute("UPDATE audit.seat_usage SET stopped_at = %s, stop = 'orphaned' WHERE seat_id = %s AND started_at = %s",
                     (t1 + timedelta(hours=5), seat, t1))
    _write([_run(seat, acme, t1, stopped_at=repr((t1 + timedelta(minutes=30)).timestamp()), stop="terminated")])
    assert _rows(acme)[1][2:4] == (t1 + timedelta(minutes=30), "terminated")


def test_seat_time_is_clipped_to_the_window_and_split_by_day(tenants: List[str]) -> None:
    acme, globex = tenants
    late = DAY + timedelta(hours=23)  # runs two hours, across midnight
    _write([
        _run(f"w_{acme}", acme, late, wake="cold", stopped_at=repr((late + timedelta(hours=2)).timestamp()), stop="terminated"),
        _run(f"m_{acme}", acme, DAY + timedelta(hours=10), role="manager", mem_mib="1024", wake="warm",
             stopped_at=repr((DAY + timedelta(hours=11)).timestamp()), stop="hibernated"),
        _run(f"w_{globex}", globex, DAY + timedelta(hours=12)),  # still open
    ])
    now = DAY + timedelta(hours=14)
    with psycopg.connect(PG, autocommit=True) as conn, conn.cursor() as cur:
        day = sur.seat_totals(cur, [acme], DAY, DAY + timedelta(days=1), now=now)
        both = sur.seat_totals(cur, [acme, globex], DAY, DAY + timedelta(days=1), now=now)
        rows = sur.seat_days(cur, [acme], DAY, 2, now=now)
    assert day == {"seat_hours": 2.0, "seat_gib_hours": 3.0, "seat_wakes": 2, "seat_cold_wakes": 1}
    assert both["seat_hours"] == 4.0  # globex's open run counts to now: two hours
    assert [(r["date"], r["role"], r["seat_hours"], r["seat_gib_hours"], r["seat_wakes"]) for r in rows] == [
        ("2026-10-06", "manager", 1.0, 1.0, 1),
        ("2026-10-06", "worker", 1.0, 2.0, 1),
        ("2026-10-07", "worker", 1.0, 2.0, 0),  # the second hour of the cross-midnight run; no wake that day
    ]


def test_the_reconcile_closes_runs_no_stop_reached(tenants: List[str]) -> None:
    acme, _ = tenants
    registry = SeatRegistry(MemorySeatStore())
    live = registry.record_start(f"live_{acme}", role="worker", tenant_id=acme, host_id="fc-host-1")
    entries = list(registry.store.streams[usage.usage_stream_key()])
    gone_start = datetime.now(timezone.utc) - timedelta(hours=1)
    entries.append(_run(f"gone_{acme}", acme, gone_start))
    _write(entries)
    now = live.run_started_at + sur.OPEN_GRACE_SECONDS + 10
    report = sur.close_lost_runs(registry, url=PG, now=now)
    assert [c["seat_id"] for c in report["closed"] if c["seat_id"].endswith(acme)] == [f"gone_{acme}"]
    rows = {r[0]: r for r in _rows(acme)}
    assert rows[f"live_{acme}"][2] is None
    assert rows[f"gone_{acme}"][3] == "orphaned" and rows[f"gone_{acme}"][2].timestamp() == pytest.approx(now)


def test_the_reader_sees_its_own_tenant_and_retention_deletes_ended_runs_only(tenants: List[str]) -> None:
    from motet.core.audit.reader import scoped_cursor

    acme, globex = tenants
    old = DAY - timedelta(days=500)
    _write([
        _run(f"a_{acme}", acme, old, stopped_at=repr((old + timedelta(hours=1)).timestamp()), stop="terminated"),
        _run(f"o_{acme}", acme, old),  # open since then: kept
        _run(f"g_{globex}", globex, DAY),
    ])
    with scoped_cursor(PG, acme) as cur:
        cur.execute("SELECT DISTINCT tenant_id FROM audit.seat_usage WHERE tenant_id = ANY(%s)", (tenants,))
        assert [r[0] for r in cur.fetchall()] == [acme]
    with psycopg.connect(PG, autocommit=True) as conn:
        removed = sur.delete_before(conn, DAY - timedelta(days=400))
    assert removed >= 1
    assert [r[0] for r in _rows(acme)] == [f"o_{acme}"]
