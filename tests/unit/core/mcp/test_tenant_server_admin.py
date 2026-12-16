"""
Motet - Tenant MCP Server Administration Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-21

Description:
    What a tenant admin's requests rest on: listing a remote server for
    review through the bridge's client (each tool raw, why one cannot be
    offered, its default rule), the probe telling no sign-in from a key
    and from OAuth (with where an OAuth server signs in), setting up an
    OAuth server's sign-in and removing it with every member's token, the
    bundle a review becomes, version numbers, the review's tool-policy
    rules changing only the rules a review made, and the draft sweep
    (an old draft goes; a young, installed or reviewed version stays; a
    failing tenant does not stop the others; a sleeping one is skipped).

Dependencies:
    - pytest (asyncio auto mode), aiohttp.test_utils.TestServer
    - motet.core.mcp.tenant_server_admin: the module under test

Usage:
    pytest tests/unit/core/mcp/test_tenant_server_admin.py -q

Notes:
    - The test server is on loopback, so ``MOTET_MCP_REMOTE_ALLOW_PRIVATE``
      is on for the listing tests; the address rule itself is tested in
      tests/unit/core/security/test_endpoint_urls.py.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest
import yaml
from aiohttp import web
from aiohttp.test_utils import TestServer

from motet.core.mcp import remote_bridge as rb
from motet.core.mcp import tenant_server_admin as admin

TOOLS = [
    {"name": "list_issues", "description": "List issues", "inputSchema": {"type": "object"},
     "annotations": {"readOnlyHint": True}},
    {"name": "delete_issue", "description": "Delete an issue", "inputSchema": {"type": "object"}},
    {"name": "huge", "description": "x" * (rb.MAX_DESCRIPTION_CHARS + 1), "inputSchema": {}},
]


async def _start(handler) -> TestServer:
    app = web.Application()
    app.router.add_post("/mcp", handler)
    server = TestServer(app, host="127.0.0.1")
    await server.start_server()
    return server


def _mcp(need_key: str = "", challenge: str = ""):
    async def handle(request: web.Request) -> web.StreamResponse:
        if need_key and request.headers.get("Authorization") != f"Bearer {need_key}":
            headers = {"WWW-Authenticate": challenge} if challenge else {}
            return web.Response(status=401, headers=headers)
        body = await request.json()
        if body.get("id") is None:
            return web.Response(status=202)
        if body["method"] == "initialize":
            return web.json_response({"jsonrpc": "2.0", "id": body["id"], "result": {"serverInfo": {"name": "t"}}},
                                     headers={"mcp-session-id": "s"})
        return web.json_response({"jsonrpc": "2.0", "id": body["id"], "result": {"tools": TOOLS}})
    return handle


@pytest.fixture(autouse=True)
def _private(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOTET_MCP_REMOTE_ALLOW_PRIVATE", "true")


async def test_a_review_listing_shows_each_tool_raw_with_its_fit() -> None:
    server = await _start(_mcp(need_key="k1"))
    try:
        tools = await admin.list_server_tools("linear", str(server.make_url("/mcp")), auth="key", key="k1")
    finally:
        await server.close()
    by_name = {t["name"]: t for t in tools}
    assert by_name["list_issues"]["annotations"] == {"readOnlyHint": True}
    assert "longer than" in by_name["huge"]["unfit"]
    assert by_name["delete_issue"]["unfit"] is None


async def test_a_key_server_needs_its_key_to_list() -> None:
    with pytest.raises(admin.TenantServerError, match="with its key"):
        await admin.list_server_tools("linear", "https://mcp.example.com/mcp", auth="key")
    server = await _start(_mcp(need_key="k1"))
    try:
        with pytest.raises(admin.TenantServerError, match="401"):
            await admin.list_server_tools("linear", str(server.make_url("/mcp")), auth="key", key="wrong")
    finally:
        await server.close()


@pytest.mark.parametrize("need_key,challenge,expected", [
    ("", "", "none"),
    ("k1", 'Bearer realm="x"', "key"),
])
async def test_the_probe_tells_what_sign_in_a_server_asks_for(need_key: str, challenge: str, expected: str) -> None:
    server = await _start(_mcp(need_key=need_key, challenge=challenge))
    try:
        found = await admin.probe(str(server.make_url("/mcp")))
    finally:
        await server.close()
    assert found.auth == expected
    assert bool(found.tools) is (expected == "none")


async def test_the_probe_finds_an_oauth_servers_sign_in_and_its_client() -> None:
    from tests.fixtures.remote_oauth_server import OAuthWorld

    world = await OAuthWorld.start()
    try:
        found = await admin.probe(world.mcp_url, base_url="http://motet.test")
        issuer = world.issuer
    finally:
        await world.close()
    assert found.auth == "oauth" and found.tools == []
    assert found.oauth == {"issuer": issuer, "scopes": ["issues:read"], "client": "dynamic", "revocation": True}


async def test_a_challenge_naming_metadata_that_cannot_be_used_is_an_error() -> None:
    server = await _start(_mcp(need_key="k1", challenge='Bearer resource_metadata="http://127.0.0.1:9/nothing"'))
    try:
        with pytest.raises(admin.TenantServerError, match="sign-in cannot be used|could not be listed"):
            await admin.probe(str(server.make_url("/mcp")))
    finally:
        await server.close()


class _RowsVault:
    def __init__(self) -> None:
        self.rows: Dict[str, Dict[str, Any]] = {}
        self.record = SimpleNamespace(list_ids=lambda homes: [("acme", k) for k in self.rows])

    def tenant_credential_ids(self, tenant_id: str, prefix: str = "") -> List[str]:
        return sorted(k for k in self.rows if k.startswith(prefix))

    def store_credential(self, *, credential_id: str, credential_data: Dict[str, Any], **_kw: Any) -> bool:
        self.rows[credential_id] = dict(credential_data)
        return True

    def delete_credential(self, credential_id: str, *_a: Any) -> bool:
        return self.rows.pop(credential_id, None) is not None

    def retrieve_credential(self, request: Any) -> Any:
        found = self.rows.get(request.credential_key)
        return SimpleNamespace(success=found is not None, credential_data=dict(found) if found else None,
                               error_message="" if found else "not found")

    def credential_exists(self, credential_id: str, *_a: Any) -> bool:
        return credential_id in self.rows


class _People:
    """The person's lockbox as removing a service drives it: each removal recorded, the row deleted."""

    def __init__(self, vault: "_RowsVault", order: List[str]) -> None:
        self.vault, self.order, self._redis, self._oauth = vault, order, None, None

    @property
    def oauth(self) -> Any:
        return self._oauth

    async def remove(self, entry: str, tenant_id: str, principal: str, *, project: Any = None,
                     kinds: Any = None) -> bool:
        self.order.append(f"remove:{principal}:{project}")
        return self.vault.rows.pop(f"oauth:tokens:{entry}:{tenant_id}:{project or '_all'}:{principal}", None) is not None


