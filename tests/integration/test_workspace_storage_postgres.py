"""
Motet - Workspace storage record against Postgres (integration)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-07

Description:
    ``audit.workspace_storage`` on the real schema (migrations 0040, 0043), fed
    by the meter over an in-memory seat registry and usage reports: a
    tenant's parked kept workspaces are charged for the bytes they held
    since its last sample, split at UTC midnight; a running or fresh
    workspace is not; a gap past ``MAX_GAP_S`` is charged for the cap only;
    a tenant that stops holding is charged once more and then no longer;
    the reads give GiB-days per day and over a window; retention deletes
    days before its cut. A tenant whose Valkey sleeps is billed every pass
    from the per-workspace bytes in its sample (``seat_bytes``), and a
    workspace retired while it sleeps drops out.

Dependencies:
    - pytest, psycopg; MOTET_POSTGRES_URL (the Docker test stack)
    - motet.core.cost.workspace_storage_record, motet.core.distributed.seats.registry / workspace_usage
    - tests.fixtures.memory_redis.MemoryRedis: the usage reports

Usage:
    docker-compose -f tests/docker-compose.test.yml run --rm test-runner \\
        pytest tests/integration/test_workspace_storage_postgres.py -q

Notes:
    - Rows use per-test tenants and are deleted after each test.
"""

from __future__ import annotations

import os
import uuid
from datetime import date, datetime, timezone
from typing import Iterator, List

import pytest

pytestmark = [pytest.mark.integration]

PG = os.environ.get("MOTET_POSTGRES_URL", "")
if not PG:
    pytest.skip("MOTET_POSTGRES_URL is not set (run in the Docker test stack)", allow_module_level=True)

psycopg = pytest.importorskip("psycopg")

from motet.core.cost import workspace_storage_record as wsr  # noqa: E402
from motet.core.distributed.seats import workspace_usage  # noqa: E402
from motet.core.distributed.seats.registry import MemorySeatStore, SeatRegistry  # noqa: E402
from tests.fixtures.memory_redis import MemoryRedis  # noqa: E402

GIB = 1 << 30
# 2026-10-06 23:30 UTC: half an hour before midnight.
EVENING = datetime(2026, 10, 6, 23, 30, tzinfo=timezone.utc).timestamp()


@pytest.fixture(scope="module", autouse=True)
def _schema() -> None:
    from motet.core.audit.migrate import upgrade

    upgrade(PG)


@pytest.fixture()
def tenants(monkeypatch: pytest.MonkeyPatch) -> Iterator[List[str]]:
    redis = MemoryRedis()
    monkeypatch.setattr(workspace_usage, "_client", lambda: redis)
    names = [f"ws-it-{uuid.uuid4().hex[:8]}" for _ in range(2)]
    yield names
    with psycopg.connect(PG, autocommit=True) as conn:
        conn.execute("DELETE FROM audit.workspace_storage WHERE tenant_id = ANY(%s)", (names,))
        conn.execute("DELETE FROM audit.workspace_storage_samples WHERE tenant_id = ANY(%s)", (names,))


def _workspace(reg: SeatRegistry, seat_id: str, tenant: str, used: int, *, parked: bool = True,
               call_id: str = "") -> None:
    reg.record_start(seat_id, role="workspace", tenant_id=tenant, host_id="h1", owner="core_w1",
                     fields={"conversation_id": "c1", "volume_id": f"ws-{seat_id}", "call_id": call_id})
    if parked:
        reg.record_release(seat_id, "hibernated", snapshot_id="workspace.small")
    workspace_usage.note_usage(tenant, seat_id, {"used_bytes": used, "total_bytes": 2 * GIB})


def _days(tenant: str) -> List[tuple]:
    with psycopg.connect(PG, autocommit=True) as conn:
        return conn.execute("SELECT day, byte_seconds FROM audit.workspace_storage WHERE tenant_id = %s ORDER BY day",
                            (tenant,)).fetchall()


