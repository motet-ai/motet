"""
Motet - Schedules on Postgres and Valkey (integration)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-10

Description:
    Schedules with their real stores: ``PostgresScheduleRecord`` against the
    test stack's Postgres (a status moves only from the states a write
    allows, a run's fields merge without touching the status, and a
    conditional schedule is refused by the table's CHECK) and
    ``ScheduledCommandManager`` on a real Valkey due set (what is due is read
    with ZRANGEBYSCORE; after the Valkey database is flushed the set is
    rebuilt from the record, and a paused schedule stays out of it).

Dependencies:
    - psycopg, redis (the test stack's Postgres and Valkey)
    - motet.core.audit.migrate: upgrade
    - motet.core.orchestration.scheduling: schedule_record, storage, manager, due

Usage:
    docker-compose -f tests/docker-compose.test.yml run --rm test-runner \
        python -m pytest tests/integration/test_catalog_schedules_postgres.py -q

Notes:
    - Valkey database 13 is this file's own and is flushed; tenants are
      unique per test and their rows are deleted afterwards.
    - The sensitive-field envelope is a plaintext stand-in: this file is
      about rows and the due set.
"""

from __future__ import annotations

import os
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterator
from urllib.parse import urlsplit, urlunsplit

import pytest

pytestmark = [pytest.mark.integration, pytest.mark.requires_redis]

PG = os.environ.get("MOTET_CATALOG_DATABASE_URL", "") or os.environ.get("MOTET_POSTGRES_URL", "")
if not PG:
    pytest.skip("No Postgres URL (run in the Docker test stack)", allow_module_level=True)

psycopg = pytest.importorskip("psycopg")
redis_lib = pytest.importorskip("redis")

from motet.core.commands.distributed import ScheduleType  # noqa: E402
from motet.core.orchestration.scheduling import due  # noqa: E402
from motet.core.orchestration.scheduling.manager import ScheduledCommandManager  # noqa: E402
from motet.core.orchestration.scheduling.models import ScheduleMetadata, ScheduleStatus  # noqa: E402
from motet.core.orchestration.scheduling.schedule_record import (  # noqa: E402
    PostgresScheduleRecord,
    ScheduleQuery,
    ScheduleRow,
)
from motet.core.orchestration.scheduling.storage import ScheduleStorage  # noqa: E402
from motet.core.records.postgres import PostgresPool  # noqa: E402


@pytest.fixture(scope="module", autouse=True)
def _schema() -> None:
    from motet.core.audit.migrate import upgrade

    upgrade(PG)


@pytest.fixture()
def tenant() -> Iterator[str]:
    name = f"sc-it-{uuid.uuid4().hex[:10]}"
    yield name
    with psycopg.connect(PG, autocommit=True) as conn:
        conn.execute("DELETE FROM catalog.schedules WHERE tenant_id = %s", (name,))


@pytest.fixture()
def record() -> Iterator[PostgresScheduleRecord]:
    pool = PostgresPool(PG, name="catalog-schedules-it")
    yield PostgresScheduleRecord(pool)
    pool.close()


@pytest.fixture()
def valkey() -> Iterator[Any]:
    base = urlsplit(os.environ.get("MOTET_REDIS_URL", "redis://redis:6379/1"))
    client = redis_lib.Redis.from_url(urlunsplit(base._replace(path="/13")), decode_responses=True)
    client.flushdb()
    yield client
    client.flushdb()


def _seal(data: Dict[str, Any], schedule_id: str) -> Dict[str, Any]:
    payload = {k: data.get(k) for k in ("metadata", "last_error")}
    return {**data, "metadata": None, "last_error": None, "_sensitive_envelope": {"plain": payload}}


def _open(data: Dict[str, Any], schedule_id: str) -> Dict[str, Any]:
    return {**data, **data.pop("_sensitive_envelope")["plain"]}


def _manager(record: PostgresScheduleRecord, valkey: Any) -> ScheduledCommandManager:
    storage = ScheduleStorage.__new__(ScheduleStorage)
    storage._record, storage._redis, storage._encryption_service = record, valkey, None
    storage._encrypt_sensitive_fields, storage._decrypt_sensitive_fields = _seal, _open
    manager = ScheduledCommandManager.__new__(ScheduledCommandManager)
    manager.storage = storage
    return manager


def test_the_record_refuses_a_conditional_schedule(record, tenant: str) -> None:
    from motet.core.records.postgres import RecordError

    with pytest.raises(RecordError, match="schedules_supported_type"):
        record.insert(ScheduleRow(schedule_id=uuid.uuid4().hex, tenant_id=tenant, project_id="prod", created_by="u",
                                  command_type="core.agent_turn", schedule_type="conditional", status="active",
                                  created_at=datetime.now(timezone.utc), fields={}))


def test_the_record_moves_status_only_from_allowed_states(record, tenant: str) -> None:
    sid = uuid.uuid4().hex
    record.insert(ScheduleRow(schedule_id=sid, tenant_id=tenant, project_id="prod", created_by="u",
                              command_type="core.agent_turn", schedule_type="recurring", status="active",
                              created_at=datetime.now(timezone.utc), fields={"execution_count": 0, "name": "n"}))
    assert record.set_status(sid, "paused", only_from=("active",)) is True
    assert record.set_status(sid, "paused", only_from=("active",)) is False
    assert record.update_fields(sid, {"execution_count": 3}, status="completed", only_from=("active",)) is True
    row = record.get(sid)
    assert row.status == "paused" and row.fields == {"execution_count": 3, "name": "n"}
    assert [r.schedule_id for r in record.list(ScheduleQuery(tenant_id=tenant, status="paused"))] == [sid]
    assert record.delete(sid) is True and record.get(sid) is None


def test_the_due_set_is_read_by_score_and_rebuilt_after_a_flush(record, valkey, tenant: str) -> None:
    manager = _manager(record, valkey)
    now = datetime.now(timezone.utc)
    for sid, when in (("now", now - timedelta(seconds=5)), ("later", now + timedelta(hours=1)),
                      ("paused", now - timedelta(seconds=5))):
        schedule = ScheduleMetadata(schedule_id=f"{tenant}-{sid}", command_id=sid, command_type="core.agent_turn",
                                    schedule_type=ScheduleType.DELAYED, scheduled_at=when, tenant_id=tenant,
                                    created_by="u", metadata={"x": 1})
        schedule.next_execution_at = when
        manager.storage.store_schedule(schedule)
    manager.suspend_schedule(f"{tenant}-paused", tenant_id=tenant)
    valkey.set(due.BUILT_KEY, "1")

    def _ready() -> list:  # the rebuild reads every tenant's rows in the shared database: keep this test's
        return [s.schedule_id for s in manager.get_schedules_ready_for_execution() if s.tenant_id == tenant]

    assert _ready() == [f"{tenant}-now"]

    valkey.flushdb()
    assert _ready() == [f"{tenant}-now"]
    assert valkey.zscore(due.DUE_KEY, f"{tenant}-later") is not None
    assert valkey.zscore(due.DUE_KEY, f"{tenant}-paused") is None
    assert manager.get_schedule(f"{tenant}-paused").status == ScheduleStatus.PAUSED