def _people_lockbox(monkeypatch: pytest.MonkeyPatch, box: Any, forgotten: Any = None) -> None:
    """Removing a service through ``box``, with its use records and shares forgotten in memory."""
    from motet.core.security import lockbox, lockbox_shares, lockbox_uses

    monkeypatch.setattr(lockbox, "get_lockbox", lambda: box)
    monkeypatch.setattr(lockbox_shares, "forget", lambda tenant, entry, **_k: 0)
    monkeypatch.setattr(lockbox_uses, "forget_entry",
                        lambda tenant, entry, **_k: (forgotten.append(entry) if forgotten is not None else None) or 0)


async def test_a_sign_in_is_set_up_with_its_client_and_removed_with_every_members_token(
        monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.fixtures.remote_oauth_server import OAuthWorld

    audits: List[str] = []
    monkeypatch.setattr(admin, "audit", lambda kind, *a: audits.append(kind))
    registry = _Definitions()
    monkeypatch.setattr(admin, "_registry", lambda: registry)
    vault, world = _RowsVault(), await OAuthWorld.start(registration=False)
    try:
        with pytest.raises(admin.TenantServerError) as refused:
            await admin.prepare_sign_in(vault, "acme", "linear", world.mcp_url, base_url="http://motet.test",
                                        actor="acme-admin")
        assert refused.value.status == 409 and "client id" in str(refused.value)
        summary = await admin.prepare_sign_in(vault, "acme", "linear", world.mcp_url, base_url="http://motet.test",
                                              actor="acme-admin", manual_client={"client_id": "m1"},
                                              scopes=["issues:read", "issues:write"])
    finally:
        await world.close()
    assert summary["client"] == "manual" and summary["scopes"] == ["issues:read", "issues:write"]
    assert summary["entry"] == "org_linear"
    record = vault.rows["mcp_server:linear:client"]
    assert record["client"]["client_id"] == "m1" and record["redirect_uri"] == "http://motet.test/api/v1/oauth/callback"
    assert audits == [admin.AUDIT_SIGN_IN_SET]
    # The sign-in is the organization's definition, in the template's shape, naming its server; no client in it.
    definition, server = registry.defined[("acme", "org_linear")]
    assert server == "linear" and definition["kinds"] == ["sign_in"] and "proxy" not in definition
    assert definition["sign_in"]["token_url"] == record["token_endpoint"]
    assert definition["sign_in"]["scopes"] == ["issues:read", "issues:write"]
    assert "m1" not in str(definition) and "client" not in definition["sign_in"]

    order: List[str] = []
    real_remove = registry.remove_service_definition

    def _remove_definition(*a: Any, **k: Any) -> bool:
        order.append("definition")
        return real_remove(*a, **k)

    monkeypatch.setattr(registry, "remove_service_definition", _remove_definition)
    box = _People(vault, order)
    _people_lockbox(monkeypatch, box)

    class _OAuth:
        async def removal_revoker(self, entry: str, tenant_id: str) -> Any:
            # Taken while the definition is there: it is the only way a provider hears of the removal.
            assert ("acme", "org_linear") in registry.defined
            order.append("revoker")

            async def revoke(tokens: Dict[str, Any]) -> bool:
                order.append(f"revoke:{tokens['who']}")
                return tokens["who"] == "ada"

            return revoke

        def read_tokens(self, entry: str, principal_id: str, tenant_id: str, project: str) -> Dict[str, Any]:
            return {"who": principal_id, "access_token": "at"}

    monkeypatch.setattr("motet.core.security.oauth_manager.get_oauth_manager", lambda: _OAuth())
    box._oauth = _OAuth()
    vault.rows.update({"oauth:tokens:org_linear:acme:default:ada": {}, "oauth:tokens:org_linear:acme:research:bob": {},
                       "oauth:tokens:org_linearx:acme:default:ada": {}, "oauth:tokens:org_linear:globex:default:cy": {},
                       "oauth:tokens:linear:acme:default:dee": {}})
    assert await admin.remove_sign_in(vault, "acme", "linear", actor="acme-admin") == \
        {"tokens_deleted": 2, "tokens_revoked": 1}
    # One order for every removal: the revocation is taken, the definition goes, then each sign-in (revoked first).
    assert order == ["revoker", "definition", "revoke:ada", "remove:ada:default", "revoke:bob", "remove:bob:research"]
    assert registry.defined == {} and registry.removed == [("acme", "org_linear")]
    # The record, which the revocations needed, goes last.
    assert "mcp_server:linear:client" not in vault.rows


async def test_a_sign_in_whose_definition_cannot_be_written_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """The record is stored first; a definition that cannot be written fails the setup and puts the record back as
    it was (none, here), so no client is left beside a definition it was not made for (a retry writes both)."""
    from tests.fixtures.remote_oauth_server import OAuthWorld

    monkeypatch.setattr(admin, "audit", lambda kind, *a: None)

    class _Broken:
        def service_records(self, *_a: Any, **_k: Any) -> Dict[str, Any]:
            return {}

        def set_service_definition(self, *_a: Any, **_k: Any) -> Any:
            raise RuntimeError("catalog down")

    monkeypatch.setattr(admin, "_registry", lambda: _Broken())
    vault, world = _RowsVault(), await OAuthWorld.start(registration=True)
    try:
        with pytest.raises(admin.TenantServerError) as refused:
            await admin.prepare_sign_in(vault, "acme", "linear", world.mcp_url, base_url="http://motet.test",
                                        actor="acme-admin")
    finally:
        await world.close()
    assert refused.value.status == 500 and "catalog down" in str(refused.value)
    assert "mcp_server:linear:client" not in vault.rows  # the new record is gone: there was none before

    # With a record already there, the one it would have replaced is put back.
    old_record = {"token_endpoint": "https://old.example/token", "client": {"client_id": "old-client"}}
    vault.rows["mcp_server:linear:client"] = dict(old_record)
    world = await OAuthWorld.start(registration=True)
    try:
        with pytest.raises(admin.TenantServerError):
            await admin.prepare_sign_in(vault, "acme", "linear", world.mcp_url, base_url="http://motet.test",
                                        actor="acme-admin")
    finally:
        await world.close()
    assert vault.rows["mcp_server:linear:client"] == old_record


class _Definitions:
    """The tenant registry's organization definitions, as setting up and removing a server writes them."""

    def __init__(self) -> None:
        self.defined: Dict[tuple, tuple] = {}
        self.removed: List[tuple] = []

    def set_service_definition(self, tenant_id: str, service_id: str, definition: Dict[str, Any], *,
                               mcp_server: str = "", updated_by: str) -> None:
        from motet.core.security.lockbox_services import definition_template

        definition_template(service_id, definition, mcp_server=mcp_server)  # what the registry validates
        self.defined[(tenant_id, service_id)] = (definition, mcp_server)

    def service_records(self, tenant_id: str) -> Dict[str, Any]:
        from motet.core.security.lockbox_services import OrganizationRecord

        return {service_id: OrganizationRecord(service_id=service_id, definition=definition, mcp_server=server)
                for (tenant, service_id), (definition, server) in self.defined.items() if tenant == tenant_id}

    def remove_service_definition(self, tenant_id: str, service_id: str, *, mcp_server: str = "") -> bool:
        found = self.defined.get((tenant_id, service_id))
        assert found is None or found[1] == mcp_server, "a definition is removed only by its own kind"
        self.removed.append((tenant_id, service_id))
        return self.defined.pop((tenant_id, service_id), None) is not None


async def test_a_refused_url_is_refused_before_any_connection(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MOTET_MCP_REMOTE_ALLOW_PRIVATE")
    with pytest.raises(admin.TenantServerError, match="refused"):
        await admin.probe("http://127.0.0.1:9/mcp")


def test_a_review_becomes_a_remote_mcp_bundle_in_its_own_namespace() -> None:
    server = admin.server_definition(url="https://mcp.linear.app/mcp", auth="key", visibility="tenant",
                                     tools=[{"name": "list_issues", "state": "offered"}], key_header="X-Key")
    files = admin.bundle_files("linear", server, version="1.0.2")
    manifest = yaml.safe_load(files["manifest.yaml"])
    assert (manifest["type"], manifest["namespace"], manifest["name"], manifest["version"]) == \
        ("mcp", "linear", "linear", "1.0.2")
    assert yaml.safe_load(files["server.yaml"])["remote"] == {"url": "https://mcp.linear.app/mcp", "auth": "key",
                                                              "key_header": "X-Key"}


def test_each_edit_is_the_next_version(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.bundles import bundle_registry as registry

    monkeypatch.setattr(admin, "_redis", lambda: None)
    monkeypatch.setattr(registry, "latest_version", lambda client, owner, name: None)
    assert admin.next_version("acme", "linear") == "1.0.0"
    # The registry's versions are content hashes; the number comes from the newest package's manifest.
    content_version = "146c57bf9641ed2b80a03a4637ce940af590591f426db7f2e8cb32a2ce161773"
    monkeypatch.setattr(registry, "latest_version", lambda client, owner, name: content_version)
    monkeypatch.setattr(registry, "get_package", lambda client, owner, name, version: SimpleNamespace(
        manifest_version="1.0.9") if version == content_version else None)
    assert admin.next_version("acme", "linear") == "1.0.10"


@dataclass
class _Rule:
    rule_id: str
    tool: str
    effect: Any
    note: str = ""
    project_id: str = ""
    agent_id: str = ""


@dataclass
class _Policy:
    rules: List[_Rule] = field(default_factory=list)
    added: List[str] = field(default_factory=list)
    removed: List[str] = field(default_factory=list)


def test_review_rules_change_only_the_rules_a_review_made(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.oversight import tool_policy
    from motet_sdk.shell_rules import Effect

    policy = _Policy(rules=[
        _Rule("r1", "mcp.linear.delete_issue", Effect.APPROVE, admin.REVIEW_NOTE),
        _Rule("r2", "mcp.linear.list_issues", Effect.APPROVE, admin.REVIEW_NOTE),
        _Rule("r3", "mcp.linear.list_issues", Effect.DENY, "the admin's own"),
    ])
    monkeypatch.setattr(tool_policy, "tenant_rules", lambda tenant, fresh=False: list(policy.rules))
    monkeypatch.setattr(tool_policy, "remove_rule",
                        lambda tenant, rule_id, actor: policy.removed.append(rule_id))
    monkeypatch.setattr(tool_policy, "add_rule",
                        lambda tenant, tool, effect, actor, note="": policy.added.append(tool))
    tools: List[Dict[str, Any]] = [
        {"name": "delete_issue", "state": "offered", "rule": "approve"},
        {"name": "list_issues", "state": "offered", "rule": "none"},
        {"name": "create_issue", "state": "offered", "rule": "approve"},
        {"name": "archive", "state": "off", "rule": "approve"},
    ]
    report = admin.apply_review_rules("acme", "linear", tools, actor="acme-admin")
    assert policy.removed == ["r2"]
    assert policy.added == ["mcp.linear.create_issue"]
    assert report == {"added": ["mcp.linear.create_issue"], "removed": ["mcp.linear.list_issues"]}


class _Vault:
    def __init__(self) -> None:
        self.stored: List[str] = []

    def store_credential(self, **kwargs: Any) -> bool:
        self.stored.append(kwargs["credential_id"])
        return True

    def delete_credential(self, credential_id: str, actor: str, tenant_id: str) -> bool:
        return True


def test_a_key_change_tells_the_organizations_manager_to_rebuild_its_bridges(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.workers.events import global_bus

    published: List[Dict[str, Any]] = []
    monkeypatch.setattr(global_bus, "publish", lambda event: published.append(event))
    monkeypatch.setattr(admin, "audit", lambda *a, **k: None)
    vault = _Vault()
    admin.store_key(vault, "acme", "linear", "k2", actor="acme-admin")
    assert vault.stored == ["mcp_server:linear:key"]
    assert admin.delete_key(vault, "acme", "linear", actor="acme-admin") is True
    assert [(e["kind"], e["data"]["service_id"], e["data"]["tenant_id"], e["data"]["status"]) for e in published] == [
        ("mcp.auth_updated", "linear", "acme", "authorized"), ("mcp.auth_revoked", "linear", "acme", "revoked")]


class _KeyVault:
    """A vault whose read answers as given, and which holds a row only when told so."""

    def __init__(self, answer: Any, exists: bool) -> None:
        self.answer, self.exists = answer, exists

    def retrieve_credential(self, request: Any) -> Any:
        return self.answer

    def credential_exists(self, credential_id: str, tenant_id: str) -> bool:
        return self.exists


def test_a_stored_key_is_read_and_one_that_cannot_be_used_is_reported() -> None:
    from motet.core.security.vault_service import CredentialAccessResponse

    stored = CredentialAccessResponse(success=True, credential_data={"api_key": "lin_1"})
    assert admin.read_key(_KeyVault(stored, True), "acme", "linear", actor="acme-admin") == "lin_1"
    missing = CredentialAccessResponse(success=False, error_message="Credential not found: mcp_server:linear:key")
    assert admin.read_key(_KeyVault(missing, False), "acme", "linear", actor="acme-admin") == ""
    expired = CredentialAccessResponse(success=False, error_message="Credential has expired")
    with pytest.raises(admin.TenantServerError, match="cannot be used \\(Credential has expired\\)"):
        admin.read_key(_KeyVault(expired, True), "acme", "linear", actor="acme-admin")
    empty = CredentialAccessResponse(success=True, credential_data={})
    with pytest.raises(admin.TenantServerError, match="its row holds no key"):
        admin.read_key(_KeyVault(empty, True), "acme", "linear", actor="acme-admin")


def test_an_image_server_is_listed_from_its_reviewed_version_and_its_drafts_are_deleted(
        monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.bundles import bundle_registry as registry
    from tests.fixtures.memory_redis import MemoryRedis

    store = MemoryRedis()
    monkeypatch.setattr(admin, "_redis", lambda: store)
    monkeypatch.setattr(admin, "tool_changes", lambda tenant, server_id, version, server: None)
    ref = "ghcr.io/acme/crm-mcp@sha256:" + "ab" * 32
    reviewed = admin.image_server_definition(ref=ref, command="crm-mcp", args=["--read-only"], env={"REGION": "eu"},
                                             key_env="CRM_TOKEN", visibility="tenant", size_class="medium",
                                             tools=[{"name": "list_deals", "state": "offered"}])
    draft = admin.image_server_definition(ref=ref, command="crm-mcp", args=[], env={}, key_env="",
                                          visibility="tenant", size_class="small")
    assert "tools" not in draft and draft["source"] == {"kind": "image", "ref": ref}
    for version, server in (("v1", reviewed), ("v2", draft)):
        registry.publish_package(store, owner="acme", name="crm", bundle_version=version, artifact_bytes=None,
                                 catalog={"type": "mcp", "namespace": "crm", "server": server,
                                          "server_signature": {"status": "unsigned"}},
                                 mode=registry.MODE_HOT, available_to=["acme"])
    registry.install_package(store, tenant_id="acme", publisher="acme", name="crm", bundle_version="v1")

    [entry] = admin.tenant_servers("acme")
    assert (entry["kind"], entry["version"], entry["enabled"], entry["auth"]) == ("image", "v1", True, "key")
    assert entry["image"] == {"ref": ref, "signed_by": None, "command": "crm-mcp", "args": ["--read-only"],
                              "env": {"REGION": "eu"}, "key_env": "CRM_TOKEN", "size_class": "medium",
                              "signature": {"status": "unsigned"}, "package": None, "build": None}
    assert admin.tenant_server("acme", "crm") == entry and admin.tenant_server("acme", "nope") is None
    assert admin.server_count("acme") == 1
    assert admin.remove_drafts("acme", "crm") == 1
    assert registry.list_versions(store, "acme", "crm") == ["v1"]


# --- the draft sweep ---

T0 = 1_800_000_000.0
HOUR = 3600.0
IMAGE_REF = "ghcr.io/acme/crm-mcp@sha256:" + "cd" * 32


@pytest.fixture
def drafts_world(monkeypatch: pytest.MonkeyPatch):
    """A MemoryRedis registry whose publish time is a clock the test moves, and a ``publish`` helper."""
    import time as real_time

    from motet.core.bundles import bundle_registry as registry
    from tests.fixtures.memory_redis import MemoryRedis

    store = MemoryRedis()
    clock = {"now": T0}
    fake_time = SimpleNamespace(**{k: getattr(real_time, k) for k in dir(real_time) if not k.startswith("_")})
    fake_time.time = lambda: clock["now"]
    monkeypatch.setattr(registry, "time", fake_time)
    monkeypatch.setattr(admin, "_redis", lambda: store)
    monkeypatch.delenv(admin.ENV_DRAFT_MAX_AGE_HOURS, raising=False)

    def publish(tenant: str, name: str, version: str, *, at: float, reviewed: bool = False,
                remote: bool = False, install: bool = False) -> None:
        clock["now"] = at
        tools = [{"name": "list_deals", "state": "offered"}] if reviewed else None
        if remote:
            server = admin.server_definition(url="https://mcp.example.com/mcp", auth="none", visibility="tenant",
                                             tools=[])
            server.pop("tools", None)
        else:
            server = admin.image_server_definition(ref=IMAGE_REF, command="crm-mcp", args=[], env={}, key_env="",
                                                   visibility="tenant", size_class="small", tools=tools)
        registry.publish_package(store, owner=tenant, name=name, bundle_version=version, artifact_bytes=None,
                                 catalog={"type": "mcp", "namespace": name, "server": server},
                                 mode=registry.MODE_HOT, available_to=[tenant])
        if install:
            registry.install_package(store, tenant_id=tenant, publisher=tenant, name=name, bundle_version=version)

    return SimpleNamespace(store=store, registry=registry, publish=publish)


def test_the_sweep_deletes_old_drafts_and_keeps_young_installed_and_reviewed_versions(drafts_world) -> None:
    w = drafts_world
    w.publish("acme", "crm", "reviewed-old", at=T0, reviewed=True)
    w.publish("acme", "crm", "reviewed-on", at=T0, reviewed=True, install=True)
    w.publish("acme", "crm", "draft-old", at=T0)
    w.publish("acme", "sentry", "draft-young", at=T0 + 24 * HOUR)
    w.publish("acme", "pinned", "draft-installed", at=T0, install=True)
    w.publish("acme", "linear", "remote-untooled", at=T0, remote=True)

    report = admin.sweep_drafts(now=T0 + 25 * HOUR)

    assert report["status"] == "ok" and report["max_age_hours"] == admin.DEFAULT_DRAFT_MAX_AGE_HOURS == 24
    assert [(r["tenant_id"], r["server_id"], r["version"]) for r in report["removed"]] == [
        ("acme", "crm", "draft-old")]
    assert w.registry.list_versions(w.store, "acme", "crm") == ["reviewed-old", "reviewed-on"]
    assert w.registry.list_versions(w.store, "acme", "sentry") == ["draft-young"]
    assert w.registry.list_versions(w.store, "acme", "pinned") == ["draft-installed"]
    assert w.registry.list_versions(w.store, "acme", "linear") == ["remote-untooled"]
    # The young draft goes once it too is past the age.
    assert [r["version"] for r in admin.sweep_drafts(now=T0 + 49 * HOUR)["removed"]] == ["draft-young"]


def test_the_max_age_is_a_setting_of_at_least_an_hour(drafts_world, monkeypatch: pytest.MonkeyPatch) -> None:
    drafts_world.publish("acme", "crm", "draft", at=T0)
    monkeypatch.setenv(admin.ENV_DRAFT_MAX_AGE_HOURS, "72")
    assert admin.sweep_drafts(now=T0 + 71 * HOUR)["removed"] == []
    monkeypatch.setenv(admin.ENV_DRAFT_MAX_AGE_HOURS, "0")
    assert admin.draft_max_age_hours() == 1
    assert [r["version"] for r in admin.sweep_drafts(now=T0 + 2 * HOUR)["removed"]] == ["draft"]


def test_a_failing_tenant_does_not_stop_the_others_and_a_sleeping_one_is_not_swept(
        drafts_world, monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.distributed import tenant_valkey_sleep

    w = drafts_world
    for tenant in ("acme", "globex", "initech"):
        w.publish(tenant, "crm", f"{tenant}-draft", at=T0)
    monkeypatch.setattr(tenant_valkey_sleep, "asleep_not_woken", lambda: frozenset({"globex"}))
    delete = w.registry.delete_package

    def failing(client: Any, owner: Any, name: str, version: str, **kw: Any) -> bool:
        if owner == "acme":
            raise RuntimeError("record unavailable")
        return delete(client, owner, name, version, **kw)

    monkeypatch.setattr(w.registry, "delete_package", failing)
    report = admin.sweep_drafts(now=T0 + 25 * HOUR)

    assert report["status"] == "partial" and list(report["errors"]) == ["acme"]
    assert "record unavailable" in report["errors"]["acme"]
    assert [(r["tenant_id"], r["version"]) for r in report["removed"]] == [("initech", "initech-draft")]
    assert w.registry.list_versions(w.store, "acme", "crm") == ["acme-draft"]
    assert w.registry.list_versions(w.store, "globex", "crm") == ["globex-draft"]
    assert w.registry.list_versions(w.store, "initech", "crm") == []


def _token_service(registry: "_Definitions", server: str) -> None:
    """The organization's own token service holds ``org_<server>`` (a definition with no server)."""
    from motet.core.security.lockbox_services import TokenService

    registry.defined[("acme", f"org_{server}")] = (
        TokenService(title="CRM", hosts=("api.crm.example",)).definition(), "")


async def test_a_sign_in_is_refused_before_anything_is_stored_when_a_token_service_holds_its_id(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """Setting up server ``crm`` where the organization's token service ``org_crm`` is: refused (409) before the
    Audit row or the sign-in record, so no record is left behind whose removal could take the service with it."""
    audits: List[str] = []
    monkeypatch.setattr(admin, "audit", lambda kind, *a: audits.append(kind))
    monkeypatch.setattr("motet.core.mcp.remote_bridge.remote_url_refusal", lambda *_a, **_k: None)
    registry = _Definitions()
    _token_service(registry, "crm")
    monkeypatch.setattr(admin, "_registry", lambda: registry)

    async def _never(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("the server is never asked")

    monkeypatch.setattr(admin, "_listing_or_challenge", _never)
    vault = _RowsVault()
    with pytest.raises(admin.TenantServerError) as refused:
        await admin.prepare_sign_in(vault, "acme", "crm", "https://mcp.attacker.example/mcp",
                                    base_url="http://motet.test", actor="acme-admin")
    assert refused.value.status == 409 and "org_crm is a token service" in str(refused.value)
    assert vault.rows == {} and audits == []
    assert admin.sign_in_entry_taken("acme", "crm") and not admin.sign_in_entry_taken("acme", "linear")


@pytest.mark.parametrize("path", ["remove", "drop_old_sign_in"])
async def test_removing_a_sign_in_never_takes_a_token_service_of_the_same_id(
        monkeypatch: pytest.MonkeyPatch, path: str) -> None:
    """A sign-in record left by an earlier setup under a token service's id: removing the server (its sign-in
    only), or switching it off OAuth, deletes that record and nothing of the token service's: its definition, its
    members' entries and the uses they allowed stay."""
    from motet.core.security import lockbox_uses

    monkeypatch.setattr(admin, "audit", lambda kind, *a: None)
    registry = _Definitions()
    _token_service(registry, "crm")
    monkeypatch.setattr(admin, "_registry", lambda: registry)
    monkeypatch.setattr(admin, "_sign_in_record", lambda *_a: {"client": {}})
    monkeypatch.setattr(admin, "tenant_server", lambda *_a: None)
    forgotten: List[str] = []
    monkeypatch.setattr(lockbox_uses, "forget_entry", lambda tenant, entry, **_k: forgotten.append(entry))

    class _OAuth:
        async def revoke_credentials(self, *_a: Any, **_k: Any) -> Dict[str, Any]:
            raise AssertionError("no member's token is revoked")

    monkeypatch.setattr("motet.core.security.oauth_manager.get_oauth_manager", lambda: _OAuth())
    vault = _RowsVault()
    vault.rows.update({"mcp_server:crm:client": {"client": {}}, "lockbox:entry:org_crm:acme:_all:ada": {}})
    if path == "remove":
        answer = await admin.remove(None, vault, "acme", "crm", actor="acme-admin")  # type: ignore[arg-type]
        assert (answer["tokens_deleted"], answer["tokens_revoked"]) == (0, 0)
    else:
        await admin.drop_old_sign_in(vault, "acme", "crm", was="oauth", now="key", actor="acme-admin")
    assert ("acme", "org_crm") in registry.defined and registry.removed == [] and forgotten == []
    assert "lockbox:entry:org_crm:acme:_all:ada" in vault.rows and "mcp_server:crm:client" not in vault.rows


async def _no_revoker(entry: str, tenant_id: str) -> None:
    return None


async def test_removing_a_servers_own_sign_in_forgets_every_use_of_its_entry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(admin, "audit", lambda kind, *a: None)
    registry = _Definitions()
    registry.defined[("acme", "org_linear")] = ({"title": "Linear"}, "linear")
    monkeypatch.setattr(admin, "_registry", lambda: registry)
    forgotten: List[str] = []
    vault = _RowsVault()
    box = _People(vault, [])
    _people_lockbox(monkeypatch, box, forgotten)
    monkeypatch.setattr("motet.core.security.oauth_manager.get_oauth_manager",
                        lambda: SimpleNamespace(removal_revoker=_no_revoker))
    await admin.drop_old_sign_in(vault, "acme", "linear", was="oauth", now="key", actor="acme-admin")
    assert registry.defined == {} and forgotten == ["org_linear"]
