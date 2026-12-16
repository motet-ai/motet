"""
Motet - Surfaces Catalog API Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-08

Description:
    Unit tests for /api/v1/surfaces and an agent's surface allow-list
    override, at tenant scope: a member lists its tenant's catalog, its
    admin creates, edits and deletes the tenant's own surfaces and sets
    overrides, another tenant's admin is refused, and a platform admin
    names any tenant with ``tenant_id``. A chat names a surface in the
    caller's tenant's catalog, and the agent listing shows the listing
    tenant's override.

Usage:
    pytest tests/unit/interfaces/api/test_surfaces_api.py -q
"""

from __future__ import annotations

from typing import Any, Dict, List

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from motet.core.surfaces import registry as sr
from motet.core.surfaces import set_bundle_surfaces
from motet.core.types import Principal
from motet.interfaces.api.shared.auth import get_authenticated_principal, get_current_principal
from motet.interfaces.api.v1.agents import router as agents_router
from motet.interfaces.api.v1.surfaces import router as surfaces_router
from tests.fixtures.memory_redis import MemoryRedis

pytestmark = pytest.mark.unit


def _under(namespace, entries):
    """Surface entries as a bundle's catalog carries them: each with its namespace."""
    return [{**entry, "namespace": namespace} for entry in entries]

PLATFORM_ADMIN = Principal(id="root", roles=["motet-admin"], tenant_id="operator")
ACME_ADMIN = Principal(id="admin@acme", roles=["tenant-admin"], tenant_id="acme")
ACME_USER = Principal(id="user@acme", roles=["user"], tenant_id="acme")
GLOBEX_ADMIN = Principal(id="admin@globex", roles=["tenant-admin"], tenant_id="globex")
BUILTINS = {"demo_chat", "openai_compat", "ops_dashboard", "cli"}


@pytest.fixture(autouse=True)
def fake_redis(monkeypatch: pytest.MonkeyPatch) -> MemoryRedis:
    fake = MemoryRedis()
    monkeypatch.setattr(sr, "_redis", lambda: fake)
    return fake


@pytest.fixture(autouse=True)
def audits(monkeypatch: pytest.MonkeyPatch) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    monkeypatch.setattr("motet.core.audit.events.record_api_action", lambda row, strict=False: rows.append(row))
    return rows


def _client(principal: Principal) -> TestClient:
    app = FastAPI()
    app.include_router(surfaces_router)
    app.include_router(agents_router)
    app.dependency_overrides[get_authenticated_principal] = lambda: principal
    app.dependency_overrides[get_current_principal] = lambda: principal
    return TestClient(app)


def _ids(client: TestClient, query: str = "") -> set:
    response = client.get(f"/api/v1/surfaces{query}")
    assert response.status_code == 200, response.text
    return {s["id"] for s in response.json()["surfaces"]}


def test_a_member_lists_its_tenants_catalog() -> None:
    set_bundle_surfaces("acme", "cursor", _under("cursor", [{"id": "cursor_ide"}]), actor="bundle:cursor")
    response = _client(ACME_USER).get("/api/v1/surfaces")
    body = response.json()
    assert {s["id"] for s in body["surfaces"]} == BUILTINS | {"cursor.cursor_ide"}
    assert (body["tenant_id"], body["can_manage"]) == ("acme", False)
    bundle = next(s for s in body["surfaces"] if s["id"] == "cursor.cursor_ide")
    assert (bundle["source"], bundle["bundle_id"], bundle["builtin"]) == ("bundle:cursor", "cursor", False)


def test_the_tenants_admin_manages_its_own_surfaces(audits: List[Dict[str, Any]]) -> None:
    admin = _client(ACME_ADMIN)
    assert admin.get("/api/v1/surfaces").json()["can_manage"] is True
    create = admin.post("/api/v1/surfaces", json={"id": "partner_portal", "display_name": "Partner Portal"})
    assert create.status_code == 201, create.text
    assert (create.json()["source"], create.json()["created_by"]) == ("tenant", "admin@acme")
    assert "partner_portal" in _ids(_client(ACME_USER))
    assert "partner_portal" not in _ids(_client(GLOBEX_ADMIN))

    patched = admin.patch("/api/v1/surfaces/partner_portal", json={"display_name": "Partners"})
    assert patched.status_code == 200 and patched.json()["display_name"] == "Partners"
    assert admin.delete("/api/v1/surfaces/partner_portal").status_code == 204
    assert [(a["command_type"], a["tenant_id"]) for a in audits] == [
        ("api.surface_create", "acme"), ("api.surface_update", "acme"), ("api.surface_delete", "acme")]


def test_a_member_and_another_tenants_admin_cannot_write() -> None:
    assert _client(ACME_USER).post("/api/v1/surfaces", json={"id": "x_surface"}).status_code == 403
    refused = _client(GLOBEX_ADMIN).post("/api/v1/surfaces?tenant_id=acme", json={"id": "x_surface"})
    assert refused.status_code == 403
    assert _client(GLOBEX_ADMIN).get("/api/v1/surfaces?tenant_id=acme").status_code == 403


def test_a_platform_admin_names_the_tenant() -> None:
    root = _client(PLATFORM_ADMIN)
    assert root.post("/api/v1/surfaces?tenant_id=acme", json={"id": "partner_portal"}).status_code == 201
    assert "partner_portal" in _ids(root, "?tenant_id=acme")
    assert "partner_portal" not in _ids(root)  # the platform's own catalog


