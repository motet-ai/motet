"""
Motet - Admin data access, grants and access rows in Postgres (integration)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-24

Description:
    A scratch database goes through the migrator to head, then:

    - A tenant reads ``with_reason`` until it is set ``off``, and the
      catalog refuses any other value.
    - A grant written through ``PostgresGrantRecord`` comes back from
      ``active_for`` while open and not once it has ended, past its end or
      for another holder; its people and items survive the round trip, and
      the check opens a covered file on it.
    - A case's grant is read back, listed while open (and while recently
      ended, when asked), its end moved, and ended once; an ended grant
      can be neither ended nor moved again.
    - An access row's four columns (``subject_id``, ``access_basis``,
      ``grant_id``, ``item_ref``) are written by the audit store. The
      exceptions view finds the case's read and not a colleague's open of a
      shared file; the file activity view finds both; neither finds an
      ordinary command's row.

Dependencies:
    - psycopg (the test stack's Postgres: a scratch database per test)
    - motet.core.audit.migrate, motet.core.audit.store, motet.core.audit.reader
    - motet.core.privacy.grants, motet.core.privacy.access
    - motet.core.tenancy.tenant_catalog_record

Usage:
    docker-compose -f tests/docker-compose.test.yml run --rm test-runner \\
        python -m pytest tests/integration/test_access_grants_postgres.py -q

Notes:
    - The scratch database is dropped afterwards; the login passwords are
      unset, so the migrator changes no cluster login.
"""

from __future__ import annotations

import os
import uuid
from datetime import datetime, timedelta, timezone
from typing import Iterator
from urllib.parse import urlsplit, urlunsplit

import pytest

pytestmark = [pytest.mark.integration]

PG = os.environ.get("MOTET_CATALOG_DATABASE_URL", "") or os.environ.get("MOTET_POSTGRES_URL", "")
if not PG:
    pytest.skip("No Postgres URL (run in the Docker test stack)", allow_module_level=True)

psycopg = pytest.importorskip("psycopg")

from motet.core.audit import migrate  # noqa: E402
from motet.core.audit.reader import READS_EXCEPTIONS, READS_FILES, AuditQuery, build_query  # noqa: E402
from motet.core.audit.store import row_from_event, write_rows  # noqa: E402
from motet.core.privacy.access import AccessBasis, Item, ItemKind, Reader, content_access  # noqa: E402
from motet.core.privacy.grants import Grant, GrantKind, PostgresGrantRecord  # noqa: E402
from motet.core.records.postgres import PostgresPool  # noqa: E402
from motet.core.tenancy.admin_data_access import AdminDataAccess  # noqa: E402
from motet.core.tenancy.tenant_catalog_record import PostgresTenantCatalogRecord  # noqa: E402

LOGIN_PASSWORD_ENVS = (
    "MOTET_AUDIT_INGEST_DB_PASSWORD", "MOTET_AUDIT_API_DB_PASSWORD", "MOTET_AUDIT_RETENTION_DB_PASSWORD",
    "MOTET_VAULT_DB_PASSWORD", "MOTET_CATALOG_DB_PASSWORD",
)


def _with_database(dsn: str, database: str) -> str:
    parts = urlsplit(dsn)
    return urlunsplit((parts.scheme, parts.netloc, f"/{database}", parts.query, parts.fragment))


