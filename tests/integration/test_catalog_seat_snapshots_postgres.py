"""
Motet - Seat snapshot inventory against Postgres (integration)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-07

Description:
    ``PostgresSeatSnapshotRecord`` on the real schema (migration 0014): a
    copy per (snapshot, host); a later put fills blanks and never clears a
    seat's identity or an earlier ``pushed_at``; filters by host, tenant,
    role and live; gone and pushed marks; retention deletes gone rows only.

Dependencies:
    - pytest, psycopg; MOTET_POSTGRES_URL (the Docker test stack)
    - motet.core.distributed.seats.snapshot_record

Usage:
    docker-compose -f tests/docker-compose.test.yml run --rm test-runner \\
        pytest tests/integration/test_catalog_seat_snapshots_postgres.py -q

Notes:
    - Rows use a per-test tenant and are deleted after each test.
"""

from __future__ import annotations

import os
import uuid
from typing import Iterator

import pytest

pytestmark = [pytest.mark.integration]

PG = os.environ.get("MOTET_POSTGRES_URL", "")
if not PG:
    pytest.skip("MOTET_POSTGRES_URL is not set (run in the Docker test stack)", allow_module_level=True)

psycopg = pytest.importorskip("psycopg")

from motet.core.distributed.seats.snapshot_record import BUCKET, PostgresSeatSnapshotRecord, SeatSnapshotRow  # noqa: E402
from motet.core.records.postgres import PostgresPool  # noqa: E402

T0 = 1_791_399_000.0


@pytest.fixture(scope="module", autouse=True)
def _schema() -> None:
    from motet.core.audit.migrate import upgrade

    upgrade(PG)


@pytest.fixture()
def tenant() -> Iterator[str]:
    name = f"ss-it-{uuid.uuid4().hex[:8]}"
    yield name
    with psycopg.connect(PG, autocommit=True) as conn:
        conn.execute("DELETE FROM catalog.seat_snapshots WHERE tenant_id = %s", (name,))


@pytest.fixture()
def record() -> Iterator[PostgresSeatSnapshotRecord]:
    pool = PostgresPool(PG, name="catalog-seat-snapshots-it")
    yield PostgresSeatSnapshotRecord(pool)
    pool.close()


def _row(tenant: str, snapshot_id: str, host_id: str, **kw) -> SeatSnapshotRow:
    return SeatSnapshotRow(snapshot_id=snapshot_id, host_id=host_id, alias=snapshot_id.rsplit("-", 1)[0],
                           tenant_id=tenant, role=kw.pop("role", "worker"), created_at=kw.pop("created_at", T0), **kw)


def test_a_copy_per_host_and_a_later_put_only_fills_blanks(record: PostgresSeatSnapshotRecord, tenant: str) -> None:
    sid = f"tenant-{tenant}-1791399000"
    record.put(_row(tenant, sid, "fc-host-1", seat_id="core_w1", fields={"volume_id": "v1"}, size_class="small"))
    record.put(_row(tenant, sid, "dev-ovh-seat-2", size_bytes=10))
    # The reconcile's view of the same copy: no seat id, a size, pushed.
    record.put(_row(tenant, sid, "fc-host-1", size_bytes=337_000_000, pushed_at=T0 + 5))
    record.put(_row(tenant, sid, "fc-host-1", pushed_at=T0 + 99))
    rows = {r.host_id: r for r in record.list(tenant_id=tenant)}
    assert set(rows) == {"fc-host-1", "dev-ovh-seat-2"}
    one = rows["fc-host-1"]
    assert (one.seat_id, one.fields, one.size_class, one.size_bytes) == ("core_w1", {"volume_id": "v1"}, "small", 337_000_000)
    assert one.pushed_at == pytest.approx(T0 + 5) and one.created_at == pytest.approx(T0)


def test_filters_marks_and_retention(record: PostgresSeatSnapshotRecord, tenant: str) -> None:
    a, b = f"tenant-{tenant}-1791399000", f"manager-{tenant}-1791399100"
    record.put(_row(tenant, a, "fc-host-1"))
    record.put(_row(tenant, b, "fc-host-1", role="manager", created_at=T0 + 100))
    record.put(_row(tenant, a, BUCKET, pushed_at=T0))
    assert [r.snapshot_id for r in record.list(tenant_id=tenant, host_id="fc-host-1")] == [b, a]
    assert sorted(r.host_id for r in record.list(tenant_id=tenant, role="worker")) == ["", "fc-host-1"]
    assert record.mark_pushed([b], T0 + 200) == 1
    assert record.mark_gone([(a, "fc-host-1")], T0 + 300) == 1
    live = {(r.snapshot_id, r.host_id) for r in record.list(tenant_id=tenant, live=True)}
    assert live == {(b, "fc-host-1"), (a, BUCKET)}
    assert [r.snapshot_id for r in record.list(tenant_id=tenant, live=False)] == [a]
    # Retention deletes gone rows older than the cut, nothing live.
    record.purge_gone(T0 + 301)
    assert record.list(tenant_id=tenant, live=False) == [] and len(record.list(tenant_id=tenant, live=True)) == 2
