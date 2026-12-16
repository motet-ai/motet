"""
Motet - MCP Server Gallery API Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    ``/api/v1/mcp/gallery``: only a tenant admin lists, installs or removes
    a gallery server. Install audits, then runs ``core.install_bundle`` for
    the organization with the publisher named and the review (the tools
    turned off; a scope only when it differs from the package's), then sets
    the review's rules; a version that is neither the newest nor the one
    installed is refused, and so is a server the gallery does not list.
    Remove undeploys it for the organization and drops the review's rules.
    An install whose seat class is above the organization's plan's largest
    (the class chosen, or the version's minimum with none chosen) is
    refused before the audit; the listing carries the classes it may
    choose and the plan's largest. A review that says whether the
    organization trusts the server to change its tools sets it after the
    install, and the listing answers it with what the server changed.

Dependencies:
    - fastapi.testclient on a bare app with the MCP router
    - motet.interfaces.api.v1.mcp: the routes under test

Usage:
    pytest tests/unit/interfaces/api/test_gallery_api.py -q

Notes:
    - The gallery and the deploy commands are stubbed: ``_invoke_async``
      records the command and answers as a successful install.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from motet.core.bundles.seat_settings import PlanCaps
from motet.core.mcp import tenant_server_admin as admin
from motet.core.types import Principal
from motet.interfaces.api.shared.auth import get_authenticated_principal
from motet.interfaces.api.v1 import deploy as deploy_api
from motet.interfaces.api.v1 import mcp as mcp_api

pytestmark = pytest.mark.unit

ACME_ADMIN = Principal(id="acme-admin", roles=["user", "tenant-admin"], tenant_id="acme")
ACME_USER = Principal(id="acme-user", roles=["user"], tenant_id="acme")
FLOOR = {"visibility": "project", "lifecycle_duration": "permanent"}


def _server(installed: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    return {"server_id": "weather", "publisher": "platform", "name": "Weather", "remote": False,
            "newest": {"version": "w2", "auth": "none", "floor": FLOOR, "choices": [FLOOR],
                       "tools": [{"name": "get_daily"},
                                 {"name": "get_alerts"}]},
            "installed": installed}


class _World:
    def __init__(self) -> None:
        self.dependents: List[str] = []
        self.calls: List[str] = []
        self.commands: List[Any] = []
        self.server: Optional[Dict[str, Any]] = _server()
        self.catalog: Dict[str, Any] = {"type": "mcp", "server": {}}
        self.caps = PlanCaps()


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    w = _World()

    async def invoke(command: Any) -> Dict[str, Any]:
        w.commands.append(command)
        w.calls.append(f"command:{type(command.data).__name__}")
        return {"status": "success", "data": {"bundle_id": "weather", "deploy_status": "success"}}

    monkeypatch.setattr("motet.core.mcp.gallery.gallery_server", lambda tenant, server_id: w.server)
    monkeypatch.setattr("motet.core.mcp.gallery.gallery", lambda tenant: [w.server] if w.server else [])
    monkeypatch.setattr(deploy_api, "_invoke_async", invoke)
    # No installed package depends on a server unless a test says so.
    monkeypatch.setattr("motet.core.bundles.dependencies.dependents", lambda redis_client, tenant, ids: w.dependents)
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", lambda: object())
    # The version's catalog and the organization's plan: a small server under the default plan, unless a test says.
    monkeypatch.setattr("motet.core.mcp.gallery._version_catalog",
                        lambda publisher, server_id, version: dict(w.catalog))
    monkeypatch.setattr("motet.core.bundles.seat_settings.plan_caps", lambda tenant, domain=None: w.caps)
    monkeypatch.setattr(admin, "audit", lambda kind, tenant, server_id, actor, detail: w.calls.append(f"audit:{kind}"))
    monkeypatch.setattr(admin, "apply_review_rules",
                        lambda tenant, server_id, tools, actor: w.calls.append("rules") or {"added": [], "removed": []})
    monkeypatch.setattr(admin, "remove_review_rules",
                        lambda tenant, server_id, actor: w.calls.append("drop_rules") or ["mcp.weather.get_alerts"])
    monkeypatch.setattr(admin, "clear_tool_views", lambda tenant, server_id: w.calls.append("clear_views"))
    return w


def _client(principal: Principal) -> TestClient:
    app = FastAPI()
    app.include_router(mcp_api.router)
    app.dependency_overrides[get_authenticated_principal] = lambda: principal
    return TestClient(app)


def _body(**extra: Any) -> Dict[str, Any]:
    body: Dict[str, Any] = {"tools": [{"name": "get_daily", "state": "offered", "rule": "none"},
                                      {"name": "get_alerts", "state": "off", "rule": "approve"}]}
    body.update(extra)
    return body


def test_only_a_tenant_admin_uses_the_gallery(world: _World) -> None:
    assert _client(ACME_USER).get("/api/v1/mcp/gallery").status_code == 403
    assert _client(ACME_USER).put("/api/v1/mcp/gallery/weather", json=_body()).status_code == 403
    listed = _client(ACME_ADMIN).get("/api/v1/mcp/gallery")
    assert listed.status_code == 200 and listed.json()["servers"][0]["server_id"] == "weather"


def test_install_audits_then_installs_with_the_review_then_sets_the_rules(world: _World) -> None:
    got = _client(ACME_ADMIN).put("/api/v1/mcp/gallery/weather", json=_body(visibility="user"))
    assert got.status_code == 200, got.json()
    assert world.calls == [f"audit:{admin.AUDIT_ADDED}", "command:InstallBundleData", "rules"]
    data = world.commands[0].data
    assert (data.bundle_id, data.bundle_version, data.tenant_ids, data.publisher) == ("weather", "w2", ["acme"],
                                                                                      "platform")
    assert data.mcp_review.tools_off == ["get_alerts"]
    assert data.mcp_review.instance == {"visibility": "user", "lifecycle_duration": "permanent"}
    world.commands.clear()
    _client(ACME_ADMIN).put("/api/v1/mcp/gallery/weather", json=_body())
    assert world.commands[0].data.mcp_review.instance == {}  # the package's own scope


def test_an_unknown_server_or_version_is_refused_before_anything_runs(world: _World) -> None:
    assert _client(ACME_ADMIN).put("/api/v1/mcp/gallery/weather", json=_body(version="w0")).status_code == 422
    world.server = None
    assert _client(ACME_ADMIN).put("/api/v1/mcp/gallery/nope", json=_body()).status_code == 404
    assert world.commands == []


def test_remove_undeploys_for_the_organization_and_drops_the_rules(world: _World) -> None:
    assert _client(ACME_ADMIN).delete("/api/v1/mcp/gallery/weather").status_code == 404  # not installed
    world.server = _server(installed={"version": "w1", "instance": {}, "tools_off": [], "follow": "pin",
                                      "update": {"version": "w2", "changes": {}}})
    got = _client(ACME_ADMIN).delete("/api/v1/mcp/gallery/weather")
    assert got.status_code == 200 and got.json()["removed_rules"] == ["mcp.weather.get_alerts"]
    assert world.calls == [f"audit:{admin.AUDIT_REMOVED}", "command:UndeployBundleData", "clear_views", "drop_rules"]
    data = world.commands[0].data
    assert (data.bundle_id, data.tenant_ids, data.publisher) == ("weather", ["acme"], "platform")
    # The installed version may be reviewed again, not only the newest.
    assert _client(ACME_ADMIN).put("/api/v1/mcp/gallery/weather", json=_body(version="w1")).status_code == 200


def test_remove_is_refused_before_the_audit_while_an_installed_package_depends_on_it(world: _World) -> None:
    world.server = _server(installed={"version": "w1", "instance": {}, "tools_off": [], "follow": "pin",
                                      "update": {"version": "w2", "changes": {}}})
    world.dependents = ["forecast"]
    got = _client(ACME_ADMIN).delete("/api/v1/mcp/gallery/weather")
    assert got.status_code == 422
    assert got.json()["detail"] == ("weather is not removed: acme runs forecast, which depends on it. "
                                    "Uninstall it first, in Packages")
    assert world.calls == []


def test_a_server_that_signs_in_with_the_organizations_key_needs_it_and_stores_it_first(
        world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    stored: Dict[str, str] = {}
    monkeypatch.setattr("motet.interfaces.api.v1.vault.get_vault_service", lambda: object())
    monkeypatch.setattr(admin, "key_stored", lambda vault, tenant, server_id: server_id in stored)
    monkeypatch.setattr(admin, "store_key", lambda vault, tenant, server_id, key, actor:
                        world.calls.append("store_key") or stored.__setitem__(server_id, key))
    monkeypatch.setattr(admin, "delete_key", lambda vault, tenant, server_id, actor:
                        world.calls.append("delete_key") or bool(stored.pop(server_id, None)))
    world.server = {**_server(), "server_id": "github", "name": "GitHub",
                    "newest": {**_server()["newest"], "auth": "key", "org_key": True}}
    refused = _client(ACME_ADMIN).put("/api/v1/mcp/gallery/github", json=_body())
    assert refused.status_code == 422 and "organization's key" in refused.json()["detail"]
    assert world.commands == []
    got = _client(ACME_ADMIN).put("/api/v1/mcp/gallery/github", json=_body(key="github_pat_x"))
    assert got.status_code == 200, got.json()
    assert world.calls[:2] == ["store_key", f"audit:{admin.AUDIT_ADDED}"] and stored == {"github": "github_pat_x"}
    world.server = {**world.server, "installed": {"version": "w2", "follow": "pin"}}
    listed = _client(ACME_ADMIN).get("/api/v1/mcp/gallery").json()["servers"][0]
    assert listed["newest"]["org_key"] is True and listed["installed"]["key_stored"] is True
    again = _client(ACME_ADMIN).put("/api/v1/mcp/gallery/github", json=_body())  # the stored key is kept
    assert again.status_code == 200 and world.calls.count("store_key") == 1
    removed = _client(ACME_ADMIN).delete("/api/v1/mcp/gallery/github")
    assert removed.status_code == 200 and removed.json()["key_deleted"] is True and stored == {}


def test_an_install_above_the_organizations_plan_is_refused_before_anything_runs(world: _World) -> None:
    world.caps = PlanCaps(max_size="medium")
    chosen = _client(ACME_ADMIN).put("/api/v1/mcp/gallery/weather", json=_body(size_class="large"))
    assert chosen.status_code == 422
    assert chosen.json()["detail"] == ("Weather cannot run that way for 'acme': 'large' is above 'medium', the "
                                       "largest your plan allows")
    # With no class chosen, a version whose minimum is above the plan's largest is refused as a package's is.
    world.catalog = {"type": "mcp", "server": {}, "resources": {"min_size": "large"}}
    floor = _client(ACME_ADMIN).put("/api/v1/mcp/gallery/weather", json=_body())
    assert floor.status_code == 422 and "needs at least 'large', above 'medium'" in floor.json()["detail"]
    assert world.calls == [] and world.commands == []
    # Within the plan it installs.
    world.catalog = {"type": "mcp", "server": {}}
    assert _client(ACME_ADMIN).put("/api/v1/mcp/gallery/weather", json=_body(size_class="medium")).status_code == 200
    assert world.commands[0].data.size_class == "medium"


def test_the_gallery_lists_the_seat_classes_the_plan_allows(world: _World) -> None:
    world.server = {**_server(), "size_classes": ["small", "medium"], "plan_max_size_class": "medium"}
    listed = _client(ACME_ADMIN).get("/api/v1/mcp/gallery").json()["servers"][0]
    assert (listed["size_classes"], listed["plan_max_size_class"]) == (["small", "medium"], "medium")
    assert listed["newest"]["size_class"] == "small"


def test_a_review_sets_the_trust_only_when_it_says_so_and_after_the_install(
        world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    """``trust_changes`` in the review sets whether the organization trusts the server to change its tools while
    it runs, through ``set_trust_changes`` (audited there), once the install is written; left out, nothing is set.
    A setting that changed has the platform write the server's tool-search entries again; one that did not, not."""
    changed = [True]
    monkeypatch.setattr(admin, "set_trust_changes", lambda tenant, server_id, trusted, actor: world.calls.append(
        f"trust:{tenant}:{server_id}:{trusted}:{actor}") or changed[0])

    assert _client(ACME_ADMIN).put("/api/v1/mcp/gallery/weather", json=_body()).status_code == 200
    assert not [c for c in world.calls if c.startswith("trust:")]

    world.calls.clear()
    assert _client(ACME_ADMIN).put("/api/v1/mcp/gallery/weather", json=_body(trust_changes=True)).status_code == 200
    assert world.calls == [f"audit:{admin.AUDIT_ADDED}", "command:InstallBundleData", "rules",
                           "trust:acme:weather:True:acme-admin", "command:AnnounceMcpToolsChangedData"]
    world.calls.clear()
    changed[0] = False
    assert _client(ACME_ADMIN).put("/api/v1/mcp/gallery/weather", json=_body(trust_changes=False)).status_code == 200
    assert world.calls[-1] == "trust:acme:weather:False:acme-admin"
    # A member who is not an admin sets nothing.
    world.calls.clear()
    assert _client(ACME_USER).put("/api/v1/mcp/gallery/weather", json=_body(trust_changes=True)).status_code == 403
    assert world.calls == []


def test_the_gallery_says_whether_an_install_is_trusted_and_what_its_running_server_changed(world: _World) -> None:
    world.server = _server(installed={"version": "w2", "instance": {}, "tools_off": [], "follow": "pin",
                                      "update": None, "trust_changes": True, "changes": {"new": ["get_radar"]}})
    [listed] = _client(ACME_ADMIN).get("/api/v1/mcp/gallery").json()["servers"]
    assert listed["installed"]["trust_changes"] is True and listed["installed"]["changes"] == {"new": ["get_radar"]}
