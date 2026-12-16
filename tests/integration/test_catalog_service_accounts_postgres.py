"""
Motet - Service accounts on Postgres and Valkey (integration)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-10

Description:
    Service accounts with their real stores: ``PostgresServiceAccountRecord``
    against the test stack's Postgres (insert, get in any state, revoke
    once, list active rows), ``ServiceAccountManager`` on a real Valkey
    (the shared fill script runs as Lua; an account and a revocation survive
    the Valkey database being flushed), and the ``motet_catalog_service``
    login that reaches the catalog tables and nothing else.

Dependencies:
    - psycopg, redis (the test stack's Postgres and Valkey)
    - motet.core.audit.migrate: upgrade, provision_logins
    - motet.core.security: service_accounts, service_account_record

Usage:
    docker-compose -f tests/docker-compose.test.yml run --rm test-runner \
        python -m pytest tests/integration/test_catalog_service_accounts_postgres.py -q

Notes:
    - Valkey database 13 is this file's own and is flushed; tenants are
      unique per test and their rows are deleted afterwards.
"""

from __future__ import annotations

import os
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Iterator
from urllib.parse import quote, urlsplit, urlunsplit

import pytest

pytestmark = [pytest.mark.integration, pytest.mark.requires_redis]

PG = os.environ.get("MOTET_CATALOG_DATABASE_URL", "") or os.environ.get("MOTET_POSTGRES_URL", "")
if not PG:
    pytest.skip("No Postgres URL (run in the Docker test stack)", allow_module_level=True)

psycopg = pytest.importorskip("psycopg")
redis_lib = pytest.importorskip("redis")

from motet.core.records.postgres import PostgresPool  # noqa: E402
from motet.core.security.service_account_record import (  # noqa: E402
    PostgresServiceAccountRecord,
    ServiceAccountRow,
)
from motet.core.security.service_accounts import ServiceAccountManager, token_ref  # noqa: E402


@pytest.fixture(scope="module", autouse=True)
def _schema() -> None:
    from motet.core.audit.migrate import upgrade

    upgrade(PG)


@pytest.fixture()
def tenant() -> Iterator[str]:
    name = f"sa-it-{uuid.uuid4().hex[:10]}"
    yield name
    with psycopg.connect(PG, autocommit=True) as conn:
        conn.execute("DELETE FROM catalog.service_accounts WHERE tenant_id LIKE %s", (f"{name}%",))


@pytest.fixture()
def record() -> Iterator[PostgresServiceAccountRecord]:
    pool = PostgresPool(PG, name="catalog-it")
    yield PostgresServiceAccountRecord(pool)
    pool.close()


@pytest.fixture()
def valkey() -> Iterator[Any]:
    base = urlsplit(os.environ.get("MOTET_REDIS_URL", "redis://redis:6379/1"))
    client = redis_lib.Redis.from_url(urlunsplit(base._replace(path="/13")), decode_responses=True)
    client.flushdb()
    yield client
    client.flushdb()


def _row(ref: str, tenant: str, **extra: Any) -> ServiceAccountRow:
    now = datetime.now(timezone.utc)
    values = dict(ref=ref, tenant_id=tenant, project_id="prod", name="ci", fields={"id": ref, "name": "ci"},
                  created_at=now, expires_at=now + timedelta(days=1))
    values.update(extra)
    return ServiceAccountRow(**values)


def test_the_record_keeps_accounts_and_their_revocation(record: PostgresServiceAccountRecord, tenant: str) -> None:
    record.insert(_row("sah_" + "a" * 32, tenant))
    record.insert(_row("sah_" + "b" * 32, tenant, project_id="staging"))
    record.insert(_row("sah_" + "c" * 32, tenant, expires_at=datetime.now(timezone.utc) - timedelta(minutes=1)))

    assert record.get("sah_" + "a" * 32).fields == {"id": "sah_" + "a" * 32, "name": "ci"}
    assert {r.ref for r in record.list_active(tenant)} == {"sah_" + "a" * 32, "sah_" + "b" * 32}
    assert [r.ref for r in record.list_active(tenant, "staging")] == ["sah_" + "b" * 32]
    assert record.revoke("sah_" + "a" * 32, datetime.now(timezone.utc)) is True
    assert record.revoke("sah_" + "a" * 32, datetime.now(timezone.utc)) is False
    assert record.get("sah_" + "a" * 32).revoked_at is not None  # get sees any state
    assert {r.ref for r in record.list_active(tenant)} == {"sah_" + "b" * 32}


def test_accounts_and_revocations_survive_a_valkey_flush(record, valkey, tenant: str) -> None:
    manager = ServiceAccountManager(valkey, record=record)
    keep = manager.create_service_account(name="keep", tenant_id=tenant, project_id="prod", roles=["ci"],
                                          created_by="it")
    drop = manager.create_service_account(name="drop", tenant_id=tenant, project_id="prod", roles=["ci"],
                                          created_by="it")
    assert manager.verify_service_account(keep) is not None
    assert valkey.get(f"motet:auth:service_account:{token_ref(keep)}") == tenant  # filled by the Lua script
    assert manager.revoke_service_account(drop) is True

    valkey.flushdb()

    assert manager.verify_service_account(keep).tenant_id == tenant
    assert manager.verify_service_account(drop) is None
    assert {m.name for m in manager.list_service_accounts(tenant_id=tenant)} == {"keep"}


def _login_url(login: str, password: str) -> str:
    parts = urlsplit(PG)
    netloc = f"{quote(login)}:{quote(password)}@{parts.hostname}" + (f":{parts.port}" if parts.port else "")
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


def test_the_catalog_login_reaches_the_catalog_and_nothing_else(monkeypatch: pytest.MonkeyPatch, tenant: str) -> None:
    from motet.core.audit.migrate import provision_logins

    for name in ("MOTET_AUDIT_INGEST_DB_PASSWORD", "MOTET_AUDIT_API_DB_PASSWORD", "MOTET_AUDIT_RETENTION_DB_PASSWORD",
                 "MOTET_VAULT_DB_PASSWORD"):
        monkeypatch.delenv(name, raising=False)
    password = uuid.uuid4().hex
    monkeypatch.setenv("MOTET_CATALOG_DB_PASSWORD", password)
    assert provision_logins(PG) == ["motet_catalog_service"]
    url = _login_url("motet_catalog_service", password)

    pool = PostgresPool(url, name="catalog-login-it")
    record = PostgresServiceAccountRecord(pool)
    record.insert(_row("sah_" + "d" * 32, tenant))
    assert record.get("sah_" + "d" * 32) is not None
    pool.close()
    refused = 0
    with psycopg.connect(url, autocommit=True) as conn:
        for statement in ("SELECT 1 FROM vault.credentials LIMIT 1",
                          "SELECT 1 FROM audit.command_events LIMIT 1",
                          "CREATE TABLE catalog.sneaky (id int)",
                          "TRUNCATE catalog.service_accounts"):
            try:
                conn.execute(statement)
            except psycopg.errors.InsufficientPrivilege:
                refused += 1
    assert refused == 4
