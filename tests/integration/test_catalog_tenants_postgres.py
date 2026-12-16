"""
Motet - Tenants, projects and compute domains on Postgres and Valkey (integration)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-11

Description:
    The tenant catalog with its real stores: ``PostgresTenantCatalogRecord``
    against the test stack's Postgres (every write bumps the tenant's
    revision in the same transaction; deleting a tenant deletes its projects),
    and ``TenantRegistry`` / ``TenantDomainRegistry`` on a real Valkey (the
    projection script runs as Lua, refuses an older revision, and the
    reconcile rebuilds the domain and the index after the Valkey database is
    flushed).

Dependencies:
    - psycopg, redis (the test stack's Postgres and Valkey)
    - motet.core.audit.migrate: upgrade
    - motet.core.tenancy: tenant_catalog_record, tenant_projection, the registries

Usage:
    docker-compose -f tests/docker-compose.test.yml run --rm test-runner \
        python -m pytest tests/integration/test_catalog_tenants_postgres.py -q

Notes:
    - Valkey database 13 is this file's own and is flushed; tenants are
      unique per test and their rows are deleted afterwards.
"""

from __future__ import annotations

import os
import uuid
from typing import Any, Iterator
from urllib.parse import urlsplit, urlunsplit

import pytest

pytestmark = [pytest.mark.integration, pytest.mark.requires_redis]

PG = os.environ.get("MOTET_CATALOG_DATABASE_URL", "") or os.environ.get("MOTET_POSTGRES_URL", "")
if not PG:
    pytest.skip("No Postgres URL (run in the Docker test stack)", allow_module_level=True)

psycopg = pytest.importorskip("psycopg")
redis_lib = pytest.importorskip("redis")

from motet.core.distributed.tenant_keys import tenant_key  # noqa: E402
from motet.core.records.cache import ProjectionOp, project  # noqa: E402
from motet.core.records.postgres import PostgresPool  # noqa: E402
from motet.core.tenancy.tenant_catalog_record import PostgresTenantCatalogRecord  # noqa: E402
from motet.core.tenancy.tenant_domains import TenantDomainRegistry  # noqa: E402
from motet.core.tenancy.tenant_projection import DOMAIN_LOGICAL  # noqa: E402
from motet.core.tenancy.tenant_projection import (  # noqa: E402
    TENANT_INDEX_KEY,
    reconcile_tenant_projection,
    revision_key,
)
from motet.core.tenancy.tenant_registry import TenantRegistry  # noqa: E402


@pytest.fixture(scope="module", autouse=True)
def _schema() -> None:
    from motet.core.audit.migrate import upgrade

    upgrade(PG)


@pytest.fixture()
def tenant() -> Iterator[str]:
    name = f"tc-it-{uuid.uuid4().hex[:10]}"
    yield name
    with psycopg.connect(PG, autocommit=True) as conn:
        conn.execute("DELETE FROM catalog.tenants WHERE tenant_id = %s", (name,))
        conn.execute("DELETE FROM catalog.tenant_domains WHERE tenant_id = %s", (name,))
        conn.execute("DELETE FROM catalog.revisions WHERE family = 'tenant' AND owner = %s", (name,))


@pytest.fixture()
def record() -> Iterator[PostgresTenantCatalogRecord]:
    pool = PostgresPool(PG, name="catalog-tenants-it")
    yield PostgresTenantCatalogRecord(pool)
    pool.close()


@pytest.fixture()
def valkey() -> Iterator[Any]:
    base = urlsplit(os.environ.get("MOTET_REDIS_URL", "redis://redis:6379/1"))
    client = redis_lib.Redis.from_url(urlunsplit(base._replace(path="/13")), decode_responses=True)
    client.flushdb()
    yield client
    client.flushdb()


def test_every_write_bumps_the_revision_and_a_tenant_takes_its_projects(record, tenant: str) -> None:
    row = {"id": tenant, "name": "T", "status": "active", "description": "", "created_at": "c", "updated_at": "u",
           "admin_data_access": "with_reason"}
    assert record.create_tenant(row) is True
    assert record.create_tenant(row) is False
    assert record.create_project({**row, "tenant_id": tenant, "id": "prod"}) is True
    record.put_domain(tenant, {"tenant_id": tenant, "status": "ready"})
    assert record.update_domain(tenant, {"status": "suspended"}) is True

    rev, fields, status, file_sharing, workflow_sharing, agent_accounts, services = record.snapshot(tenant)
    assert rev == 4 and fields == {"tenant_id": tenant, "status": "suspended"} and status == "active"
    assert file_sharing == {"prod": "members"} and workflow_sharing == {"prod": "members"}
    assert list(agent_accounts) == ["prod"] and services == {}
    assert [m["id"] for m in record.list_projects(tenant)] == ["prod"]

    record.delete_tenant(tenant)
    assert record.list_projects(tenant) == []
    assert record.snapshot(tenant)[0] == 5 and record.snapshot(tenant)[2] is None


def test_the_projection_survives_a_flush_and_refuses_an_older_revision(record, valkey, tenant: str) -> None:
    TenantRegistry(redis_client=valkey, record=record).create_tenant(tenant_id=tenant)
    domains = TenantDomainRegistry(redis_client=valkey, record=record)
    domains.upsert_domain(tenant_id=tenant, status="ready", desired_workers=3)
    domains.set_catalog_version(tenant, 7)
    key = tenant_key(tenant, DOMAIN_LOGICAL)
    current = int(valkey.get(revision_key(tenant)))

    assert project(valkey, revision_key(tenant), current - 1, [ProjectionOp.hash(key, {"status": "stale"})]) is False
    assert valkey.hget(key, "status") == "ready"
    assert tenant in valkey.smembers(TENANT_INDEX_KEY)

    valkey.flushdb()
    assert domains.get_domain(tenant) is None
    report = reconcile_tenant_projection(valkey, record, force=True)

    assert tenant in report["rebuilt"]
    rebuilt = domains.get_domain(tenant)
    assert rebuilt is not None and rebuilt.status == "ready" and rebuilt.desired_workers == 3
    assert rebuilt.catalog_version == 0  # derived: the next materialization writes it again
    assert tenant in valkey.smembers(TENANT_INDEX_KEY)
