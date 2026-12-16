"""
Motet - Memories API: a bundle's project facts in Manage (integration)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-13

Description:
    The tenant-admin routes over a bundle's project facts, through the
    FastAPI app with a tenant admin's service account, the facts written
    the way a bundle writes them (``store_bundle_project_fact`` on the
    same Valkey):

    - a fact waiting for review is listed in ``/facts/project`` (status
      held, review, the bundle) and never in the person's ``/facts``;
    - approve makes it current and the person sees it, with the bundle;
      reject deletes it; only a held bundle fact can be approved or
      rejected (404 otherwise);
    - forget-bundle deletes every fact of one bundle and no other's;
    - each action is an Audit row naming the bundle, never the text.

Dependencies:
    - tests.integration.api.test_memories_api: the app runner and env
    - tests.fixtures.catalog_projects: a tenant admin's service account

Usage:
    docker-compose -f tests/docker-compose.test.yml run --rm test-runner \\
        pytest tests/integration/api/test_memories_bundle_project_facts.py -q

Notes:
    - The test runner has vector memory off, so facts are KV rows only.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any, Dict, Iterator, Tuple

import httpx
import pytest

from motet.core.audit.events import audit_stream_key
from motet.core.distributed.redis_manager import get_redis_manager, get_sync_redis_client
from motet.core.memory.manager import MemoryManager
from motet.core.memory.policy import MemoryPolicyDocument, resolve
from motet.core.memory.redis_store import RedisStore
from motet.core.security.service_accounts import ServiceAccountManager
from motet.core.types import FactSource, MemoryScopeType
from motet.core.utils.redis_decode import redis_text
from tests.fixtures.catalog_projects import create_catalogued_service_account
from tests.integration.api.test_memories_api import _run

pytestmark = pytest.mark.integration

BUNDLE = "acme-crm"
PROJECT = "production"


@pytest.fixture
def admin() -> Iterator[Tuple[Dict[str, str], str]]:
    """A tenant admin's service account in its own tenant, and the tenant."""
    redis_client = get_sync_redis_client("test_memories_bundle_facts")
    manager = ServiceAccountManager(redis_client)
    tenant = f"mem-bf-{uuid.uuid4().hex[:8]}"
    token = create_catalogued_service_account(
        manager, name="test-memories-bundle-facts", tenant_id=tenant, project_id=PROJECT,
        roles=["tenant-admin", "user"], created_by="test@example.com", expires_days=1,
    )
    yield {"X-API-Key": "test-key", "Authorization": f"Bearer {token}", "Content-Type": "application/json"}, tenant
    manager.revoke_service_account(token)


def _bundle_writer(tenant: str, policy: str = "review") -> Tuple[MemoryManager, SimpleNamespace]:
    """A memory manager over the test stack's Valkey that writes as bundle code does."""
    client = get_redis_manager().get_sync_binary_client("memory_store")
    stack = SimpleNamespace(config=None, vector=None,
                            memory=RedisStore(redis_client=client, project_id="default", tenant_id="_stack"))
    manager = MemoryManager(stack)
    doc = MemoryPolicyDocument(bundle_project_facts=policy)  # type: ignore[arg-type]
    manager.policy_resolver = lambda identity, bundle_id=None: resolve(
        doc, project_id=identity.project_id, agent_id=None, agent_extraction_default=False, bundle_id=bundle_id)
    ctx = SimpleNamespace(tenant_id=tenant, project_id=PROJECT, principal_id="ada", conversation_id=None,
                          agent_id=None, metadata={}, task_id="", command_id="bundle-cmd")
    manager._get_motet_context_best_effort = lambda: ctx
    return manager, ctx


def _audit_types(tenant: str) -> list[Tuple[str, str, str]]:
    client = get_sync_redis_client("test_memories_bundle_facts")
    out = []
    for _, fields in client.xrange(audit_stream_key(tenant)):
        row = {redis_text(k): redis_text(v) for k, v in fields.items()}
        if row.get("command_type", "").startswith("memory.project_fact"):
            out.append((row["command_type"], row.get("task_id", ""), row.get("detail", "")))
    return out


