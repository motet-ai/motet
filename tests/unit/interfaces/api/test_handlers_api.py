"""
Motet - Handlers API tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-21

Description:
    ``/api/v1/handlers`` against ``MemoryRedis``: a tenant admin lists
    their tenant's handlers with counters and backlog, a platform
    admin names a tenant, a plain user is refused, "All Tenants" asks for
    one; pause and resume write the durable control; the detail lists the
    dead letter by event id and kind; replay puts dead batches back on the
    queue; an unknown handler is 404.

Dependencies:
    - motet.interfaces.api.v1.handlers: the router
    - motet.core.event_handlers: handlers, delivery (the dead letter)
    - tests.fixtures.memory_redis: MemoryRedis

Usage:
    pytest tests/unit/interfaces/api/test_handlers_api.py -q
"""

from __future__ import annotations


import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from motet.core.event_handlers import delivery, keys
from motet.core.event_handlers.installed import InstalledHandler
from motet.core.types import Principal
from motet.interfaces.api.shared.auth import get_authenticated_principal
from motet.interfaces.api.v1.handlers import router
from tests.fixtures.memory_redis import MemoryRedis

pytestmark = pytest.mark.unit

ADMIN = Principal(id="admin-user", roles=["motet-admin"], tenant_id="operator")
ACME_ADMIN = Principal(id="acme-admin", roles=["user", "tenant-admin"], tenant_id="acme")
ACME_USER = Principal(id="acme-user", roles=["user"], tenant_id="acme")

SUB = InstalledHandler(id="shop:review", tenant_id="acme", bundle_id="shop", handler="review",
                   kinds=["core.tool_execution_completed"], where={"tool_name": "mcp.github.*"}, batch=20,
                   window_seconds=5, run_as="shop/reviewer", scope="tenant", event_model="CommandCompleted")


@pytest.fixture()
def redis(monkeypatch: pytest.MonkeyPatch) -> MemoryRedis:
    store = MemoryRedis()
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", lambda *a, **k: store)
    for module in ("motet.core.event_handlers.views", "motet.core.event_handlers.delivery"):
        monkeypatch.setattr(f"{module}.tenant_handlers", lambda r, t: [SUB] if t == "acme" else [])
    return store


def _client(principal: Principal) -> TestClient:
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_authenticated_principal] = lambda: principal
    return TestClient(app)


def _dead(redis: MemoryRedis) -> str:
    event = {"kind": "core.tool_execution_completed", "event_id": "e1", "data": {"tool_name": "mcp.github.x"}}
    delivery._dead_letter(redis, "acme", SUB.id, {"batch_id": "b1", "events": [event], "attempt": 3}, "boom", 100.0)
    return "b1"


def test_a_tenant_admin_lists_their_tenants_handlers(redis: MemoryRedis) -> None:
    delivery._queue(redis, "acme", SUB, {"kind": "core.tool_execution_completed", "data": {}}, now=1.0)
    redis.hset(keys.stats_key("acme", SUB.id), mapping={"delivered": "7", "last_delivery_at": "50.0",
                                                        "last_status": "delivered"})
    _dead(redis)
    body = _client(ACME_ADMIN).get("/api/v1/handlers").json()
    assert body["tenant_id"] == "acme"
    (row,) = body["handlers"]
    assert row["id"] == "shop:review" and row["run_as"] == "shop/reviewer" and row["paused"] is False
    assert row["delivered"] == 7 and row["queued"] == 1 and row["dead_letter"] == 1 and row["last_delivery_at"] == 50.0


def test_who_may_read_and_which_tenant(redis: MemoryRedis) -> None:
    assert _client(ACME_USER).get("/api/v1/handlers").status_code == 403
    assert _client(ADMIN).get("/api/v1/handlers").status_code == 400  # All Tenants: pick one
    assert _client(ADMIN).get("/api/v1/handlers?tenant_id=acme").json()["handlers"][0]["id"] == "shop:review"
    assert _client(ACME_ADMIN).get("/api/v1/handlers?tenant_id=globex").status_code == 403
    assert _client(ACME_ADMIN).get("/api/v1/handlers/shop:missing").status_code == 404


def test_pause_resume_detail_and_replay(redis: MemoryRedis) -> None:
    client = _client(ACME_ADMIN)
    paused = client.patch("/api/v1/handlers/shop:review", json={"paused": True}).json()
    assert paused["paused"] is True and paused["paused_by"] == "acme-admin"
    assert redis.xrange("acme:changes:acme")[-1][1]["member"] == "shop:review"
    assert client.patch("/api/v1/handlers/shop:review", json={"paused": False}).json()["paused"] is False

    _dead(redis)
    detail = client.get("/api/v1/handlers/shop:review").json()
    assert detail["dead_batches"] == [{"batch_id": "b1", "project_id": "default", "attempts": 3, "error": "boom", "at": 100.0,
                                       "events": [{"event_id": "e1", "kind": "core.tool_execution_completed"}]}]
    assert client.post("/api/v1/handlers/shop:review/replay", json={}).json() == {
        "handler_id": "shop:review", "replayed": 1}
    after = client.get("/api/v1/handlers/shop:review").json()
    assert after["dead_batches"] == [] and after["queued"] == 1 and after["replayed"] == 1
