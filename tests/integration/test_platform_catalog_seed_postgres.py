"""
Motet - A fresh stack's platform and operator tenants come from the migrator (integration)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-16

Description:
    A fresh stack's database, created empty for the test in the Docker test
    stack's Postgres, goes through the migrator exactly as a stack's
    startup runs it (``python -m motet.core.audit.migrate``: Alembic to
    head, the logins, the ``platform`` and ``operator`` seeds). The API is then served over
    that database with nothing else written and no ``ensure-defaults``:

    - With the schema at head but no seed, the API key's project route
      answers 404 ``project_not_found`` and the platform admin
      (``motet-admin`` in ``operator``) cannot read ``platform``.
    - After the migrator, the API key's project route and the platform
      admin's project route (both in ``operator``) answer 200, the platform
      admin reads ``platform`` with its ``default`` project, the catalog
      holds ``operator`` and ``platform`` alone (no sample ``acme``), and a
      second migrator run changes nothing.

Dependencies:
    - psycopg (the test stack's Postgres: a scratch database per test)
    - motet.core.audit.migrate: the migrator's entry point
    - httpx ASGI transport over ``motet.interfaces.http.create_app``
    - motet.core.tenancy.tenant_catalog_record: the API's catalog record,
      pointed at the scratch database for the test

Usage:
    docker-compose -f tests/docker-compose.test.yml run --rm test-runner \\
        python -m pytest tests/integration/test_platform_catalog_seed_postgres.py -q

Notes:
    - The scratch database is dropped afterwards. The migrations' group
      roles are cluster-wide and created only when missing; the login
      passwords are unset for the test, so no login is changed.
    - Only the tenant catalog record is swapped; the project check and the
      tenants API both read it, and neither reads the Valkey projection.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from typing import Any, Dict, Iterator, Tuple
from urllib.parse import urlsplit, urlunsplit

import httpx
import pytest

pytestmark = [pytest.mark.integration, pytest.mark.requires_redis]

PG = os.environ.get("MOTET_CATALOG_DATABASE_URL", "") or os.environ.get("MOTET_POSTGRES_URL", "")
if not PG:
    pytest.skip("No Postgres URL (run in the Docker test stack)", allow_module_level=True)

psycopg = pytest.importorskip("psycopg")

from motet.core.audit import migrate  # noqa: E402
from motet.core.records.postgres import PostgresPool  # noqa: E402
from motet.core.tenancy import tenant_catalog_record as tcr  # noqa: E402
from motet.interfaces.api.shared.projects import forget_project_status  # noqa: E402
from motet.interfaces.http import create_app  # noqa: E402

API_KEY = "fresh-stack-key"
PLATFORM_ADMIN = {"X-Principal-Id": "root", "X-Tenant-Id": "operator", "X-Roles": "motet-admin"}
LOGIN_PASSWORD_ENVS = (
    "MOTET_AUDIT_INGEST_DB_PASSWORD", "MOTET_AUDIT_API_DB_PASSWORD", "MOTET_AUDIT_RETENTION_DB_PASSWORD",
    "MOTET_VAULT_DB_PASSWORD", "MOTET_CATALOG_DB_PASSWORD",
)


def _with_database(dsn: str, database: str) -> str:
    parts = urlsplit(dsn)
    return urlunsplit((parts.scheme, parts.netloc, f"/{database}", parts.query, parts.fragment))


@pytest.fixture
def fresh_stack(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    """An empty database the API's tenant catalog reads; its DSN."""
    name = f"fresh_{uuid.uuid4().hex[:10]}"
    with psycopg.connect(PG, autocommit=True) as conn:
        conn.execute(f'CREATE DATABASE "{name}"')
    dsn = _with_database(PG, name)
    for env in LOGIN_PASSWORD_ENVS:
        monkeypatch.delenv(env, raising=False)
    monkeypatch.delenv("MOTET_PROJECT_ID", raising=False)
    monkeypatch.setenv("MOTET_API_KEY", API_KEY)
    monkeypatch.setenv("MOTET_ALLOW_INSECURE_PRINCIPAL_HEADERS", "true")
    monkeypatch.setenv("MOTET_JWT_JWKS_URL", "")
    monkeypatch.setenv("MOTET_JWT_PUBLIC_KEY_PEM", "")
    pool = PostgresPool(dsn, name="fresh_stack_catalog", max_idle=1)
    previous = tcr.record_slot.take()
    tcr.record_slot.set(tcr.PostgresTenantCatalogRecord(pool))
    forget_project_status()
    try:
        yield dsn
    finally:
        tcr.record_slot.set(previous)
        forget_project_status()
        pool.close()
        with psycopg.connect(PG, autocommit=True) as conn:
            conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def _requests() -> Dict[str, Tuple[int, Any]]:
    """The routes a fresh stack's operator calls first: status and body of each."""
    async def _run() -> Dict[str, Tuple[int, Any]]:
        transport = httpx.ASGITransport(app=create_app())
        async with httpx.AsyncClient(transport=transport, base_url="http://test", timeout=30) as http:
            calls = {
                "api_key_project": http.get("/api/v1/schedules", headers={"X-API-Key": API_KEY}),
                "admin_project": http.get("/api/v1/schedules", headers=PLATFORM_ADMIN),
                "admin_platform": http.get("/api/v1/tenants/platform", params={"include_projects": "true"},
                                           headers=PLATFORM_ADMIN),
                "admin_catalog": http.get("/api/v1/tenants", headers=PLATFORM_ADMIN),
            }
            answers = {}
            for key, call in calls.items():
                response = await call
                answers[key] = (response.status_code, response.json())
            return answers

    forget_project_status()
    return asyncio.run(_run())


def test_a_fresh_stack_serves_the_platform_once_the_migrator_ran_without_ensure_defaults(fresh_stack: str) -> None:
    migrate.upgrade(fresh_stack, retries=3, retry_delay=2.0)
    before = _requests()
    assert before["api_key_project"][0] == 404 and before["api_key_project"][1]["code"] == "project_not_found"
    assert before["admin_platform"][0] == 404, before["admin_platform"]

    assert migrate.main(["--dsn", fresh_stack]) == 0
    after = _requests()
    assert after["api_key_project"][0] == 200, after["api_key_project"]
    assert after["admin_project"][0] == 200, after["admin_project"]
    status, platform = after["admin_platform"]
    assert status == 200, platform
    assert platform["status"] == "active"
    assert [(p["id"], p["status"]) for p in platform["projects"]] == [("default", "active")]
    status, catalog = after["admin_catalog"]
    assert status == 200 and catalog["is_platform_admin"] is True, catalog
    assert sorted(t["id"] for t in catalog["tenants"]) == ["operator", "platform"]


def test_a_second_migrator_run_on_a_fresh_stack_changes_nothing(fresh_stack: str) -> None:
    assert migrate.main(["--dsn", fresh_stack]) == 0
    with psycopg.connect(fresh_stack) as conn:
        first = conn.execute("SELECT owner, rev FROM catalog.revisions ORDER BY family, owner").fetchall()
        rows = conn.execute("SELECT tenant_id, project_id, status FROM catalog.projects ORDER BY tenant_id").fetchall()
    assert rows == [("operator", "default", "active"), ("platform", "default", "active")]
    assert migrate.main(["--dsn", fresh_stack]) == 0
    with psycopg.connect(fresh_stack) as conn:
        assert conn.execute("SELECT owner, rev FROM catalog.revisions ORDER BY family, owner").fetchall() == first
        assert conn.execute("SELECT tenant_id, project_id, status FROM catalog.projects ORDER BY tenant_id").fetchall() == rows
