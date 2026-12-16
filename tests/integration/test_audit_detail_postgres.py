"""
Motet - Audit rows carry a detail (integration, Postgres)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-11

Description:
    Platform migration ``0022_command_events_detail`` on the test stack's
    Postgres, in a scratch database: an API action's event with a
    ``detail`` (an admin's reason for viewing a person's memory) is written
    by the ingest's upsert, kept when a later event for the same command
    has none, and read back by the audit reader under the tenant's read
    role and the admin role.

Dependencies:
    - psycopg (the test stack's Postgres: a scratch database for the test)
    - motet.core.audit.migrate: Alembic to head on the scratch database
    - motet.core.audit.events, store, reader

Usage:
    docker-compose -f tests/docker-compose.test.yml run --rm --no-deps -e MOTET_VAULT_DATABASE_URL= \\
        test-runner pytest tests/integration/test_audit_detail_postgres.py -q

Notes:
    - The scratch database is dropped afterwards, so the shared test
      database is never moved to a revision the base branch does not know.
"""

from __future__ import annotations

import os
import uuid
from typing import Iterator
from urllib.parse import urlsplit, urlunsplit

import pytest

pytestmark = [pytest.mark.integration]

PG = os.environ.get("MOTET_POSTGRES_URL", "")


@pytest.fixture
def scratch() -> Iterator[str]:
    if not PG:
        pytest.skip("needs the test stack's Postgres (MOTET_POSTGRES_URL)")
    import psycopg

    name = f"auditdetail_{uuid.uuid4().hex[:10]}"
    with psycopg.connect(PG, autocommit=True) as conn:
        conn.execute(f'CREATE DATABASE "{name}"')
    parts = urlsplit(PG)
    dsn = urlunsplit((parts.scheme, parts.netloc, f"/{name}", parts.query, parts.fragment))
    try:
        from motet.core.audit.migrate import upgrade

        from motet.core.audit.store import forget_partitions

        upgrade(dsn, retries=3, retry_delay=2.0)
        # The process remembers which months have partitions; a new database has none.
        forget_partitions()
        yield dsn
    finally:
        with psycopg.connect(PG, autocommit=True) as conn:
            conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def test_an_api_actions_detail_is_stored_and_read_back(scratch: str) -> None:
    import psycopg

    from motet.core.audit import events as ev
    from motet.core.audit.reader import AuditQuery, list_events
    from motet.core.audit.store import row_from_event, write_rows

    tenant = f"t-{uuid.uuid4().hex[:8]}"
    fields = ev._identity_fields({
        "command_id": "view-1", "command_type": "api.memory_view", "task_id": "principal:ada",
        "tenant_id": tenant, "project_id": "default", "principal_id": "admin",
        "created_at": "2026-10-12T10:00:00",
    })
    fields.update({"event": ev.STATUS_COMPLETED, "at": "1760263200.0", "side": "api", "worker_id": "",
                   "detail": "Support ticket 4411"})
    later = {**fields, "detail": ""}
    with psycopg.connect(scratch) as conn:
        write_rows(conn, [row_from_event(fields)])
        write_rows(conn, [row_from_event(later)])  # a later event without a detail keeps the first

    for admin in (False, True):
        rows, _cursor = list_events(AuditQuery(tenant_id=tenant), admin=admin, url=scratch)
        assert [(r["command_type"], r["task_id"], r["detail"]) for r in rows] == [
            ("api.memory_view", "principal:ada", "Support ticket 4411")]
