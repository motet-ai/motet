"""
Motet - Tenant delete against Postgres

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-10

Description:
    The delete's catalog and vault steps on the test stack's Postgres:
    ``catalog_inventory`` finds the tenant's service accounts, schedules and
    installs, and other tenants' installs of bundles it published;
    ``purge_catalog`` removes every catalog row of the tenant in one
    transaction (its projects with it) and none of another tenant's; the
    vault record's ``delete_home`` removes the tenant's rows, its KEK
    among them, and refuses the platform's home.

Dependencies:
    - Postgres at MOTET_CATALOG_DATABASE_URL / MOTET_POSTGRES_URL (the Docker test stack)
    - motet.core.tenancy.tenant_purge, motet.core.security.vault_record

Usage:
    docker-compose -f tests/docker-compose.test.yml run --rm test-runner \\
        python -m pytest tests/integration/test_tenant_purge_postgres.py -q

Notes:
    - Each test uses its own tenant ids; what it writes for another tenant is removed afterwards.
"""

from __future__ import annotations

import json
import os
import uuid
from typing import Iterator, Tuple

import pytest

pytestmark = [pytest.mark.integration]

PG = os.environ.get("MOTET_CATALOG_DATABASE_URL", "") or os.environ.get("MOTET_POSTGRES_URL", "")
if not PG:
    pytest.skip("No Postgres URL (run in the Docker test stack)", allow_module_level=True)

psycopg = pytest.importorskip("psycopg")

from motet.core.records.postgres import PostgresPool  # noqa: E402
from motet.core.tenancy import tenant_purge  # noqa: E402


@pytest.fixture(scope="module", autouse=True)
def _schema() -> None:
    from motet.core.audit.migrate import upgrade

    upgrade(PG)


@pytest.fixture()
def tenants() -> Iterator[Tuple[str, str]]:
    doomed, other = f"tp-it-{uuid.uuid4().hex[:8]}", f"tp-it-{uuid.uuid4().hex[:8]}"
    yield doomed, other
    pool = PostgresPool(PG, name="tenant-purge-cleanup")
    for tid in (doomed, other):
        tenant_purge.purge_catalog(tid, pool=pool)
    pool.close()


def _seed(conn, tid: str, *, publisher: str) -> None:
    conn.execute("INSERT INTO catalog.tenants (tenant_id, name, status, description, created_at, updated_at) "
                 "VALUES (%s, %s, 'disabled', '', '', '')", (tid, tid))
    conn.execute("INSERT INTO catalog.projects (tenant_id, project_id, name, status, description, created_at, updated_at) "
                 "VALUES (%s, 'prod', 'prod', 'active', '', '', '')", (tid,))
    conn.execute("INSERT INTO catalog.tenant_domains (tenant_id, fields) VALUES (%s, '{}'::jsonb)", (tid,))
    conn.execute("INSERT INTO catalog.revisions (family, owner, rev) VALUES ('tenant', %s, 3), ('budget', %s, 1)",
                 (tid, tid))
    conn.execute("INSERT INTO catalog.service_accounts (ref, tenant_id, name, fields, created_at, expires_at) "
                 "VALUES (%s, %s, 'ci', '{}'::jsonb, now(), now() + interval '1 day')", (f"sah_{tid}", tid))
    conn.execute("INSERT INTO catalog.schedules (schedule_id, tenant_id, project_id, created_by, command_type, "
                 "schedule_type, status, created_at, fields) VALUES (%s, %s, 'prod', 'u', 'core.x', 'delayed', "
                 "'active', now(), '{}'::jsonb)", (f"sch-{tid}", tid))
    conn.execute("INSERT INTO catalog.budgets (tenant_id, fields) VALUES (%s, '{}'::jsonb)", (tid,))
    conn.execute("INSERT INTO catalog.bundle_packages (owner, name, bundle_version, record, published_at) "
                 "VALUES (%s, 'sales', '1.0', '{}'::jsonb, 0)", (tid,))
    conn.execute("INSERT INTO catalog.bundle_installs (owner, name, record) VALUES (%s, 'sales', %s::jsonb)",
                 (tid, json.dumps({"publisher": publisher})))
    conn.execute("INSERT INTO catalog.bundle_publishers (owner) VALUES (%s)", (tid,))
    conn.execute("INSERT INTO catalog.seat_snapshots (snapshot_id, host_id, alias, tenant_id, role, created_at) "
                 "VALUES (%s, '', %s, %s, 'worker', now())", (f"tenant-{tid}-1791400000", f"tenant-{tid}", tid))


def test_the_catalog_purge_takes_every_row_of_the_tenant_and_none_of_anothers(tenants) -> None:
    doomed, other = tenants
    with psycopg.connect(PG, autocommit=True) as conn:
        _seed(conn, doomed, publisher=doomed)
        _seed(conn, other, publisher=doomed)  # the other tenant runs the doomed tenant's bundle
    pool = PostgresPool(PG, name="tenant-purge-it")
    try:
        inventory = tenant_purge.catalog_inventory(doomed, pool=pool)
        assert inventory["service_account_refs"] == [f"sah_{doomed}"]
        assert inventory["schedule_ids"] == [f"sch-{doomed}"] and inventory["installed_bundles"] == ["sales"]
        assert inventory["installs_elsewhere"] == [f"{other}:sales"]

        counts = tenant_purge.purge_catalog(doomed, pool=pool)
        assert counts["catalog.tenants"] == 1 and counts["catalog.revisions"] == 2
        assert counts["catalog.bundle_installs"] == 1 and counts["catalog.service_accounts"] == 1
        assert counts["catalog.seat_snapshots"] == 1
        assert tenant_purge.purge_catalog(doomed, pool=pool)["catalog.tenants"] == 0  # idempotent
    finally:
        pool.close()
    with psycopg.connect(PG) as conn:
        for table, column in tenant_purge.CATALOG_TABLES:
            assert conn.execute(f"SELECT count(*) FROM {table} WHERE {column} = %s", (doomed,)).fetchone()[0] == 0, table
        assert conn.execute("SELECT count(*) FROM catalog.projects WHERE tenant_id = %s", (doomed,)).fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM catalog.tenants WHERE tenant_id = %s", (other,)).fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM catalog.bundle_installs WHERE owner = %s", (other,)).fetchone()[0] == 1


def test_delete_home_takes_the_tenants_vault_rows_and_refuses_the_platforms() -> None:
    from motet.core.security.vault_record import PLATFORM_HOME, PostgresVaultRecord, VaultRow

    dsn = os.environ.get("MOTET_VAULT_DATABASE_URL", "") or PG
    record = PostgresVaultRecord(dsn)
    doomed, other = f"tp-it-{uuid.uuid4().hex[:8]}", f"tp-it-{uuid.uuid4().hex[:8]}"
    for home, cid in ((doomed, f"encryption:tenant:{doomed}"), (doomed, "zoom"), (other, "zoom")):
        record.put(VaultRow(home=home, credential_id=cid, encrypted_data="ct", metadata={"k": "v"}, expires_at=None))
    assert record.delete_home(doomed) == 2
    assert record.get(doomed, "zoom") is None and record.get(other, "zoom") is not None
    with pytest.raises(ValueError):
        record.delete_home(PLATFORM_HOME)
    record.delete_home(other)