def test_parked_volumes_are_charged_since_the_last_sample_split_at_midnight(tenants: List[str]) -> None:
    acme, globex = tenants
    reg = SeatRegistry(MemorySeatStore())
    _workspace(reg, "workspace_a1", acme, GIB)
    _workspace(reg, "workspace_a2", acme, GIB)
    _workspace(reg, "workspace_a3", acme, 5 * GIB, parked=False)  # running: its seat time is metered instead
    _workspace(reg, "workspace_g1", globex, GIB, call_id="cmd-1")  # fresh: never held
    first = wsr.meter_held_storage(reg, url=PG, now=EVENING)
    assert first["held"] == {acme: 2 * GIB} and first["charged"] == {}  # the first sample charges nothing
    # An hour on: half an hour on the 6th, half on the 7th, at 2 GiB.
    later = wsr.meter_held_storage(reg, url=PG, now=EVENING + 3600)
    assert later["charged"] == {acme: 2 * GIB * 3600}
    assert _days(acme) == [(date(2026, 10, 6), 2 * GIB * 1800), (date(2026, 10, 7), 2 * GIB * 1800)]
    assert _days(globex) == []

    # Both retire: the next pass charges the time they were held and samples nothing held; then nothing more.
    for seat_id in ("workspace_a1", "workspace_a2"):
        reg.record_discard(seat_id)
    gone = wsr.meter_held_storage(reg, url=PG, now=EVENING + 5400)
    assert gone["charged"] == {acme: 2 * GIB * 1800}
    assert wsr.meter_held_storage(reg, url=PG, now=EVENING + 7200)["charged"] == {}

    with psycopg.connect(PG, autocommit=True) as conn, conn.cursor() as cur:
        assert wsr.storage_gib_days(cur, [acme], date(2026, 10, 6), date(2026, 10, 8)) == round(2 * 1.5 / 24, 4)
        rows = wsr.storage_days(cur, [acme, globex], date(2026, 10, 6), 2)
        assert [(r["date"], r["tenant_id"]) for r in rows] == [("2026-10-06", acme), ("2026-10-07", acme)]
        assert rows[0]["gib_days"] == round(2 * 0.5 / 24, 4)
        assert wsr.delete_before(conn, date(2026, 10, 7)) >= 1
    assert [d for d, _ in _days(acme)] == [date(2026, 10, 7)]


def test_a_gap_the_meter_missed_is_charged_for_the_cap_only(tenants: List[str]) -> None:
    acme, _ = tenants
    reg = SeatRegistry(MemorySeatStore())
    _workspace(reg, "workspace_a1", acme, GIB)
    wsr.meter_held_storage(reg, url=PG, now=EVENING - 10 * 3600)
    report = wsr.meter_held_storage(reg, url=PG, now=EVENING)
    assert report["charged"] == {acme: GIB * wsr.MAX_GAP_S}


def test_a_sleeping_tenant_is_billed_from_its_last_per_workspace_reading(tenants: List[str],
                                                                       monkeypatch: pytest.MonkeyPatch) -> None:
    from redis.exceptions import ResponseError

    acme, globex = tenants
    reg = SeatRegistry(MemorySeatStore())
    _workspace(reg, "workspace_a1", acme, GIB)
    _workspace(reg, "workspace_a2", acme, 3 * GIB)
    _workspace(reg, "workspace_g1", globex, GIB)
    wsr.meter_held_storage(reg, url=PG, now=EVENING - 3 * 3600)
    with psycopg.connect(PG, autocommit=True) as conn:
        seat_bytes = conn.execute(f"SELECT seat_bytes FROM {wsr.SAMPLES_TABLE} WHERE tenant_id = %s",
                                  (acme,)).fetchone()[0]
    assert seat_bytes == {"workspace_a1": GIB, "workspace_a2": 3 * GIB}

    real_read = workspace_usage.read_usage
    monkeypatch.setattr(workspace_usage, "read_usage", lambda tid: (_ for _ in ()).throw(
        ResponseError(f"ASLEEP tenant '{tid}''s Valkey is asleep")) if tid == acme else real_read(tid))
    for step in range(1, 37):  # three hours of passes while acme sleeps
        report = wsr.meter_held_storage(reg, url=PG, now=EVENING - 3 * 3600 + step * wsr.METER_INTERVAL_S)
        assert report["asleep"] == [acme] and "errors" not in report
    total = sum(amount for _, amount in _days(acme))
    assert total == 4 * GIB * 3 * 3600  # billed in full, not capped at MAX_GAP_S
    assert sum(amount for _, amount in _days(globex)) == GIB * 3 * 3600

    reg.record_discard("workspace_a2")  # retired while acme sleeps
    wsr.meter_held_storage(reg, url=PG, now=EVENING + wsr.METER_INTERVAL_S)
    with psycopg.connect(PG, autocommit=True) as conn:
        held, seat_bytes = conn.execute(f"SELECT held_bytes, seat_bytes FROM {wsr.SAMPLES_TABLE} WHERE tenant_id = %s",
                                        (acme,)).fetchone()
    assert held == GIB and seat_bytes == {"workspace_a1": GIB}
