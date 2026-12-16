"""
Motet - Tenant MCP Servers API Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-20

Description:
    ``/api/v1/mcp/tenant-servers``: only a tenant admin of the
    organization may add, change or remove a server; a reserved or platform
    server id is refused; Turn on lists the server again and refuses when
    a reviewed tool changed shape, stores a new key only after that listing,
    writes its Audit row before it publishes, publishes the organization's
    own remote bundle for the organization and sets the review's rules;
    the organization's cap is enforced; removal uninstalls, deletes the
    versions and key and drops the review's rules; a Turn on that changes
    how the server signs in deletes the old way's key or sign-in after the
    publish. An OAuth server: its
    sign-in is set up with the request's public base URL, Turn on needs it
    and lists with the admin's own token, the version runs per user and
    names where it signs in, and removal deletes the sign-in and members'
    tokens (a sign-in set up for a server never turned on included). An
    image server's Review publishes a draft (no tools, its drafts deleted
    first) and shows what that draft's listing found; its Turn on stores
    its key, publishes its reviewed tools (listed by the publish, not
    here) and deletes its drafts. Who shares an instance and how long it
    lives are the organization's choice (shared by the organization and
    released when idle when it chooses none). An image server's seat class
    is held to the organization's plan: Review and Turn on refuse a class
    above its largest before anything runs, except the class the installed
    version already runs in, and the listing names the classes it may
    choose and the plan's largest. A review that says whether the
    organization trusts the server to change its tools sets it last.

Dependencies:
    - fastapi.testclient on a bare app with the MCP router
    - motet.interfaces.api.v1.mcp: the routes under test
    - motet.core.mcp.tenant_server_admin: stubbed where it reaches the registry, vault, policy and servers

Usage:
    pytest tests/unit/interfaces/api/test_remote_servers_api.py -q

Notes:
    - The deploy commands are not run: ``_invoke_async`` records the command
      and answers as a successful publish.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, List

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
SCHEMA = {"type": "object", "properties": {"title": {"type": "string"}}, "required": ["title"]}
LISTED = [{"name": "create_issue", "description": "Create", "inputSchema": SCHEMA, "unfit": None}]


class _World:
    def __init__(self) -> None:
        self.calls: List[str] = []
        self.servers: Dict[str, Dict[str, Any]] = {}
        self.commands: List[Any] = []
        self.listed = list(LISTED)
        self.sign_ins: Dict[str, Dict[str, Any]] = {}
        self.published: List[Dict[str, Any]] = []
        self.caps = PlanCaps()
        self.installed_size = ""


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    w = _World()

    async def list_tools(server_id, url, *, auth, key="", key_header=""):
        w.calls.append(f"list:{key}")
        return w.listed

    def store_key(vault, tenant, server_id, key, *, actor):
        w.calls.append(f"store_key:{key}")

    def audit(kind, tenant, server_id, actor, detail):
        w.calls.append(f"audit:{kind}")

    def bundle_files(server_id, server, *, version, description=""):
        w.published.append(server)
        return {"server.yaml": b"x"}

    async def admin_token(tenant, server_id, *, principal_id, project_id):
        return f"token-of-{principal_id}"

    async def remove_sign_in(vault, tenant, server_id, *, actor):
        w.calls.append("remove_sign_in")
        return {"tokens_deleted": 3, "tokens_revoked": 2}

    async def invoke(command):
        w.commands.append(command)
        w.calls.append(f"command:{type(command.data).__name__}")
        if type(command.data).__name__ == "DeployBundleUploadData":
            w.servers["linear"] = {"server_id": "linear", "version": "1.0.0", "url": "https://mcp.linear.app/mcp",
                                   "auth": "key", "key_header": "", "visibility": "tenant", "tools": [],
                                   "enabled": True}
        return {"status": "completed", "result": {"status": "success", "data": {"bundle_id": "linear",
                                                                               "bundle_version": "1.0.0"}}}

    monkeypatch.setattr(admin, "list_server_tools", list_tools)
    monkeypatch.setattr(admin, "store_key", store_key)
    monkeypatch.setattr(admin, "audit", audit)
    monkeypatch.setattr(admin, "bundle_files", bundle_files)
    monkeypatch.setattr(admin, "admin_token", admin_token)
    monkeypatch.setattr(admin, "remove_sign_in", remove_sign_in)
    monkeypatch.setattr(admin, "write_sign_in_definition",
                        lambda tenant, server_id, record, actor: w.calls.append(f"define:{server_id}"))
    sign_ins = SimpleNamespace(remote_sign_in_record=lambda server_id, tenant: w.sign_ins.get(server_id))
    monkeypatch.setattr("motet.core.security.oauth_manager.get_oauth_manager", lambda: sign_ins)
    monkeypatch.setattr("motet.core.mcp.mcp_bundle.bundle_zip_b64", lambda files: "")
    monkeypatch.setattr(admin, "read_key", lambda vault, tenant, server_id, actor: "stored-key")
    monkeypatch.setattr(admin, "key_stored", lambda vault, tenant, server_id: True)
    monkeypatch.setattr(admin, "connected_people", lambda vault, tenant, server_id: 3)
    monkeypatch.setattr(admin, "next_version", lambda tenant, server_id: "1.0.0")
    monkeypatch.setattr(admin, "tenant_servers", lambda tenant: list(w.servers.values()))
    monkeypatch.setattr(admin, "tenant_server", lambda tenant, server_id: w.servers.get(server_id))
    monkeypatch.setattr(admin, "server_count", lambda tenant: len(w.servers))
    monkeypatch.setattr(admin, "apply_review_rules",
                        lambda tenant, server_id, tools, actor: w.calls.append("rules") or {"added": [], "removed": []})
    monkeypatch.setattr(admin, "remove_review_rules", lambda tenant, server_id, actor: w.calls.append("drop_rules") or [])
    monkeypatch.setattr(admin, "delete_key", lambda vault, tenant, server_id, actor: w.calls.append("delete_key") or True)
    monkeypatch.setattr(admin, "remove_versions", lambda tenant, server_id: w.calls.append("remove_versions") or 0)
    monkeypatch.setattr(admin, "version_count", lambda tenant, server_id: 2)
    monkeypatch.setattr(admin, "clear_tool_changes", lambda tenant, server_id: w.calls.append("clear_changes"))
    monkeypatch.setattr(admin, "clear_tool_views", lambda tenant, server_id: w.calls.append("clear_views"))
    monkeypatch.setattr(deploy_api, "_invoke_async", invoke)
    monkeypatch.setattr("motet.core.bundles.mcp_installs.server_definitions", lambda: {"github": {}})
    monkeypatch.setattr("motet.interfaces.api.v1.vault.get_vault_service", lambda: object())
    # The organization's plan: the default caps unless a test lowers them; no image server installed yet.
    monkeypatch.setattr("motet.core.bundles.seat_settings.plan_caps", lambda tenant, domain=None: w.caps)
    monkeypatch.setattr("motet.core.bundles.seat_settings.installed_seat_size",
                        lambda redis_client, tenant, server_id, of_type="": w.installed_size)
    return w


def _client(principal: Principal) -> TestClient:
    app = FastAPI()
    app.include_router(mcp_api.router)
    app.dependency_overrides[get_authenticated_principal] = lambda: principal
    return TestClient(app)


def _body(**extra: Any) -> Dict[str, Any]:
    body: Dict[str, Any] = {"url": "https://mcp.linear.app/mcp", "auth": "key", "key": "new-key",
                            "visibility": "tenant",
                            "tools": [{"name": "create_issue", "description": "Create", "inputSchema": SCHEMA,
                                       "state": "offered", "rule": "approve"}]}
    body.update(extra)
    return body


def test_a_member_who_is_not_a_tenant_admin_is_refused(world: _World) -> None:
    assert _client(ACME_USER).put("/api/v1/mcp/tenant-servers/linear", json=_body()).status_code == 403
    assert _client(ACME_USER).get("/api/v1/mcp/tenant-servers").status_code == 403


@pytest.mark.parametrize("server_id,reason", [("github", "the platform publishes"), ("platform", "reserved"),
                                              ("Bad-Id", "server id")])
def test_a_reserved_or_platform_server_id_is_refused(world: _World, server_id: str, reason: str) -> None:
    got = _client(ACME_ADMIN).put(f"/api/v1/mcp/tenant-servers/{server_id}", json=_body())
    assert got.status_code == 422 and reason in got.json()["detail"], got.json()
    assert world.commands == []


def test_turn_on_lists_first_stores_the_key_audits_then_publishes_for_the_organization(world: _World) -> None:
    got = _client(ACME_ADMIN).put("/api/v1/mcp/tenant-servers/linear", json=_body())
    assert got.status_code == 200, got.json()
    assert world.calls == ["list:new-key", "store_key:new-key", f"audit:{admin.AUDIT_ADDED}",
                           "command:DeployBundleUploadData", "rules", "clear_changes"]
    data = world.commands[0].data
    assert data.publisher == "acme" and data.targeting.tenant_ids == ["acme"]
    assert got.json()["server_id"] == "linear" and got.json()["key_stored"] is True


def test_a_reviewed_tool_whose_parameters_changed_is_refused_before_anything_is_stored(world: _World) -> None:
    world.listed = [{**LISTED[0], "inputSchema": {"type": "object"}}]
    got = _client(ACME_ADMIN).put("/api/v1/mcp/tenant-servers/linear", json=_body())
    assert got.status_code == 422 and "review its tools again" in got.json()["detail"]
    assert world.calls == ["list:new-key"]


def test_an_edit_without_a_key_lists_with_the_stored_one(world: _World) -> None:
    world.servers["linear"] = {"server_id": "linear", "version": "1.0.0", "url": "https://mcp.linear.app/mcp",
                               "auth": "key", "key_header": "", "visibility": "tenant", "tools": [], "enabled": True}
    got = _client(ACME_ADMIN).put("/api/v1/mcp/tenant-servers/linear", json=_body(key=None))
    assert got.status_code == 200
    assert world.calls[:2] == ["list:stored-key", f"audit:{admin.AUDIT_REVIEWED}"]


def test_the_organizations_cap_is_enforced(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(admin, "max_servers", lambda: 1)
    world.servers["other"] = {"server_id": "other", "version": "1.0.0", "url": "https://x.example/mcp",
                              "auth": "none", "key_header": "", "visibility": "tenant", "tools": [], "enabled": True}
    got = _client(ACME_ADMIN).put("/api/v1/mcp/tenant-servers/linear", json=_body())
    assert got.status_code == 409


def test_removal_uninstalls_and_deletes_versions_key_and_review_rules(world: _World) -> None:
    world.servers["linear"] = {"server_id": "linear", "version": "1.0.0", "url": "https://mcp.linear.app/mcp",
                               "auth": "key", "key_header": "", "visibility": "tenant", "tools": [], "enabled": True}
    got = _client(ACME_ADMIN).delete("/api/v1/mcp/tenant-servers/linear")
    assert got.status_code == 200
    assert world.calls == [f"audit:{admin.AUDIT_REMOVED}", "command:UndeployBundleData", "clear_views",
                           "drop_rules", "delete_key", "remove_versions", "clear_changes"]
    assert world.commands[0].data.tenant_ids == ["acme"] and world.commands[0].data.publisher == "acme"
    assert got.json()["removed_versions"] == 2  # counted before the undeploy, which deletes them itself
    assert _client(ACME_ADMIN).delete("/api/v1/mcp/tenant-servers/nothing").status_code == 404


RECORD = {"issuer": "https://auth.linear.app", "scopes": ["read"], "client": {"method": "dynamic", "client_id": "d1"}}


def test_an_oauth_servers_sign_in_is_set_up_for_the_public_base_url(world: _World,
                                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    seen: Dict[str, Any] = {}

    async def prepare(vault, tenant, server_id, url, *, base_url, actor, manual_client=None, scopes=None):
        seen.update(tenant=tenant, base_url=base_url, manual=manual_client, scopes=scopes)
        return {"issuer": "https://auth.linear.app", "scopes": scopes or [], "client": "manual", "revocation": True,
                "entry": "org_linear"}

    monkeypatch.setattr(admin, "prepare_sign_in", prepare)
    got = _client(ACME_ADMIN).post("/api/v1/mcp/tenant-servers/linear/sign-in",
                                   json={"url": "https://mcp.linear.app/mcp", "client_id": "m1", "scopes": ["read"]},
                                   headers={"X-Forwarded-Proto": "https", "X-Forwarded-Host": "motet.example.com"})
    assert got.status_code == 200, got.json()
    assert got.json()["client"] == "manual" and got.json()["entry"] == "org_linear"
    assert seen == {"tenant": "acme", "base_url": "https://motet.example.com", "scopes": ["read"],
                    "manual": {"client_id": "m1", "client_secret": None, "token_endpoint_auth_method": None}}
    assert _client(ACME_USER).post("/api/v1/mcp/tenant-servers/linear/sign-in",
                                   json={"url": "https://mcp.linear.app/mcp"}).status_code == 403


def test_an_oauth_server_turns_on_per_user_with_the_admins_own_sign_in(world: _World) -> None:
    body = _body(auth="oauth", key=None, visibility="tenant")
    got = _client(ACME_ADMIN).put("/api/v1/mcp/tenant-servers/linear", json=body)
    assert got.status_code == 409 and "sign-in first" in got.json()["detail"]
    world.sign_ins["linear"] = RECORD
    got = _client(ACME_ADMIN).put("/api/v1/mcp/tenant-servers/linear", json=body)
    assert got.status_code == 200, got.json()
    # The sign-in's definition is written again (it is the record's) before the server is listed.
    assert world.calls[:2] == ["define:linear", "list:token-of-acme-admin"]
    assert not any(c.startswith("store_key") for c in world.calls)
    server = world.published[-1]
    assert server["visibility"] == "user"
    assert server["remote"] == {"url": "https://mcp.linear.app/mcp", "auth": "oauth",
                                "oauth": {"authorization_server": "https://auth.linear.app", "scopes": ["read"],
                                          "client": "dynamic"}}


def test_removing_an_oauth_server_deletes_its_sign_in_and_members_tokens(world: _World) -> None:
    world.servers["linear"] = {"server_id": "linear", "version": "1.0.0", "url": "https://mcp.linear.app/mcp",
                               "auth": "oauth", "key_header": "", "visibility": "user", "tools": [], "enabled": True}
    got = _client(ACME_ADMIN).delete("/api/v1/mcp/tenant-servers/linear")
    assert got.status_code == 200
    assert "remove_sign_in" in world.calls and got.json()["tokens_deleted"] == 3
    world.servers.clear()
    world.calls.clear()
    world.sign_ins["draft"] = RECORD
    got = _client(ACME_ADMIN).delete("/api/v1/mcp/tenant-servers/draft")
    assert got.status_code == 200 and world.calls == [f"audit:{admin.AUDIT_REMOVED}", "remove_sign_in"]


def test_a_review_of_a_server_already_on_marks_what_changed(world: _World) -> None:
    reviewed = [{"name": "create_issue", "description": "Create", "inputSchema": SCHEMA, "state": "offered"},
                {"name": "list_issues", "description": "List", "inputSchema": {"type": "object"}, "state": "offered"},
                {"name": "delete_issue", "description": "Delete", "state": "off"}]
    world.servers["linear"] = {"server_id": "linear", "version": "1.0.0", "url": "https://mcp.linear.app/mcp",
                               "auth": "key", "key_header": "", "visibility": "tenant", "tools": reviewed,
                               "enabled": True, "changes": {"new": ["archive_issue"]}}
    world.listed = [{**LISTED[0], "description": "Create, reworded"},
                    {**LISTED[0], "name": "archive_issue"},
                    {**LISTED[0], "name": "delete_issue"}]
    got = _client(ACME_ADMIN).post("/api/v1/mcp/tenant-servers/review-listing",
                                   json={"server_id": "linear", "url": "https://mcp.linear.app/mcp", "auth": "key"})
    assert got.status_code == 200, got.json()
    assert {t["name"]: t["change"] for t in got.json()["tools"]} == {
        "create_issue": "description_changed", "archive_issue": "new", "delete_issue": None}
    assert got.json()["removed"] == ["list_issues"]
    listed = _client(ACME_ADMIN).get("/api/v1/mcp/tenant-servers").json()["servers"]
    assert listed[0]["changes"] == {"new": ["archive_issue"]}


@pytest.mark.parametrize("was, now, dropped", [("key", "none", "delete_key"), ("oauth", "key", "remove_sign_in"),
                                               ("key", "key", None)])
def test_a_turn_on_that_signs_in_another_way_deletes_the_old_way_after_the_publish(
        world: _World, was: str, now: str, dropped: str) -> None:
    world.servers["linear"] = {"server_id": "linear", "version": "1.0.0", "url": "https://mcp.linear.app/mcp",
                               "auth": was, "key_header": "", "visibility": "tenant", "tools": [], "enabled": True}
    got = _client(ACME_ADMIN).put("/api/v1/mcp/tenant-servers/linear", json=_body(auth=now))
    assert got.status_code == 200, got.json()
    old_way = [c for c in world.calls if c in ("delete_key", "remove_sign_in")]
    assert old_way == ([dropped] if dropped else [])
    if dropped:
        assert world.calls.index(dropped) > world.calls.index("command:DeployBundleUploadData")


def test_a_failed_publish_keeps_the_old_way(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    async def refused(command):
        return {"status": "completed", "result": {"status": "error", "error": {"message": "no"}}}

    monkeypatch.setattr(deploy_api, "_invoke_async", refused)
    world.servers["linear"] = {"server_id": "linear", "version": "1.0.0", "url": "https://mcp.linear.app/mcp",
                               "auth": "key", "key_header": "", "visibility": "tenant", "tools": [], "enabled": True}
    got = _client(ACME_ADMIN).put("/api/v1/mcp/tenant-servers/linear", json=_body(auth="none", key=None))
    assert got.status_code >= 400
    assert "delete_key" not in world.calls


IMAGE = {"ref": "ghcr.io/acme/crm-mcp@sha256:" + "ab" * 32, "command": "crm-mcp", "args": ["--read-only"],
         "key_env": "CRM_TOKEN", "size_class": "small"}


def test_an_image_servers_review_publishes_a_draft_and_shows_what_it_listed(world: _World,
                                                                          monkeypatch: pytest.MonkeyPatch) -> None:
    async def invoke(command):
        world.commands.append(command)
        return {"status": "completed", "result": {"status": "success", "data": {
            "bundle_id": "crm", "deploy_status": "draft", "listed": world.listed}}}

    monkeypatch.setattr(deploy_api, "_invoke_async", invoke)
    monkeypatch.setattr(admin, "remove_drafts", lambda tenant, server_id: world.calls.append("remove_drafts") or 0)
    got = _client(ACME_ADMIN).post("/api/v1/mcp/tenant-servers/review-listing",
                                   json={"server_id": "crm", "kind": "image", "image": IMAGE})
    assert got.status_code == 200, got.json()
    assert [t["name"] for t in got.json()["tools"]] == ["create_issue"]
    draft = world.published[-1]
    assert "tools" not in draft and draft["source"]["ref"] == IMAGE["ref"] and draft["auth"]["env_var"] == "CRM_TOKEN"
    assert world.calls[0] == "remove_drafts"  # one draft per server at a time
    assert world.commands[0].data.publisher == "acme"
    missing = _client(ACME_ADMIN).post("/api/v1/mcp/tenant-servers/review-listing",
                                       json={"server_id": "crm", "kind": "image"})
    assert missing.status_code == 422 and "names an image" in missing.json()["detail"]
    package = {"registry": "npm", "name": "@acme/crm-mcp", "version": "1.2.0", "bin": "crm-mcp"}
    built = _client(ACME_ADMIN).post("/api/v1/mcp/tenant-servers/review-listing", json={
        "server_id": "crm", "kind": "image", "image": {"package": package, "args": ["--read-only"]}})
    assert built.status_code == 200, built.json()
    assert world.published[-1]["source"] == {"kind": "npm", "package": "@acme/crm-mcp", "version": "1.2.0",
                                             "bin": "crm-mcp"}
    assert "command" not in world.published[-1] and world.published[-1]["args"] == ["--read-only"]
    both = _client(ACME_ADMIN).post("/api/v1/mcp/tenant-servers/review-listing", json={
        "server_id": "crm", "kind": "image", "image": {**IMAGE, "package": package}})
    assert both.status_code == 422


def test_an_image_server_turns_on_with_its_reviewed_tools_and_key_and_drops_its_drafts(
        world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(admin, "remove_drafts", lambda tenant, server_id: world.calls.append("remove_drafts") or 1)
    crm = {"server_id": "crm", "version": "1.0.0", "kind": "image", "url": "", "auth": "key", "key_header": "",
           "visibility": "tenant", "tools": [], "enabled": True, "image": IMAGE}
    monkeypatch.setattr(admin, "tenant_server", lambda tenant, server_id: crm if world.published else None)
    body = {"kind": "image", "image": IMAGE, "key": "crm-key", "visibility": "tenant",
            "tools": [{"name": "create_issue", "description": "Create", "inputSchema": SCHEMA, "state": "offered",
                       "rule": "approve"}]}
    got = _client(ACME_ADMIN).put("/api/v1/mcp/tenant-servers/crm", json=body)
    assert got.status_code == 200, got.json()
    assert not any(c.startswith("list:") for c in world.calls)  # the publish lists it in the tenant's manager
    assert world.calls.index("store_key:crm-key") < world.calls.index("command:DeployBundleUploadData")
    assert world.calls[-1] == "remove_drafts"
    server = world.published[-1]
    assert server["source"]["ref"] == IMAGE["ref"] and [t["name"] for t in server["tools"]] == ["create_issue"]
    assert server["x-seat"] == {"size_class": "small"} and server["auth"] == {"type": "api_key", "env_var": "CRM_TOKEN"}
    assert (server["visibility"], server["lifecycle_duration"]) == ("tenant", "idle_timeout")


def test_who_shares_an_instance_and_how_long_it_lives_is_the_organizations_choice(world: _World) -> None:
    got = _client(ACME_ADMIN).put("/api/v1/mcp/tenant-servers/linear",
                                  json=_body(visibility="user", lifecycle_duration="conversation"))
    assert got.status_code == 200, got.json()
    assert (world.published[-1]["visibility"], world.published[-1]["lifecycle_duration"]) == ("user", "conversation")
    refused = _client(ACME_ADMIN).put("/api/v1/mcp/tenant-servers/linear", json=_body(lifecycle_duration="permanent"))
    assert refused.status_code == 422


def test_a_server_json_import_resolves_its_image_and_resolve_image_answers_one_ref(
        world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.mcp import image_registry

    async def resolve(ref, **_kw):
        if "missing" in ref:
            raise image_registry.ImageRegistryError("ghcr.io/acme/missing has no '1'")
        return {"ref": "ghcr.io/acme/crm-mcp@sha256:" + "cd" * 32, "digest": "sha256:" + "cd" * 32, "tag": "1.2.0",
                "entrypoint": ["crm-mcp"], "cmd": ["--stdio"]}

    monkeypatch.setattr(image_registry, "resolve_image", resolve)
    doc = {"name": "io.github.acme/crm-mcp", "description": "CRM", "version": "1.2.0",
           "remotes": [{"type": "streamable-http", "url": "https://mcp.acme.example/mcp"}],
           "packages": [{"registryType": "oci", "identifier": "ghcr.io/acme/crm-mcp:1.2.0",
                         "transport": {"type": "stdio"}},
                        {"registryType": "oci", "identifier": "ghcr.io/acme/missing:1", "transport": {"type": "stdio"},
                         "packageArguments": [{"type": "named", "name": "--read-only", "value": "true"}]}]}
    got = _client(ACME_ADMIN).post("/api/v1/mcp/tenant-servers/import", json={"server_json": doc})
    assert got.status_code == 200, got.json()
    remote, image, missing = got.json()["choices"]
    assert remote["kind"] == "remote" and remote["url"] == "https://mcp.acme.example/mcp"
    assert image["image"]["ref"].endswith("@sha256:" + "cd" * 32)
    assert (image["image"]["command"], image["image"]["args"]) == ("crm-mcp", ["--stdio"])  # the image's own program
    assert not missing["supported"] and "has no" in missing["why_not"]
    assert got.json()["suggested_id"] == "crm_mcp"
    bad = _client(ACME_ADMIN).post("/api/v1/mcp/tenant-servers/import", json={"server_json": {"name": "x"}})
    assert bad.status_code == 422
    one = _client(ACME_ADMIN).post("/api/v1/mcp/tenant-servers/resolve-image", json={"ref": "ghcr.io/acme/crm-mcp:1"})
    assert one.status_code == 200 and one.json()["command"] == "crm-mcp" and one.json()["args"] == ["--stdio"]
    assert _client(ACME_USER).post("/api/v1/mcp/tenant-servers/resolve-image",
                                   json={"ref": "x"}).status_code == 403


def test_an_image_servers_seat_class_is_held_to_the_organizations_plan(world: _World) -> None:
    world.caps = PlanCaps(max_size="medium")
    large = {**IMAGE, "size_class": "large"}
    review = _client(ACME_ADMIN).post("/api/v1/mcp/tenant-servers/review-listing",
                                      json={"server_id": "crm", "kind": "image", "image": large})
    assert review.status_code == 422
    assert review.json()["detail"] == ("crm cannot run in a large seat: 'large' is above 'medium', the largest your "
                                       "plan allows")
    body = {"kind": "image", "image": large, "visibility": "tenant",
            "tools": [{"name": "create_issue", "description": "Create", "inputSchema": SCHEMA, "state": "offered",
                       "rule": "none"}]}
    turned_on = _client(ACME_ADMIN).put("/api/v1/mcp/tenant-servers/crm", json=body)
    assert turned_on.status_code == 422 and "the largest your plan allows" in turned_on.json()["detail"]
    assert world.calls == [] and world.commands == []  # refused before the audit, the key and the publish
    # The class the installed version already runs in is kept when the plan is lowered later.
    world.installed_size = "large"
    world.servers["crm"] = {"server_id": "crm", "version": "1.0.0", "kind": "image", "url": "", "auth": "key",
                            "key_header": "", "visibility": "tenant", "tools": [], "enabled": True, "image": large}
    kept = _client(ACME_ADMIN).put("/api/v1/mcp/tenant-servers/crm", json=body)
    assert kept.status_code == 200, kept.json()
    assert world.published[-1]["x-seat"] == {"size_class": "large"}


def test_the_listing_names_the_seat_classes_the_plan_allows(world: _World) -> None:
    world.caps = PlanCaps(max_size="medium")
    world.servers["crm"] = {"server_id": "crm", "version": "1.0.0", "kind": "image", "url": "", "auth": "none",
                            "key_header": "", "visibility": "tenant", "tools": [], "enabled": True, "image": IMAGE,
                            **admin.size_choice("acme")}
    listed = _client(ACME_ADMIN).get("/api/v1/mcp/tenant-servers").json()
    assert (listed["size_classes"], listed["plan_max_size_class"]) == (["small", "medium"], "medium")
    assert listed["servers"][0]["size_classes"] == ["small", "medium"]
    one = _client(ACME_ADMIN).get("/api/v1/mcp/tenant-servers/crm").json()
    assert one["plan_max_size_class"] == "medium"


def test_turn_on_sets_the_trust_last_and_only_when_the_review_says_so(
        world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    """``trust_changes`` in a review sets whether the organization trusts its own server to change its tools while
    it runs, through ``set_trust_changes`` (audited there), once the version is published and installed."""
    monkeypatch.setattr(admin, "set_trust_changes", lambda tenant, server_id, trusted, actor: world.calls.append(
        f"trust:{server_id}:{trusted}:{actor}") or True)

    assert _client(ACME_ADMIN).put("/api/v1/mcp/tenant-servers/linear", json=_body()).status_code == 200
    assert not [c for c in world.calls if c.startswith("trust:")]

    world.calls.clear()
    got = _client(ACME_ADMIN).put("/api/v1/mcp/tenant-servers/linear", json=_body(trust_changes=True))
    assert got.status_code == 200, got.json()
    assert world.calls[-3:] == ["clear_changes", "trust:linear:True:acme-admin",
                                "command:AnnounceMcpToolsChangedData"]
    assert world.calls.index("command:DeployBundleUploadData") < world.calls.index("trust:linear:True:acme-admin")
    assert got.json()["trust_changes"] is False  # the listing's own answer: the stub's server carries none
