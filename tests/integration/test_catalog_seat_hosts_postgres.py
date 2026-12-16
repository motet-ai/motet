"""
Motet - Seat host record against Postgres (integration)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-07

Description:
    ``PostgresSeatHostRecord`` on the real schema (migration 0013): a row
    put, read back with its hardware, updated in place, listed in id order;
    the state check refuses an unknown state; and the seat registry writes
    through it when a host's durable fields change.

Dependencies:
    - pytest, psycopg; MOTET_POSTGRES_URL (the Docker test stack)
    - motet.core.distributed.seats.host_record, registry

Usage:
    docker-compose -f tests/docker-compose.test.yml run --rm test-runner \\
        pytest tests/integration/test_catalog_seat_hosts_postgres.py -q

Notes:
    - Rows use a per-test host id prefix and are deleted after each test.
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

from motet.core.distributed.seats.host_record import PostgresSeatHostRecord, SeatHostRow  # noqa: E402
from motet.core.distributed.seats.registry import MemorySeatStore, SeatHost, SeatRegistry  # noqa: E402
from motet.core.records.postgres import PostgresPool  # noqa: E402

HARDWARE = {"cpu_model": "AMD EPYC 7413 24-Core Processor", "cpus": 48, "cores": 24, "memory_mib": 128599}


@pytest.fixture(scope="module", autouse=True)
def _schema() -> None:
    from motet.core.audit.migrate import upgrade

    upgrade(PG)


@pytest.fixture()
def prefix() -> Iterator[str]:
    name = f"sh-it-{uuid.uuid4().hex[:8]}"
    yield name
    with psycopg.connect(PG, autocommit=True) as conn:
        conn.execute("DELETE FROM catalog.seat_hosts WHERE host_id LIKE %s", (f"{name}%",))


@pytest.fixture()
def record() -> Iterator[PostgresSeatHostRecord]:
    pool = PostgresPool(PG, name="catalog-seat-hosts-it")
    yield PostgresSeatHostRecord(pool)
    pool.close()


def test_a_host_row_round_trips_and_updates_in_place(record: PostgresSeatHostRecord, prefix: str) -> None:
    row = SeatHostRow(host_id=f"{prefix}-a", agent_url="http://10.99.0.2:9400", state="active", hardware=HARDWARE)
    record.put(row)
    assert record.get(row.host_id) == row
    record.put(SeatHostRow(host_id=row.host_id, agent_url=row.agent_url, state="lost", fence=True, hardware=HARDWARE))
    got = record.get(row.host_id)
    assert (got.state, got.fence, got.hardware) == ("lost", True, HARDWARE)
    record.put(SeatHostRow(host_id=f"{prefix}-0", agent_url="http://10.99.0.3:9400", state="draining"))
    ids = [r.host_id for r in record.list() if r.host_id.startswith(prefix)]
    assert ids == [f"{prefix}-0", f"{prefix}-a"]
    assert record.get(f"{prefix}-missing") is None


def test_the_record_refuses_a_state_the_registry_never_writes(record: PostgresSeatHostRecord, prefix: str) -> None:
    with pytest.raises(Exception):
        record.put(SeatHostRow(host_id=f"{prefix}-bad", agent_url="http://x:9400", state="retired"))


def test_the_registry_writes_through_when_a_durable_field_changes(record: PostgresSeatHostRecord, prefix: str) -> None:
    registry = SeatRegistry(MemorySeatStore(), host_record=record)
    host_id = f"{prefix}-seat-2"
    registry.upsert_host(SeatHost(host_id=host_id, agent_url="http://10.99.0.2:9400"), required=True)
    registry.refresh_host(host_id, hardware=HARDWARE, capacity={"seats": 3})
    registry.set_host_state(host_id, "draining")
    got = record.get(host_id)
    assert (got.agent_url, got.state, got.hardware) == ("http://10.99.0.2:9400", "draining", HARDWARE)
