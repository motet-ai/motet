"""
Motet - Manage List Scope Helper Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    Unit tests for Manage header-selector authorization and bundle targeting.

Dependencies:
    - motet.interfaces.api.shared.scope
    - motet.core.types.Principal

Usage:
    pytest tests/unit/interfaces/api/test_manage_list_scope.py -q

Notes:
    - No app, client or Redis: authorize_manage_app_scope is called with a
      platform admin and a tenant user; a foreign tenant from a user is a
      403 HTTPException, an omitted scope stays the union.
    - targeting_allows_scope reads a bundle's targeting dict; an empty dict
      is visible in every scope.
    - The MCP server tests patch ``server_control`` (statuses, end_seats,
      set_disabled) and TenantDomainRegistry, so the routes run without
      Redis: an organization's records, every organization's for a platform
      admin who names none, and the restart, disable and enable of one
      organization's server.
"""

from __future__ import annotations

import pytest
from fastapi import HTTPException

from motet.core.types import Principal
from motet.interfaces.api.shared.scope import (
    ManageAppScope,
    authorize_manage_app_scope,
    targeting_allows_scope,
)


def _admin() -> Principal:
    return Principal(id="admin", roles=["motet-admin"], tenant_id="operator", project_id="default")


def _user() -> Principal:
    return Principal(id="user", roles=["user"], tenant_id="acme", project_id="default")


def test_authorize_omitted_scope_stays_union() -> None:
    authorized = authorize_manage_app_scope(_admin(), ManageAppScope())
    assert authorized.tenant_id is None
    assert authorized.project_id is None


def test_authorize_allows_admin_foreign_tenant() -> None:
    authorized = authorize_manage_app_scope(_admin(), ManageAppScope(tenant_id="acme"))
    assert authorized.tenant_id == "acme"


def test_authorize_rejects_user_foreign_tenant() -> None:
    with pytest.raises(HTTPException) as exc:
        authorize_manage_app_scope(_user(), ManageAppScope(tenant_id="platform"))
    assert exc.value.status_code == 403


def test_targeting_union_includes_tenant_bundles() -> None:
    scope = ManageAppScope()
    assert targeting_allows_scope({"tenant_ids": ["acme"]}, scope) is True
    assert targeting_allows_scope({"tenant_ids": ["other"]}, scope) is True
    assert targeting_allows_scope({}, scope) is True


def test_targeting_selected_tenant_hides_other() -> None:
    scope = ManageAppScope(tenant_id="acme")
    assert targeting_allows_scope({"tenant_ids": ["acme"]}, scope) is True
    assert targeting_allows_scope({"tenant_ids": ["other"]}, scope) is False
    assert targeting_allows_scope({}, scope) is True
    assert targeting_allows_scope({"project_ids": ["prod"]}, scope) is True


def _status(service_id: str, status: str = "running", **more):
    from motet.core.mcp.server_control import MCPServiceStatus

    return MCPServiceStatus(service_id=service_id, status=status, healthy=status != "disabled", updated_at=1.0, **more)


def _mcp_client(principal: Principal):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from motet.interfaces.api.shared.auth import get_authenticated_principal
    from motet.interfaces.api.v1 import mcp as mcp_api

    app = FastAPI()
    app.include_router(mcp_api.router)
    app.dependency_overrides[get_authenticated_principal] = lambda: principal
    return TestClient(app)


def test_an_organizations_statuses_are_its_servers_and_the_platform_has_none(monkeypatch) -> None:
    from motet.interfaces.api.v1.mcp import organization_statuses

    read = []

    def _statuses(tenant_id, **kw):
        read.append(tenant_id)
        return [_status("weather")]

    monkeypatch.setattr("motet.core.mcp.server_control.server_statuses", _statuses)
    assert [r.service_id for r in organization_statuses("acme")] == ["weather"]
    assert organization_statuses("platform") == [] and organization_statuses("") == []
    assert read == ["acme"]


