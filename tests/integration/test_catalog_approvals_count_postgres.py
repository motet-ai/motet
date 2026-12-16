"""
Motet - Approvals record: the waiting count on Postgres

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-27

Description:
    ``PostgresApprovalRecord.count_pending`` on the real ``catalog.approvals``
    table: requests still pending and not yet expired count; decided ones,
    expired ones and another organization's do not.

Dependencies:
    - Postgres at MOTET_CATALOG_DATABASE_URL or MOTET_POSTGRES_URL (the Docker test stack)
    - motet.core.oversight.approvals: PostgresApprovalRecord, Approval

Usage:
    docker-compose -f tests/docker-compose.test.yml run --rm test-runner \\
        python -m pytest tests/integration/test_catalog_approvals_count_postgres.py -q

Notes:
    - Each test uses its own organization ids and deletes its rows after.
"""

from __future__ import annotations

import os
import uuid
from datetime import datetime, timedelta, timezone
from typing import Iterator

import pytest

pytestmark = [pytest.mark.integration]

PG = os.environ.get("MOTET_CATALOG_DATABASE_URL", "") or os.environ.get("MOTET_POSTGRES_URL", "")
if not PG:
    pytest.skip("No Postgres URL (run in the Docker test stack)", allow_module_level=True)

psycopg = pytest.importorskip("psycopg")

from motet.core.oversight.approvals import Approval, PostgresApprovalRecord, Status  # noqa: E402
from motet.core.records.postgres import PostgresPool  # noqa: E402


@pytest.fixture(scope="module", autouse=True)
def _schema() -> None:
    from motet.core.audit.migrate import upgrade

    upgrade(PG)


@pytest.fixture()
def tenants() -> Iterator[tuple]:
    names = (f"ap-it-{uuid.uuid4().hex[:10]}", f"ap-it-{uuid.uuid4().hex[:10]}")
    with psycopg.connect(PG, autocommit=True) as conn:
        for name in names:  # approvals belong to an organization the catalog knows
            conn.execute("INSERT INTO catalog.tenants (tenant_id, name, status, description, created_at, updated_at) "
                         "VALUES (%s, %s, 'active', '', '', '')", (name, name))
    yield names
    with psycopg.connect(PG, autocommit=True) as conn:
        conn.execute("DELETE FROM catalog.approvals WHERE tenant_id = ANY(%s)", (list(names),))
        conn.execute("DELETE FROM catalog.tenants WHERE tenant_id = ANY(%s)", (list(names),))


@pytest.fixture()
def record() -> Iterator[PostgresApprovalRecord]:
    pool = PostgresPool(PG, name="catalog-approvals-it")
    yield PostgresApprovalRecord(pool)
    pool.close()


def _request(tenant: str, *, expires_in: timedelta) -> Approval:
    now = datetime.now(timezone.utc)
    return Approval(approval_id=uuid.uuid4().hex, tenant_id=tenant, principal_id="ada",
                    checkpoint_id=uuid.uuid4().hex, created_at=now, expires_at=now + expires_in,
                    project_id="default", agent_id="core.default", conversation_id="c1", task_id=uuid.uuid4().hex,
                    tool_names=("mcp.github.create_issue",))


def test_the_waiting_count_is_pending_unexpired_requests_of_the_organization(record: PostgresApprovalRecord,
                                                                               tenants: tuple) -> None:
    acme, other = tenants
    waiting = [_request(acme, expires_in=timedelta(hours=1)) for _ in range(2)]
    decided = _request(acme, expires_in=timedelta(hours=1))
    lapsed = _request(acme, expires_in=timedelta(seconds=-1))  # past its end; the sweep has not run yet
    for approval in [*waiting, decided, lapsed, _request(other, expires_in=timedelta(hours=1))]:
        assert record.insert(approval)
    assert record.decide(acme, decided.approval_id, status=Status.APPROVED, decided_by="admin", note="",
                         edited=False, decision_sealed=None)
    assert record.count_pending(acme) == 2
    assert record.count_pending(other) == 1