def test_built_in_and_bundle_surfaces_cannot_be_changed() -> None:
    set_bundle_surfaces("acme", "cursor", _under("cursor", [{"id": "cursor_ide"}]), actor="bundle:cursor")
    admin = _client(ACME_ADMIN)
    assert admin.delete("/api/v1/surfaces/demo_chat").status_code == 400
    assert admin.delete("/api/v1/surfaces/cursor.cursor_ide").status_code == 400
    assert admin.patch("/api/v1/surfaces/cursor.cursor_ide", json={"display_name": "x"}).status_code == 400
    assert admin.post("/api/v1/surfaces", json={"id": "demo_chat"}).status_code == 409


def test_invalid_and_dotted_ids_are_refused_and_kebab_case_is_accepted() -> None:
    admin = _client(ACME_ADMIN)
    assert admin.post("/api/v1/surfaces", json={"id": "Bad Id"}).status_code == 400
    assert admin.post("/api/v1/surfaces", json={"id": "cursor.mine"}).status_code == 400
    create = admin.post("/api/v1/surfaces", json={"id": "memo-intake", "display_name": "MEMO Intake"})
    assert create.status_code == 201, create.text


def test_an_agent_override_is_the_tenants(audits: List[Dict[str, Any]]) -> None:
    admin = _client(ACME_ADMIN)
    updated = admin.put("/api/v1/agents/core.default/surfaces", json={"allowed_surface_ids": ["demo_chat", "cli"]})
    assert updated.status_code == 200, updated.text
    assert updated.json()["allowed_surface_ids"] == ["demo_chat", "cli"]
    assert sr.SurfaceRegistry("acme").get_agent_allowlist_overlay("core.default") == (True, ["demo_chat", "cli"])
    assert sr.SurfaceRegistry("globex").get_agent_allowlist_overlay("core.default") == (False, None)

    assert _client(ACME_USER).put("/api/v1/agents/core.default/surfaces", json={"clear": True}).status_code == 403
    cleared = admin.put("/api/v1/agents/core.default/surfaces", json={"clear": True})
    assert cleared.status_code == 200
    assert sr.SurfaceRegistry("acme").get_agent_allowlist_overlay("core.default") == (False, None)
    assert [a["command_type"] for a in audits] == ["api.surface_override_set", "api.surface_override_clear"]


def test_clearing_a_bundle_agents_override_answers_with_its_own_list(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    lookups: List[tuple] = []

    def _agent(raw_id: Any, tenant_id: Any) -> tuple:
        lookups.append((raw_id, tenant_id))
        return raw_id, SimpleNamespace(allowed_surface_ids=["cli"])

    monkeypatch.setattr("motet.core.agents.agent_for_tenant", _agent)
    admin = _client(ACME_ADMIN)

    updated = admin.put("/api/v1/agents/support.helper/surfaces", json={"allowed_surface_ids": ["demo_chat"]})
    assert updated.status_code == 200 and updated.json()["allowed_surface_ids"] == ["demo_chat"]
    cleared = admin.put("/api/v1/agents/support.helper/surfaces", json={"clear": True})
    assert cleared.status_code == 200 and cleared.json()["allowed_surface_ids"] == ["cli"]
    assert lookups == [("support.helper", "acme")] * 2


def test_an_agent_whose_config_cannot_be_read_gets_no_override_written(monkeypatch: pytest.MonkeyPatch) -> None:
    def _unreadable(raw_id: Any, tenant_id: Any) -> tuple:
        raise ConnectionError("valkey down")

    monkeypatch.setattr("motet.core.agents.agent_for_tenant", _unreadable)

    response = _client(ACME_ADMIN).put("/api/v1/agents/support.helper/surfaces", json={"allowed_surface_ids": ["demo_chat"]})

    assert response.status_code == 500
    assert sr.SurfaceRegistry("acme").get_agent_allowlist_overlay("support.helper") == (False, None)


def test_an_override_names_surfaces_in_the_tenants_catalog() -> None:
    response = _client(ACME_ADMIN).put("/api/v1/agents/core.default/surfaces",
                                       json={"allowed_surface_ids": ["partner_portal"]})
    assert response.status_code == 400


def test_a_chat_names_a_surface_in_the_callers_tenant() -> None:
    from motet.core.commands.public_errors import PublicErrorException
    from motet.interfaces.api.v1.chat import _require_surface

    sr.SurfaceRegistry("acme").create(surface_id="partner_portal", created_by="admin@acme")
    assert _require_surface("partner_portal", "core.default", None, "acme") == "partner_portal"
    assert _require_surface("demo_chat", "core.default", None, "globex") == "demo_chat"
    with pytest.raises(PublicErrorException, match="partner_portal"):
        _require_surface("partner_portal", "core.default", None, "globex")

    sr.SurfaceRegistry("acme").set_agent_allowlist("core.default", ["demo_chat"], actor="admin@acme")
    with pytest.raises(PublicErrorException, match="not allowed on surface partner_portal"):
        _require_surface("partner_portal", "core.default", None, "acme")
    assert _require_surface("cli", "core.default", None, "globex") == "cli"  # globex has no override


def test_the_agent_listing_shows_the_listing_tenants_override() -> None:
    from motet.core.agents.discovery import list_visible_agents

    sr.SurfaceRegistry("acme").set_agent_allowlist("core.default", ["cli"], actor="admin@acme")
    acme = {a["qualified_id"]: a for a in list_visible_agents(["motet-admin"], tenant_id="acme")}
    globex = {a["qualified_id"]: a for a in list_visible_agents(["motet-admin"], tenant_id="globex")}
    assert acme["core.default"]["allowed_surface_ids"] == ["cli"]
    assert globex["core.default"]["allowed_surface_ids"] != ["cli"]