@pytest.fixture
def migrated(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    """A scratch database at the migrations' head; its DSN."""
    name = f"grants_{uuid.uuid4().hex[:10]}"
    with psycopg.connect(PG, autocommit=True) as conn:
        conn.execute(f'CREATE DATABASE "{name}"')
    for env in LOGIN_PASSWORD_ENVS:
        monkeypatch.delenv(env, raising=False)
    dsn = _with_database(PG, name)
    try:
        assert migrate.main(["--dsn", dsn]) == 0
        yield dsn
    finally:
        with psycopg.connect(PG, autocommit=True) as conn:
            conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def _tenant_row(tenant_id: str) -> dict:
    now = datetime.now(timezone.utc).isoformat()
    return {"id": tenant_id, "name": tenant_id, "status": "active", "description": "", "created_at": now,
            "updated_at": now, "admin_data_access": AdminDataAccess.WITH_REASON.value}


def test_the_setting_reads_with_reason_until_set_off(migrated: str) -> None:
    pool = PostgresPool(migrated, name="grants_catalog", max_idle=1)
    try:
        record = PostgresTenantCatalogRecord(pool)
        assert record.create_tenant(_tenant_row("acme"))
        row = record.get_tenant("acme")
        assert row is not None and row["admin_data_access"] == "with_reason"
        record.update_tenant({**row, "admin_data_access": "off"})
        assert record.get_tenant("acme")["admin_data_access"] == "off"  # type: ignore[index]
        assert {r["id"]: r["admin_data_access"] for r in record.list_tenants()}["acme"] == "off"
        with pytest.raises(Exception):
            record.update_tenant({**row, "admin_data_access": "everything"})
    finally:
        pool.close()


def test_a_grant_is_active_while_open_and_opens_a_covered_file(migrated: str) -> None:
    pool = PostgresPool(migrated, name="grants_catalog", max_idle=1)
    try:
        PostgresTenantCatalogRecord(pool).create_tenant(_tenant_row("acme"))
        grants = PostgresGrantRecord(pool)
        now = datetime.now(timezone.utc)
        case = Grant(grant_id="case-1", tenant_id="acme", kind=GrantKind.CASE_ACCESS, holder_id="admin",
                     granted_by="admin", starts_at=now - timedelta(minutes=1), ends_at=now + timedelta(days=7),
                     case_id="case-1", name="Departure", reason="Departure review", people=("ada",))
        share = Grant(grant_id="share-1", tenant_id="acme", kind=GrantKind.SUPPORT_SHARE, holder_id="staff",
                      granted_by="ada", starts_at=now - timedelta(minutes=1), items=("file:art-1",))
        ended = Grant(grant_id="case-0", tenant_id="acme", kind=GrantKind.CASE_ACCESS, holder_id="admin",
                      granted_by="admin", starts_at=now - timedelta(days=2), ends_at=now - timedelta(days=1))
        for grant in (case, share, ended):
            grants.create(grant)

        (active,) = grants.active_for("acme", "admin")
        assert active.grant_id == "case-1" and active.people == ("ada",) and active.reason == "Departure review"
        assert [g.items for g in grants.active_for("acme", "staff")] == [("file:art-1",)]
        assert grants.active_for("acme", "someone-else") == []

        item = Item(ItemKind.FILE, "art-1", owner_id="ada", tenant_id="acme", project_id="default")
        access = content_access(Reader("admin", "default", admin=True), item,
                                setting=AdminDataAccess.WITH_REASON, grants=grants.active_for("acme", "admin"))
        assert (access.basis, access.grant_id) == (AccessBasis.CASE, "case-1")
    finally:
        pool.close()


def test_a_case_grant_is_read_listed_renewed_and_closed(migrated: str) -> None:
    pool = PostgresPool(migrated, name="grants_catalog", max_idle=1)
    try:
        PostgresTenantCatalogRecord(pool).create_tenant(_tenant_row("acme"))
        grants = PostgresGrantRecord(pool)
        now = datetime.now(timezone.utc)
        case = Grant(grant_id="case-1", tenant_id="acme", kind=GrantKind.CASE_ACCESS, holder_id="admin",
                     granted_by="admin", starts_at=now - timedelta(minutes=1), ends_at=now + timedelta(days=7),
                     case_id="case-1", name="Departure", reason="HR ticket 88", people=("ada",))
        grants.create(case)
        assert grants.get("acme", "case-1") == case and grants.get("globex", "case-1") is None

        assert grants.set_end("acme", "case-1", now + timedelta(days=30))
        assert grants.get("acme", "case-1").ends_at == now + timedelta(days=30)  # type: ignore[union-attr]
        assert [g.grant_id for g in grants.list_kind("acme", GrantKind.CASE_ACCESS)] == ["case-1"]

        assert grants.end("acme", "case-1", now)
        assert not grants.end("acme", "case-1", now) and not grants.set_end("acme", "case-1", now)
        assert grants.list_kind("acme", GrantKind.CASE_ACCESS) == []  # ended before now
        recent = grants.list_kind("acme", GrantKind.CASE_ACCESS, ended_since=now - timedelta(days=30))
        assert [g.grant_id for g in recent] == ["case-1"] and recent[0].ended_at == now
    finally:
        pool.close()


def test_an_access_row_is_stored_and_found_by_the_access_view(migrated: str) -> None:
    created = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
    base = {"v": "1", "tenant_id": "acme", "principal_id": "admin", "project_id": "default", "created_at": created,
            "event": "completed", "at": repr(datetime.now(timezone.utc).timestamp()), "side": "api"}
    access = row_from_event({**base, "command_id": "act-1", "command_type": "api.file_view", "subject_id": "ada",
                             "access_basis": "case", "grant_id": "case-1", "item_ref": "file:art-1",
                             "detail": "Departure review"})
    shared = row_from_event({**base, "command_id": "act-2", "command_type": "api.file_download",
                             "principal_id": "grace", "subject_id": "ada", "access_basis": "project_share",
                             "item_ref": "file:art-2"})
    ordinary = row_from_event({**base, "command_id": "cmd-1", "command_type": "core.agent_turn"})
    assert access is not None and shared is not None and ordinary is not None

    def _read(conn: object, reads: str) -> list:
        query, params = build_query(AuditQuery(tenant_id="acme", subject_id="ada", reads=reads))
        with conn.cursor() as cur:  # type: ignore[attr-defined]
            cur.execute(query, params)
            columns = [d.name for d in cur.description]
            return [dict(zip(columns, values)) for values in cur.fetchall()]

    with psycopg.connect(migrated, autocommit=True) as conn:
        write_rows(conn, [access, shared, ordinary])
        exceptions = _read(conn, READS_EXCEPTIONS)
        files = _read(conn, READS_FILES)
    assert [r["command_id"] for r in exceptions] == ["act-1"]
    assert (exceptions[0]["access_basis"], exceptions[0]["grant_id"], exceptions[0]["item_ref"]) == (
        "case", "case-1", "file:art-1")
    assert sorted(r["command_id"] for r in files) == ["act-1", "act-2"]
