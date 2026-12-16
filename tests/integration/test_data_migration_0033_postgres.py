"""
Motet - Conditional schedules deleted and the type CHECK validated (integration)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-06

Description:
    Against the test stack's Postgres and Valkey: a ``conditional`` row
    written before ``schedules_supported_type`` (the CHECK put back
    ``NOT VALID`` around the insert) is reported by a plan of the
    stored-data migration ``0033_conditional_schedules``, deleted with its
    due-set member by an apply, and not found by a second run; the
    platform migration ``0042_schedules_type_validated`` then
    validates the CHECK, and deletes a leftover row itself when it runs
    first (a stack that runs every platform migration before the
    stored-data migrations).

Dependencies:
    - psycopg, redis (the test stack's Postgres and Valkey)
    - motet.core.audit.migrate: upgrade
    - motet.core.data_migrations.m0033_conditional_schedules: the migration
    - motet.core.records.postgres: PostgresPool

Usage:
    docker-compose -f tests/docker-compose.test.yml run --rm test-runner \
        python -m pytest tests/integration/test_data_migration_0033_postgres.py -q

Notes:
    - Valkey database 13 is flushed, as in test_catalog_schedules_postgres.py.
    - Each test leaves the CHECK validated and its rows deleted.
"""

from __future__ import annotations

import importlib.util
import os
import uuid
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import urlsplit, urlunsplit

import pytest

pytestmark = [pytest.mark.integration, pytest.mark.requires_redis]

PG = os.environ.get("MOTET_CATALOG_DATABASE_URL", "") or os.environ.get("MOTET_POSTGRES_URL", "")
if not PG:
    pytest.skip("No Postgres URL (run in the Docker test stack)", allow_module_level=True)

psycopg = pytest.importorskip("psycopg")
redis_lib = pytest.importorskip("redis")

from motet.core.data_migrations import m0033_conditional_schedules as m0033  # noqa: E402
from motet.core.data_migrations.base import MigrationContext  # noqa: E402
from motet.core.orchestration.scheduling import due  # noqa: E402
from motet.core.records.postgres import PostgresPool  # noqa: E402

_CHECK = "CHECK (schedule_type IN ('immediate', 'delayed', 'recurring'))"


def _revision_0042() -> Any:
    from motet.core.audit.migrate import MIGRATIONS_DIR

    path = Path(MIGRATIONS_DIR) / "versions" / "0042_schedules_type_validated.py"
    spec = importlib.util.spec_from_file_location("revision_0042", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module", autouse=True)
def _schema() -> None:
    from motet.core.audit.migrate import upgrade

    upgrade(PG)


def _validated() -> bool:
    with psycopg.connect(PG, autocommit=True) as conn:
        row = conn.execute("SELECT convalidated FROM pg_constraint WHERE conname = 'schedules_supported_type'").fetchone()
    return bool(row and row[0])


@pytest.fixture()
def leftover() -> Iterator[str]:
    """A conditional row as one written before the CHECK; the CHECK is validated again afterwards."""
    tenant = f"m33-it-{uuid.uuid4().hex[:10]}"
    schedule_id = uuid.uuid4().hex
    with psycopg.connect(PG, autocommit=True) as conn:
        with conn.transaction():
            conn.execute("ALTER TABLE catalog.schedules DROP CONSTRAINT schedules_supported_type")
            conn.execute(
                "INSERT INTO catalog.schedules (schedule_id, tenant_id, project_id, created_by, command_type, "
                "schedule_type, status, created_at, fields) VALUES (%s, %s, 'prod', 'u', 'core.agent_turn', "
                "'conditional', 'active', now(), '{}'::jsonb)", (schedule_id, tenant))
            conn.execute(f"ALTER TABLE catalog.schedules ADD CONSTRAINT schedules_supported_type {_CHECK} NOT VALID")
    yield schedule_id
    with psycopg.connect(PG, autocommit=True) as conn:
        conn.execute("DELETE FROM catalog.schedules WHERE tenant_id = %s", (tenant,))
        conn.execute(_revision_0042().VALIDATE_SQL)


@pytest.fixture()
def valkey() -> Iterator[Any]:
    base = urlsplit(os.environ.get("MOTET_REDIS_URL", "redis://redis:6379/1"))
    client = redis_lib.Redis.from_url(urlunsplit(base._replace(path="/13")), decode_responses=True)
    client.flushdb()
    yield client
    client.flushdb()


@pytest.fixture()
def pool() -> Iterator[PostgresPool]:
    built = PostgresPool(PG, name="data-migration-0033-it")
    yield built
    built.close()


def test_the_migration_deletes_the_row_and_its_due_member_then_the_check_validates(
    leftover: str, valkey: Any, pool: PostgresPool,
) -> None:
    from datetime import datetime, timezone

    due.set_next(valkey, leftover, datetime.now(timezone.utc))
    ctx = MigrationContext(redis=valkey, encryption_service=None, extra={"catalog_pool": pool})
    assert not _validated()

    planned = [r for r in m0033.run(ctx, False) if r["key"] == leftover]
    assert [(r["status"], r["schedule_type"]) for r in planned] == [("would_delete", "conditional")]
    assert valkey.zscore(due.DUE_KEY, leftover) is not None

    applied = [r for r in m0033.run(ctx, True) if r["key"] == leftover]
    assert [r["status"] for r in applied] == ["deleted"]
    assert valkey.zscore(due.DUE_KEY, leftover) is None
    assert m0033.run(ctx, False) == []

    with psycopg.connect(PG, autocommit=True) as conn:
        conn.execute(_revision_0042().VALIDATE_SQL)
    assert _validated()


def test_the_platform_migration_deletes_a_row_still_there_before_it_validates(leftover: str) -> None:
    revision = _revision_0042()
    with psycopg.connect(PG, autocommit=True) as conn:
        with conn.transaction():
            conn.execute(revision.DELETE_SQL)
            conn.execute(revision.VALIDATE_SQL)
        found = conn.execute("SELECT 1 FROM catalog.schedules WHERE schedule_id = %s", (leftover,)).fetchone()
    assert found is None
    assert _validated()
