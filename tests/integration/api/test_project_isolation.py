"""
Motet - Two projects of one tenant through the API (integration)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-12

Description:
    One person in one tenant with two projects, ``default`` and
    ``staging``, against the Docker test stack's Valkey and Postgres
    catalog:

    - A fact stored in one project (its encrypted row through
      ``RedisStore``) is listed by ``GET /api/v1/memories/facts`` in that
      project and never in the other.
    - A project created through ``POST /api/v1/tenants/{id}/projects`` is in
      the very next ``GET /api/v1/tenants/{id}?include_projects=true``.

Dependencies:
    - httpx ASGI transport over ``motet.interfaces.http.create_app``
    - motet.core.memory: ``RedisStore`` on the stack's Valkey, the fact record
    - tests.fixtures.catalog_projects: the tenant and its projects in the catalog

Usage:
    docker-compose -f tests/docker-compose.test.yml run --rm test-runner \\
        pytest tests/integration/api/test_project_isolation.py -q

Notes:
    - Dev principal headers name the person; ``X-Project-Id`` names the
      project; the project create runs as the tenant's admin (``X-Roles``).
    - Each run uses a fresh tenant; its rows stay, as a provisioned tenant's would.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timezone
from typing import Dict

import httpx
import pytest

from motet.core.types import MemoryItem
from motet.interfaces.http import create_app
from tests.fixtures.catalog_projects import provision_catalog_project

PROJECTS = ("default", "staging")


@pytest.fixture
def api_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key, value in {
        "MOTET_API_KEY": "test-key",
        "MOTET_ALLOW_INSECURE_PRINCIPAL_HEADERS": "true",
        "MOTET_JWT_JWKS_URL": "",
        "MOTET_JWT_PUBLIC_KEY_PEM": "",
        "MOTET_ENABLE_MEMORY": "true",
        "MOTET_MEMORY_BACKEND": "redis",
        "MOTET_ENABLE_VECTOR_MEMORY": "false",
    }.items():
        monkeypatch.setenv(key, value)


def _person(tenant: str, project: str) -> Dict[str, str]:
    return {"X-Principal-Id": "ada", "X-Tenant-Id": tenant, "X-Project-Id": project}


@pytest.mark.integration
def test_a_fact_written_in_one_project_is_not_listed_in_the_other(
    api_env: None, isolated_async_redis: None
) -> None:
    from motet.core.distributed.redis_manager import get_redis_manager
    from motet.core.memory.facts import new_fact_record
    from motet.core.memory.redis_store import RedisStore

    tenant = f"iso-{uuid.uuid4().hex[:8]}"
    provision_catalog_project(tenant, "staging")
    client = get_redis_manager().get_sync_binary_client("memory_store")
    stored: Dict[str, str] = {}
    for project in PROJECTS:
        item = MemoryItem(
            id=f"fact-{project}-{uuid.uuid4().hex[:8]}", type="fact", scope_type="principal",
            content=f"Your favorite color in {project} is {'green' if project == 'default' else 'blue'}",
            tenant_id=tenant, project_id=project, principal_id="ada", created_at=datetime.now(timezone.utc),
            fact=new_fact_record(source="user_stated", kind="preference", subject="favorite color",
                                 created_by="test"),
        )
        RedisStore(redis_client=client, project_id=project, tenant_id=tenant).upsert(item)
        stored[project] = item.id

    async def _run() -> None:
        transport = httpx.ASGITransport(app=create_app())
        async with httpx.AsyncClient(transport=transport, base_url="http://test", timeout=60) as http:
            for project, other in (("default", "staging"), ("staging", "default")):
                listed = await http.get("/api/v1/memories/facts", headers=_person(tenant, project))
                assert listed.status_code == 200, listed.text
                body = listed.json()
                assert body["project_id"] == project
                ids = [fact["id"] for fact in body["facts"]]
                assert stored[project] in ids and stored[other] not in ids, (project, ids)

    asyncio.run(_run())


@pytest.mark.integration
def test_a_created_project_is_in_the_next_organization_read(api_env: None) -> None:
    tenant = f"iso-{uuid.uuid4().hex[:8]}"
    provision_catalog_project(tenant)
    admin = {"X-Principal-Id": "ada", "X-Tenant-Id": tenant, "X-Roles": "tenant-admin"}

    async def _run() -> None:
        transport = httpx.ASGITransport(app=create_app())
        async with httpx.AsyncClient(transport=transport, base_url="http://test", timeout=30) as http:
            created = await http.post(f"/api/v1/tenants/{tenant}/projects",
                                      json={"id": "gamma", "name": "Gamma"}, headers=admin)
            assert created.status_code == 201, created.text
            read = await http.get(f"/api/v1/tenants/{tenant}", params={"include_projects": "true"},
                                  headers=admin)
            assert read.status_code == 200, read.text
            assert [p["id"] for p in read.json()["projects"]] == ["default", "gamma"]

    asyncio.run(_run())