def test_an_admin_reviews_a_bundles_project_facts(admin: Tuple[Dict[str, str], str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOTET_AUDIT_ENABLED", "true")  # the suite turns audit off
    headers, tenant = admin
    writer, ctx = _bundle_writer(tenant)
    fiscal = writer.store_bundle_project_fact(content="Our fiscal year starts in April", bundle_id=BUNDLE,
                                              kind="knowledge", subject="fiscal year start", motet_context=ctx)
    regions = writer.store_bundle_project_fact(content="Our regions are EMEA and APAC", bundle_id=BUNDLE,
                                               kind="knowledge", subject="regions", motet_context=ctx)
    admin_fact = writer.store_memory(content="Our offices close at noon on Fridays", type="fact", long_term=True,
                                     scope=MemoryScopeType.GLOBAL, source=FactSource.ADMIN, motet_context=ctx)["id"]

    async def flow(client: httpx.AsyncClient) -> None:
        listed = await client.get("/api/v1/memories/facts/project", headers=headers)
        assert listed.status_code == 200, listed.text
        by_id = {f["id"]: f for f in listed.json()["facts"]}
        held = by_id[fiscal["id"]]
        assert held["status"] == "held" and held["review"] is True
        assert held["source"] == "bundle" and held["bundle_id"] == BUNDLE and held["owner"] == "organization"

        mine = await client.get("/api/v1/memories/facts", headers=headers)
        assert fiscal["id"] not in {f["id"] for f in mine.json()["facts"]}

        approved = await client.post(f"/api/v1/memories/facts/project/{fiscal['id']}/approve", headers=headers,
                                     json={})
        assert approved.status_code == 200, approved.text
        assert approved.json()["status"] == "current"
        mine = (await client.get("/api/v1/memories/facts", headers=headers)).json()["facts"]
        shown = next(f for f in mine if f["id"] == fiscal["id"])
        assert shown["status"] == "current" and shown["bundle_id"] == BUNDLE

        rejected = await client.post(f"/api/v1/memories/facts/project/{regions['id']}/reject", headers=headers,
                                     json={})
        assert rejected.status_code == 200, rejected.text
        again = await client.post(f"/api/v1/memories/facts/project/{regions['id']}/approve", headers=headers,
                                  json={})
        assert again.status_code == 404
        not_held = await client.post(f"/api/v1/memories/facts/project/{admin_fact}/reject", headers=headers,
                                     json={})
        assert not_held.status_code == 404

        only_bundle = await client.get(f"/api/v1/memories/facts/project?bundle_id={BUNDLE}", headers=headers)
        assert [f["id"] for f in only_bundle.json()["facts"]] == [fiscal["id"]]

        forgot = await client.post("/api/v1/memories/facts/project/forget-bundle", headers=headers,
                                   json={"bundle_id": BUNDLE})
        assert forgot.status_code == 200, forgot.text
        assert forgot.json()["deleted"] == 1
        left = (await client.get("/api/v1/memories/facts/project", headers=headers)).json()["facts"]
        assert [f["id"] for f in left] == [admin_fact]

    _run(flow)

    rows = _audit_types(tenant)
    assert [r[0] for r in rows] == [
        "memory.project_fact_written", "memory.project_fact_written", "memory.project_fact_approved",
        "memory.project_fact_rejected", "memory.project_facts_forgotten",
    ]
    assert all(task == f"bundle:{BUNDLE}" for _, task, _ in rows)
    assert all("April" not in detail and "EMEA" not in detail for _, _, detail in rows)
    assert "subject=fiscal year start" in rows[2][2] and "count=1" in rows[4][2]


@pytest.mark.parametrize("method,path", [
    ("POST", "/api/v1/memories/facts/project/x/approve"),
    ("POST", "/api/v1/memories/facts/project/x/reject"),
    ("POST", "/api/v1/memories/facts/project/forget-bundle"),
])
def test_review_routes_need_a_sign_in(method: str, path: str) -> None:
    async def flow(client: httpx.AsyncClient) -> None:
        response = await client.request(method, path, json={"bundle_id": BUNDLE})
        assert response.status_code == 401, response.text

    _run(flow)


def test_review_routes_need_a_tenant_admin() -> None:
    redis_client = get_sync_redis_client("test_memories_bundle_facts")
    manager = ServiceAccountManager(redis_client)
    tenant = f"mem-bf-{uuid.uuid4().hex[:8]}"
    token = create_catalogued_service_account(
        manager, name="test-memories-member", tenant_id=tenant, project_id=PROJECT, roles=["user"],
        created_by="test@example.com", expires_days=1,
    )
    headers: Dict[str, Any] = {"X-API-Key": "test-key", "Authorization": f"Bearer {token}",
                               "Content-Type": "application/json"}
    try:
        async def flow(client: httpx.AsyncClient) -> None:
            response = await client.post("/api/v1/memories/facts/project/forget-bundle", headers=headers,
                                         json={"bundle_id": BUNDLE})
            assert response.status_code == 403, response.text

        _run(flow)
    finally:
        manager.revoke_service_account(token)