def test_the_servers_list_is_one_organizations_or_every_ones_for_a_platform_admin(monkeypatch) -> None:
    from types import SimpleNamespace

    by_tenant = {"acme": [_status("weather", instance_count=1, instance_ids=["mcp_1"], tool_names=["forecast"],
                                  last_error="boom\n  Traceback")],
                 "globex": [_status("github", "disabled", disabled=True)]}
    monkeypatch.setattr("motet.core.mcp.server_control.server_statuses",
                        lambda tenant_id, **kw: by_tenant.get(tenant_id, []))
    monkeypatch.setattr("motet.core.tenancy.tenant_domains.TenantDomainRegistry", lambda: SimpleNamespace(
        list_domains=lambda: [SimpleNamespace(tenant_id="globex"), SimpleNamespace(tenant_id="acme")]))

    everyone = _mcp_client(_admin()).get("/api/v1/mcp/servers").json()["servers"]
    assert [(s["tenant_id"], s["service_id"], s["status"]) for s in everyone] == [
        ("acme", "weather", "running"), ("globex", "github", "disabled")]
    assert "manager_id" not in everyone[0] and everyone[0]["instance_ids"] == ["mcp_1"]
    assert everyone[0]["tool_count"] == 1

    one = _mcp_client(_admin()).get("/api/v1/mcp/servers", params={"tenant_id": "globex"}).json()["servers"]
    assert [s["service_id"] for s in one] == ["github"]

    own = _mcp_client(_user()).get("/api/v1/mcp/servers").json()["servers"]
    # An organization sees its server's state, not the seats behind it, and a short last error.
    assert [(s["tenant_id"], s["service_id"], s["instance_ids"], s["last_error"]) for s in own] == [
        ("acme", "weather", [], "boom")]
    assert _mcp_client(_user()).get("/api/v1/mcp/servers", params={"tenant_id": "globex"}).status_code == 403


def test_restart_disable_and_enable_act_on_the_named_organization_for_a_platform_admin(monkeypatch) -> None:
    done = []
    monkeypatch.setattr("motet.core.mcp.server_control.end_seats",
                        lambda tenant_id, service_id, **kw: done.append(("end", tenant_id, service_id)) or 1.0)
    monkeypatch.setattr("motet.core.mcp.server_control.set_disabled",
                        lambda tenant_id, service_id, disabled, **kw:
                        done.append(("disable" if disabled else "enable", tenant_id, service_id)) or disabled)
    client = _mcp_client(_admin())
    restarted = client.post("/api/v1/mcp/servers/weather/restart", params={"tenant_id": "acme"})
    assert restarted.status_code == 200 and restarted.json() == {
        "status": "done", "op": "restart", "service_id": "weather", "tenant_id": "acme", "changed": True}
    assert client.post("/api/v1/mcp/servers/weather/disable", params={"tenant_id": "acme"}).json()["changed"] is True
    assert client.post("/api/v1/mcp/servers/weather/enable", params={"tenant_id": "acme"}).json()["changed"] is False
    assert done == [("end", "acme", "weather"), ("disable", "acme", "weather"), ("enable", "acme", "weather")]

    # No organization named, or the platform's own: nothing to act on.
    assert client.post("/api/v1/mcp/servers/weather/restart").status_code == 400
    assert client.post("/api/v1/mcp/servers/weather/restart", params={"tenant_id": "platform"}).status_code == 400
    # An organization's own people do not restart, disable or enable.
    assert _mcp_client(_user()).post("/api/v1/mcp/servers/weather/disable").status_code == 403
    # Registering and unregistering a server are not routes.
    assert client.post("/api/v1/mcp/servers/weather/register", params={"tenant_id": "acme"}).status_code == 404
    assert client.delete("/api/v1/mcp/servers/weather", params={"tenant_id": "acme"}).status_code in (404, 405)
    assert len(done) == 3


def test_a_caller_without_global_scope_is_held_to_its_own_tenant_when_none_is_given() -> None:
    """Review item 2: an omitted tenant meant All Tenants for everyone; on main the
    commands list filtered by the caller's tenant."""
    user = _user()
    authorized = authorize_manage_app_scope(user, ManageAppScope())
    assert authorized.tenant_id == user.tenant_id and authorized.tenant_id
    own = authorize_manage_app_scope(user, ManageAppScope(tenant_id=user.tenant_id))
    assert own.tenant_id == user.tenant_id
    # ...so another tenant's targeted rows are hidden from it.
    assert targeting_allows_scope({"tenant_ids": ["someone-else"]}, authorized) is False

