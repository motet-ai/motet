"""
Motet - Lockbox API Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-23

Description:
    The five routes of ``/api/v1/lockbox``: every one takes a signed-in
    person and answers 403 to a service account, an API key, a header
    identity, a service principal and the platform; the list names every
    service of the organization (its sign-in servers and the token
    templates) with the entry the request's project uses; saving a token
    checks it with its provider first, stores it for every project or the
    request's own, and refuses one the provider does not accept; showing
    one entry asks a sign-in's provider and marks a token it rejects;
    removing takes the entry the project uses or the one ``scope`` names;
    a use is set for the request's project only. No answer carries a value.
    The entry's shape is stated three times (the lockbox's
    ``EntryDescription`` and the two API models that answer it); a test
    holds both models to the dataclass's fields.

Dependencies:
    - fastapi.testclient on a bare app with the lockbox router
    - motet.core.security.lockbox.Lockbox over an in-memory vault, with
      httpx.MockTransport as the provider's check endpoint
    - tests.fixtures.memory_redis.MemoryRedis

Usage:
    pytest tests/unit/interfaces/api/test_lockbox_api.py -q

Notes:
    - The store itself is tested in tests/unit/core/security/test_lockbox.py.
    - No test reaches a provider: the check is answered in this process.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from motet.core.security import lockbox as lb
from motet.core.security import lockbox_templates as templates
from motet.core.security import lockbox_uses as uses
from motet.core.security.oauth_manager import OAuthManager
from motet.core.types import Principal
from motet.interfaces.api.shared.auth import get_current_principal
from motet.interfaces.api.v1 import lockbox as lockbox_api
from tests.fixtures.memory_redis import MemoryRedis
from tests.fixtures.org_services import define_remote_sign_in

pytestmark = pytest.mark.unit

TOKEN = "ghp_secretsecretsecret4f2a"
OTHER_TOKEN = "ghp_anothersecretvalue9c1d"
LATER = "2999-01-01T00:00:00"
ADA = Principal(id="ada", roles=["user"], tenant_id="acme", project_id="research")
# The organization's remote server that signs in: its sign-in is the organization's definition org_linear.
# Google Workspace's sign-in is its Lockbox template's.
LINEAR_RECORD = {"resource": "https://mcp.linear.app/mcp", "authorization_endpoint": "https://linear.app/oauth/authorize",
                 "token_endpoint": "https://api.linear.app/oauth/token", "scopes": ["read"]}


# What the organization installed: a server that asks for each person's token, two that each person signs in to
# (one of them its own remote server), one that signs in with the organization's key, and one with no sign-in.
INSTALLED: Dict[str, Dict[str, Any]] = {
    "github": {"config": {"auth": {"type": "api_key", "entry": "github", "from": "person", "display_name": "GitHub",
                                   "env_var": "GITHUB_PERSONAL_ACCESS_TOKEN"}}},
    "github_enterprise": {"config": {"presentation": {"display_name": "GitHub Enterprise"},
                                     "auth": {"type": "api_key", "entry": "github", "from": "person",
                                              "env_var": "GITHUB_PERSONAL_ACCESS_TOKEN"}}},
    "google_workspace": {"config": {"auth": {"type": "oauth2", "display_name": "Google Workspace"}}},
    "linear": {"config": {"transport": "remote", "remote": {"url": "https://mcp.linear.app/mcp", "auth": "oauth"}}},
    "weather": {"config": {"transport": "remote", "remote": {"url": "https://weather.example/mcp", "auth": "key"}}},
    "notes": {"config": {}},
}


class _Vault:
    def __init__(self) -> None:
        self.rows: Dict[str, Dict[str, Any]] = {}
        self.owners: Dict[str, str] = {}
        self.reads: List[str] = []

    def store_credential(self, *, credential_key: str, credential_data: Dict[str, Any], context: Any, **_kw: Any) -> bool:
        self.rows[credential_key] = dict(credential_data)
        self.owners[credential_key] = context.principal_id
        return True

    def get_credential(self, *, credential_key: str, context: Any, **_kw: Any) -> Optional[Dict[str, Any]]:
        self.reads.append(credential_key)
        if self.owners.get(credential_key) != context.principal_id:
            return None
        return dict(self.rows[credential_key])

    def delete_credential(self, *, credential_key: str, context: Any, **_kw: Any) -> bool:
        self.owners.pop(credential_key, None)
        return self.rows.pop(credential_key, None) is not None


class _World:
    def __init__(self, redis: MemoryRedis) -> None:
        self.vault = _Vault()
        self.status, self.login = 200, "ada-lovelace"
        self.installations: List[Dict[str, Any]] = []
        self.installations_status = 200
        self.requests: List[httpx.Request] = []
        self.oauth = OAuthManager.__new__(OAuthManager)
        self.oauth.vault_client = self.vault  # type: ignore[assignment]
        self.sign_in_status: Dict[str, Any] = {}
        self.revoked: List[Any] = []
        self.lockbox = lb.Lockbox(vault=self.vault, oauth=self.oauth, redis=redis,
                                  transport=httpx.MockTransport(self._github))

    def _github(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.path == "/user/installations":
            return httpx.Response(self.installations_status, json={"total_count": len(self.installations),
                                                                    "installations": self.installations})
        body = {"login": self.login} if self.status == 200 else {"message": "Bad credentials"}
        return httpx.Response(self.status, json=body)


@pytest.fixture
def redis(monkeypatch: pytest.MonkeyPatch) -> MemoryRedis:
    client = MemoryRedis()
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_portal_redis_client", lambda *_a, **_k: client)
    # acme's catalog is projected, as a provisioned tenant's is: its services are known (none narrowed).
    client.set("acme:tenant:catalog_rev", "1")
    return client


@pytest.fixture
def world(redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> _World:
    from motet.core.workers.events import global_bus

    templates.reload_templates(Path(__file__).resolve().parents[4] / "config" / "lockbox_templates.yaml")
    found = _World(redis)
    monkeypatch.setattr(global_bus, "publish", lambda event: None)
    monkeypatch.setattr("motet.core.security.lockbox.get_lockbox", lambda: found.lockbox)
    monkeypatch.setattr("motet.core.security.oauth_manager.get_oauth_manager", lambda: found.oauth)
    define_remote_sign_in(redis, "acme", "linear", LINEAR_RECORD)
    monkeypatch.setattr("motet.core.bundles.mcp_installs.installed_mcp_services",
                        lambda tenant_id: dict(INSTALLED) if tenant_id == "acme" else {})

    async def _status(server_id: str, principal_id: str, tenant_id: str, project_id: str) -> Dict[str, Any]:
        if found.sign_in_status.get("unavailable"):
            from motet.core.security.oauth_manager import TokenValidationUnavailable

            raise TokenValidationUnavailable(server_id, "HTTP 503 from the token check")
        if found.sign_in_status.get("rejected"):
            tokens = await found.oauth.get_tokens(server_id, principal_id, tenant_id, project_id)
            await found.oauth.store_tokens(server_id, tokens, principal_id=principal_id, tenant_id=tenant_id,
                                           project_id=project_id, needs_reconnect=True)
            return {"configured": True, "authenticated": False, "scopes": [], "has_refresh_token": True}
        return {"configured": True, "authenticated": True, "scopes": ["calendar.readonly"],
                "has_refresh_token": True, "validated": True}

    async def _revoke(server_id: str, principal_id: str, tenant_id: str, project_id: str,
                      revoke_at_provider: bool = False) -> Dict[str, Any]:
        found.revoked.append((server_id, principal_id, project_id, revoke_at_provider))
        await found.oauth.delete_tokens(server_id, principal_id, tenant_id, project_id)
        return {"success": True, "provider_revoked": True, "message": "ok"}

    monkeypatch.setattr(found.oauth, "get_oauth_status", _status, raising=False)
    monkeypatch.setattr(found.oauth, "revoke_credentials", _revoke, raising=False)
    yield found
    templates.reload_templates()


def _client(principal: Principal = ADA) -> TestClient:
    app = FastAPI()
    app.include_router(lockbox_api.router)
    app.dependency_overrides[get_current_principal] = lambda: principal
    return TestClient(app)


def _sign_in(world: _World, service: str = "org_linear", project: str = "research", principal: str = "ada") -> None:
    import asyncio

    asyncio.run(world.oauth.store_tokens(
        service, {"access_token": "at-secret", "refresh_token": "rt-secret", "expires_at": LATER,
                  "account": "ada@example.com",
                  # What a sign-in's callback records for an organization's service: where its token came from.
                  **({"_token_url": LINEAR_RECORD["token_endpoint"]} if service == "org_linear" else {})},
        principal_id=principal, tenant_id="acme", project_id=project))


NOT_PEOPLE = [
    Principal(id="service-account:ci", roles=["user"], tenant_id="acme", claims={"type": "service_account"}),
    Principal(id="api-key-user", roles=["user"], tenant_id="acme", claims={"type": "api_key"}),
    Principal(id="dev", roles=["user"], tenant_id="acme", claims={"type": "header", "source": "dev_mode"}),
    Principal(id="service:acme", roles=[], tenant_id="acme"),
    Principal(id="seat:worker_1", roles=[], tenant_id="acme"),
    Principal(id="system:scheduler", roles=[], tenant_id="acme"),
    Principal(id="ada", roles=["user"], tenant_id="platform"),
]


@pytest.mark.parametrize("caller", NOT_PEOPLE, ids=lambda p: f"{p.tenant_id}:{p.id}")
def test_every_route_takes_a_signed_in_person_only(world: _World, redis: MemoryRedis, caller: Principal) -> None:
    client = _client(caller)
    answers = [
        client.get("/api/v1/lockbox/entries"),
        client.get("/api/v1/lockbox/entries/github"),
        client.put("/api/v1/lockbox/entries/github", json={"token": TOKEN}),
        client.delete("/api/v1/lockbox/entries/github"),
        client.put("/api/v1/lockbox/entries/github/uses/mcp:github", json={"on": True}),
        client.delete("/api/v1/lockbox/entries/github/uses/mcp:github"),
    ]
    assert [a.status_code for a in answers] == [403] * 6
    assert world.vault.reads == [] and world.vault.rows == {} and world.requests == []
    assert redis.hgetall("acme:lockbox:uses") == {}


def test_the_list_names_every_service_and_the_entry_this_project_uses(world: _World) -> None:
    _sign_in(world, "org_linear", "research")
    client = _client()
    assert client.put("/api/v1/lockbox/entries/github", json={"token": TOKEN}).status_code == 200
    got = client.get("/api/v1/lockbox/entries")
    assert got.status_code == 200, got.text
    body = got.json()
    assert body["project_id"] == "research"
    rows = {row["entry"]: row for row in body["entries"]}
    assert list(rows) == ["github", "google_workspace", "org_linear"]
    assert (rows["github"]["state"], rows["github"]["kind"], rows["github"]["scope"], rows["github"]["kinds"]) == (
        "connected", "token", "organization", ["token"])
    assert (rows["github"]["account"], rows["github"]["last4"], rows["github"]["title"]) == (
        "ada-lovelace", "4f2a", "GitHub")
    assert "personal access token" in rows["github"]["help"]
    assert (rows["org_linear"]["state"], rows["org_linear"]["kind"], rows["org_linear"]["scope"], rows["org_linear"]["project_id"]) == (
        "connected", "sign_in", "project", "research")
    assert (rows["org_linear"]["source"], rows["org_linear"]["description"], rows["org_linear"]["account"]) == (
        "organization", "https://mcp.linear.app/mcp", "ada@example.com")
    assert "remote" not in rows["org_linear"]
    # The sign-in is consent for its own server in its own project.
    assert rows["org_linear"]["uses"] == [{"consumer": "mcp:linear", "project_id": "research", "allowed": True,
                                       "on": True, "since": 0.0, "implied": True, "access": "", "asked": "", "stale": False,
                                       "service_changed": False, "in_force": ""}]
    assert (rows["google_workspace"]["state"], rows["google_workspace"]["kind"]) == ("needs_connection", "")
    for secret in (TOKEN, "at-secret", "rt-secret"):
        assert secret not in got.text
    assert not any("value" in row or "token" in row or "access_token" in row for row in body["entries"])

    elsewhere = _client(Principal(id="ada", roles=["user"], tenant_id="acme", project_id="default"))
    there = {row["entry"]: row for row in elsewhere.get("/api/v1/lockbox/entries").json()["entries"]}
    assert there["github"]["state"] == "connected"  # the token serves every project
    assert there["org_linear"]["state"] == "needs_connection"  # the sign-in is research's own
    bob = _client(Principal(id="bob", roles=["user"], tenant_id="acme", project_id="research"))
    assert {row["state"] for row in bob.get("/api/v1/lockbox/entries").json()["entries"]} == {"needs_connection"}


def test_a_row_names_the_servers_that_ask_for_the_entry(world: _World) -> None:
    rows = {row["entry"]: row for row in _client().get("/api/v1/lockbox/entries").json()["entries"]}
    server = {"bundle_id": "", "bundle_type": "", "access": "", "publisher": "", "hosts": []}  # an MCP server is no bundle
    assert rows["github"]["asked_by"] == [
        {"consumer": "mcp:github", "server_id": "github", "title": "GitHub", **server},
        {"consumer": "mcp:github_enterprise", "server_id": "github_enterprise", "title": "GitHub Enterprise", **server}]
    assert rows["google_workspace"]["asked_by"] == [
        {"consumer": "mcp:google_workspace", "server_id": "google_workspace", "title": "Google Workspace", **server}]
    assert [a["consumer"] for a in rows["org_linear"]["asked_by"]] == ["mcp:linear"]
    # A server that signs in with the organization's key, or not at all, asks for nobody's entry.
    asked = {a["server_id"] for row in rows.values() for a in row["asked_by"]}
    assert "weather" not in asked and "notes" not in asked
    assert _client().get("/api/v1/lockbox/entries/github").json()["asked_by"] == rows["github"]["asked_by"]


def test_a_lockbox_lists_a_service_the_person_has_or_that_something_asks_for(world: _World, redis: MemoryRedis,
                                                                           monkeypatch) -> None:
    client = _client()
    rows = {row["entry"]: row for row in client.get("/api/v1/lockbox/entries").json()["entries"]}
    # Every service is answered; each one here is asked for by a server the organization installed.
    assert {name: row["listed"] for name, row in rows.items()} == {
        "github": True, "google_workspace": True, "org_linear": True}
    # With nothing installed that asks, a template is a service the person can add, not one the lockbox lists.
    monkeypatch.setattr("motet.core.bundles.mcp_installs.installed_mcp_services", lambda tenant_id: {})
    from motet.core.security.lockbox_services import services_key

    redis.hdel(services_key("acme"), "org_linear")  # the server is removed, and its sign-in with it
    rows = {row["entry"]: row for row in client.get("/api/v1/lockbox/entries").json()["entries"]}
    assert {name: (row["listed"], row["state"]) for name, row in rows.items()} == {
        "github": (False, "needs_connection"), "google_workspace": (False, "needs_connection")}
    # Once they have an entry it is listed, whatever asks for it.
    assert client.put("/api/v1/lockbox/entries/github", json={"token": TOKEN}).json()["listed"] is True
    rows = {row["entry"]: row for row in client.get("/api/v1/lockbox/entries").json()["entries"]}
    assert (rows["github"]["listed"], rows["google_workspace"]["listed"]) == (True, False)
    assert client.get("/api/v1/lockbox/entries/google_workspace").json()["listed"] is False


def test_a_projects_own_entry_says_which_entry_it_is_used_in_place_of(world: _World) -> None:
    client = _client()
    assert client.put("/api/v1/lockbox/entries/github", json={"token": TOKEN}).json()["replaces"] is None
    world.login = "ada-at-work"
    own = client.put("/api/v1/lockbox/entries/github", json={"token": "ghp_projecttokenprojecttoken9c1d",
                                                           "every_project": False}).json()
    assert (own["scope"], own["account"], own["last4"]) == ("project", "ada-at-work", "9c1d")
    assert own["replaces"] == {"state": "connected", "kind": "token", "account": "ada-lovelace", "last4": "4f2a",
                               "expires_at": None, "reconnect_reason": ""}
    listed = {row["entry"]: row for row in client.get("/api/v1/lockbox/entries").json()["entries"]}
    assert listed["github"]["replaces"] == own["replaces"]
    assert TOKEN not in client.get("/api/v1/lockbox/entries").text
    # Another project uses the entry for every project, which replaces nothing.
    elsewhere = _client(Principal(id="ada", roles=["user"], tenant_id="acme", project_id="billing"))
    other = elsewhere.get("/api/v1/lockbox/entries/github").json()
    assert (other["scope"], other["account"], other["replaces"]) == ("organization", "ada-lovelace", None)
    # With the project's own entry gone, the one for every project is used there again.
    assert client.delete("/api/v1/lockbox/entries/github", params={"scope": "project"}).status_code == 200
    again = client.get("/api/v1/lockbox/entries/github").json()
    assert (again["scope"], again["account"], again["replaces"]) == ("organization", "ada-lovelace", None)


def test_saving_a_token_checks_it_first_and_never_returns_it(world: _World, redis: MemoryRedis) -> None:
    client = _client()
    saved = client.put("/api/v1/lockbox/entries/github", json={"token": TOKEN})
    assert saved.status_code == 200, saved.text
    assert (saved.json()["account"], saved.json()["scope"], saved.json()["last4"]) == (
        "ada-lovelace", "organization", "4f2a")
    assert TOKEN not in saved.text and world.requests[0].headers["authorization"] == f"Bearer {TOKEN}"
    assert lb.entry_vault_id("github", "acme", "ada") in world.vault.rows
    assert saved.json()["uses"] == []  # saved from the lockbox: no tool is allowed yet

    world.login = "ada-at-work"
    own = client.put("/api/v1/lockbox/entries/github",
                     json={"token": OTHER_TOKEN, "every_project": False, "allow": "mcp:github"})
    assert (own.json()["scope"], own.json()["project_id"], own.json()["account"]) == (
        "project", "research", "ada-at-work")
    assert lb.entry_vault_id("github", "acme", "ada", "research") in world.vault.rows
    # Saved from a tool's prompt: that server is allowed in this project in the same call.
    assert [(u["consumer"], u["project_id"], u["on"]) for u in own.json()["uses"]] == [
        ("mcp:github", "research", True)]
    assert uses.allowed("acme", "github", "research", "ada", "mcp:github")

    world.status = 401
    refused = client.put("/api/v1/lockbox/entries/github", json={"token": "ghp_deadtokendeadtoken0000"})
    assert refused.status_code == 400 and "did not accept the token" in refused.json()["detail"]
    world.status = 502
    unchecked = client.put("/api/v1/lockbox/entries/github", json={"token": "ghp_deadtokendeadtoken0000"})
    assert unchecked.status_code == 503 and "ghp_deadtoken" not in unchecked.text
    assert world.vault.rows[lb.entry_vault_id("github", "acme", "ada")]["value"] == TOKEN  # nothing replaced

    assert client.put("/api/v1/lockbox/entries/org_linear", json={"token": TOKEN}).status_code == 400  # a sign-in only
    assert client.put("/api/v1/lockbox/entries/nope", json={"token": TOKEN}).status_code == 404
    assert client.put("/api/v1/lockbox/entries/github", json={"token": TOKEN, "allow": "github"}).status_code == 400
    assert client.put("/api/v1/lockbox/entries/github", json={}).status_code == 422
    assert "SecretStr" in repr(lockbox_api.SaveTokenRequest(token=TOKEN)) and TOKEN not in repr(
        lockbox_api.SaveTokenRequest(token=TOKEN))


def test_showing_an_entry_asks_a_sign_ins_provider_and_marks_a_rejected_token(world: _World) -> None:
    client = _client()
    assert client.get("/api/v1/lockbox/entries/nope").status_code == 404
    none = client.get("/api/v1/lockbox/entries/github")
    assert none.status_code == 200 and (none.json()["state"], none.json()["validated"]) == ("needs_connection", False)

    client.put("/api/v1/lockbox/entries/github", json={"token": TOKEN})
    token = client.get("/api/v1/lockbox/entries/github").json()
    assert (token["state"], token["kind"], token["scopes"], token["has_refresh_token"]) == (
        "connected", "token", [], None)

    _sign_in(world, "org_linear", "research")
    shown = client.get("/api/v1/lockbox/entries/org_linear")
    assert shown.status_code == 200, shown.text
    assert (shown.json()["state"], shown.json()["scopes"], shown.json()["has_refresh_token"],
            shown.json()["validated"]) == ("connected", ["calendar.readonly"], True, True)
    assert "at-secret" not in shown.text and "rt-secret" not in shown.text

    world.sign_in_status = {"unavailable": True}  # the provider cannot be asked: the entry stands as stored
    unasked = client.get("/api/v1/lockbox/entries/org_linear").json()
    assert (unasked["state"], unasked["validated"]) == ("connected", False)

    world.sign_in_status = {"rejected": True}
    dead = client.get("/api/v1/lockbox/entries/org_linear").json()
    assert (dead["state"], dead["reconnect_reason"]) == ("needs_reconnect", "validation_failed")


def test_removing_takes_the_entry_this_project_uses_or_the_one_scope_names(world: _World) -> None:
    client = _client()
    assert client.delete("/api/v1/lockbox/entries/github").status_code == 404
    assert client.delete("/api/v1/lockbox/entries/nope").status_code == 404
    assert client.delete("/api/v1/lockbox/entries/github", params={"scope": "everything"}).status_code == 422

    client.put("/api/v1/lockbox/entries/github", json={"token": TOKEN})
    client.put("/api/v1/lockbox/entries/github", json={"token": OTHER_TOKEN, "every_project": False})
    gone = client.delete("/api/v1/lockbox/entries/github")  # the project's own is the one in use here
    assert gone.status_code == 200 and gone.json() == {"entry": "github", "removed": True, "scope": "project"}
    assert list(world.vault.rows) == [lb.entry_vault_id("github", "acme", "ada")]
    assert client.delete("/api/v1/lockbox/entries/github", params={"scope": "project"}).status_code == 404
    assert client.delete("/api/v1/lockbox/entries/github", params={"scope": "organization"}).json()["scope"] == (
        "organization")
    assert world.vault.rows == {}

    _sign_in(world, "org_linear", "research")
    assert client.delete("/api/v1/lockbox/entries/org_linear").json()["scope"] == "project"
    assert world.revoked == [("org_linear", "ada", "research", True)]  # revoked at the provider too


def test_a_use_is_set_for_the_requests_project_only(world: _World) -> None:
    client = _client()
    client.put("/api/v1/lockbox/entries/github", json={"token": TOKEN})
    allowed = client.put("/api/v1/lockbox/entries/github/uses/mcp:github", json={"on": True})
    assert allowed.status_code == 200, allowed.text
    assert allowed.json()["entry"] == "github"
    assert (allowed.json()["use"]["consumer"], allowed.json()["use"]["project_id"], allowed.json()["use"]["on"]) == (
        "mcp:github", "research", True)
    assert uses.allowed("acme", "github", "research", "ada", "mcp:github")
    assert not uses.allowed("acme", "github", "default", "ada", "mcp:github")
    assert not uses.allowed("acme", "github", "research", "bob", "mcp:github")

    off = client.put("/api/v1/lockbox/entries/github/uses/mcp:github", json={"on": False})
    assert off.json()["use"]["on"] is False and not uses.allowed("acme", "github", "research", "ada", "mcp:github")
    assert client.put("/api/v1/lockbox/entries/github/uses/mcp:github", json={}).json()["use"]["on"] is True

    for bad in ("github", "mcp:", "bundle:x", "mcp:a:b", "conversation:", "workspace:", "conversation:a b",
                "conversationsx"):
        assert client.put(f"/api/v1/lockbox/entries/github/uses/{bad}", json={"on": True}).status_code == 400, bad
    assert client.put("/api/v1/lockbox/entries/nope/uses/mcp:github", json={"on": True}).status_code == 404


def test_forgetting_a_use_deletes_the_persons_record_in_the_requests_project_only(world: _World) -> None:
    client = _client()
    client.put("/api/v1/lockbox/entries/github", json={"token": TOKEN})
    client.put("/api/v1/lockbox/entries/github/uses/mcp:linear", json={"on": True})
    uses.set_use("acme", "github", "default", "ada", "mcp:linear", on=True)
    uses.set_use("acme", "github", "research", "bob", "mcp:linear", on=True)

    gone = client.delete("/api/v1/lockbox/entries/github/uses/mcp:linear")
    assert gone.status_code == 200, gone.text
    assert gone.json() == {"entry": "github", "consumer": "mcp:linear", "forgotten": True}
    assert uses.record("acme", "github", "research", "ada", "mcp:linear") is None
    # Another project's record and another person's stay.
    assert uses.allowed("acme", "github", "default", "ada", "mcp:linear")
    assert uses.allowed("acme", "github", "research", "bob", "mcp:linear")

    again = client.delete("/api/v1/lockbox/entries/github/uses/mcp:linear")
    assert again.status_code == 200 and again.json()["forgotten"] is False
    assert client.delete("/api/v1/lockbox/entries/github/uses/mcp:a:b").status_code == 400
    assert client.delete("/api/v1/lockbox/entries/nope/uses/mcp:linear").status_code == 404


def test_a_tools_bundle_that_may_read_the_entry_is_listed_and_allowed_like_a_server(
        world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.security.lockbox_bundles import AskingBundle

    may_ask = AskingBundle("crm-tools", version="v7", publisher="vendor", hosts=("api.github.com",), kind="tools")
    judged: List[Any] = []

    def reading(_client: Any, tenant_id: str, bundle_id: str, entry: str) -> AskingBundle:
        judged.append((tenant_id, bundle_id, entry))
        if (tenant_id, bundle_id, entry) == ("acme", "crm-tools", "github"):
            return may_ask
        return AskingBundle(bundle_id, refusal=f"the bundle {bundle_id} is not installed in this organization")

    monkeypatch.setattr("motet.core.security.lockbox_bundles.bundles_asking",
                        lambda _client, tenant_id: {"github": [may_ask]} if tenant_id == "acme" else {})
    monkeypatch.setattr("motet.core.security.lockbox_bundles.asking_bundle", reading)
    client = _client()
    client.put("/api/v1/lockbox/entries/github", json={"token": TOKEN})

    # The row names it after the servers, with its publisher and where its code can send the value.
    asked_by = client.get("/api/v1/lockbox/entries/github").json()["asked_by"]
    assert [a["consumer"] for a in asked_by] == ["mcp:github", "mcp:github_enterprise", "bundle:crm-tools"]
    assert asked_by[-1] == {"consumer": "bundle:crm-tools", "server_id": "", "title": "crm-tools",
                            "bundle_id": "crm-tools", "bundle_type": "tools", "access": "", "publisher": "vendor",
                            "hosts": ["api.github.com"]}

    allowed = client.put("/api/v1/lockbox/entries/github/uses/bundle:crm-tools", json={"on": True})
    assert allowed.status_code == 200, allowed.text
    assert allowed.json()["use"]["consumer"] == "bundle:crm-tools"
    # A tools bundle's use has no level: its code holds the value itself, and no proxy stands between.
    assert (allowed.json()["use"]["access"], allowed.json()["use"]["asked"]) == ("", "")
    leveled = client.put("/api/v1/lockbox/entries/github/uses/bundle:crm-tools", json={"on": True, "access": "read"})
    assert leveled.status_code == 400 and "skills bundle has an access level" in leveled.json()["detail"]
    assert uses.allowed("acme", "github", "research", "ada", "bundle:crm-tools")
    assert not uses.allowed("acme", "github", "default", "ada", "bundle:crm-tools")  # this project only
    assert not uses.allowed("acme", "github", "research", "ada", "mcp:github")       # and this consumer only

    # A bundle that may not read the entry is never allowed, for this entry or another.
    refused = client.put("/api/v1/lockbox/entries/github/uses/bundle:other-tools", json={"on": True})
    assert refused.status_code == 400 and "is not installed in this organization" in refused.json()["detail"]
    assert not uses.allowed("acme", "github", "research", "ada", "bundle:other-tools")
    for bad in ("bundle:", "bundle:Crm", "bundle:a:b", "bundle:a/b"):
        assert client.put(f"/api/v1/lockbox/entries/github/uses/{bad}", json={"on": True}).status_code in (400, 404), bad

    # Switching a use off is the person's to do whatever became of the bundle.
    judged.clear()
    off = client.put("/api/v1/lockbox/entries/github/uses/bundle:crm-tools", json={"on": False})
    assert off.status_code == 200 and off.json()["use"]["on"] is False and judged == []
    assert not uses.allowed("acme", "github", "research", "ada", "bundle:crm-tools")

    # Saving a token can allow the bundle in the same step, under the same rule.
    saved = client.put("/api/v1/lockbox/entries/github", json={"token": OTHER_TOKEN, "allow": "bundle:crm-tools"})
    assert saved.status_code == 200, saved.text
    assert uses.allowed("acme", "github", "research", "ada", "bundle:crm-tools")
    assert client.put("/api/v1/lockbox/entries/github",
                      json={"token": OTHER_TOKEN, "allow": "bundle:other-tools"}).status_code == 400


def test_a_skills_bundle_is_listed_with_its_level_and_allowed_at_that_level_or_below(
        world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.security.lockbox_bundles import AskingBundle

    declared = {"access": "write"}

    def reading(_client: Any, tenant_id: str, bundle_id: str, entry: str) -> AskingBundle:
        if (tenant_id, bundle_id, entry) == ("acme", "gh-skills", "github"):
            return AskingBundle("gh-skills", version="v3", publisher="vendor", kind="skills",
                                 access=declared["access"], hosts=("api.github.com", "github.com"))
        return AskingBundle(bundle_id, refusal=f"the bundle {bundle_id} is not installed in this organization")

    monkeypatch.setattr("motet.core.security.lockbox_bundles.bundles_asking",
                        lambda _client, tenant_id: {"github": [reading(None, tenant_id, "gh-skills", "github")]}
                        if tenant_id == "acme" else {})
    monkeypatch.setattr("motet.core.security.lockbox_bundles.asking_bundle", reading)
    client = _client()
    client.put("/api/v1/lockbox/entries/github", json={"token": TOKEN})
    use_url = "/api/v1/lockbox/entries/github/uses/bundle:gh-skills"

    # The row names it with its type, the hosts the entry is sent to for it and the level its version declares.
    asker = client.get("/api/v1/lockbox/entries/github").json()["asked_by"][-1]
    assert asker == {"consumer": "bundle:gh-skills", "server_id": "", "title": "gh-skills", "bundle_id": "gh-skills",
                     "bundle_type": "skills", "access": "write", "publisher": "vendor",
                     "hosts": ["api.github.com", "github.com"]}

    # Allow starts at the declared level; the person may hold it to read, and a switch keeps what they chose.
    allowed = client.put(use_url, json={"on": True})
    assert allowed.status_code == 200, allowed.text
    assert (allowed.json()["use"]["access"], allowed.json()["use"]["asked"]) == ("write", "write")
    held = client.put(use_url, json={"on": True, "access": "read"}).json()["use"]
    assert (held["access"], held["asked"]) == ("read", "write")
    off = client.put(use_url, json={"on": False}).json()["use"]
    assert (off["on"], off["access"], off["asked"]) == (False, "read", "write")
    listed = [u for u in client.get("/api/v1/lockbox/entries/github").json()["uses"] if u["consumer"] == "bundle:gh-skills"]
    assert [(u["on"], u["access"], u["asked"]) for u in listed] == [(False, "read", "write")]
    assert client.put(use_url, json={"on": True, "access": "admin"}).status_code == 422

    # A level above what the installed version declares is refused, and nothing changes.
    declared["access"] = "read"
    above = client.put(use_url, json={"on": True, "access": "write"})
    assert above.status_code == 400 and "gh-skills declares read only access to github" in above.json()["detail"]
    assert uses.record("acme", "github", "research", "ada", "bundle:gh-skills")["access"] == "read"
    # Saving a token can allow it in the same step, at the declared level.
    saved = client.put("/api/v1/lockbox/entries/github", json={"token": OTHER_TOKEN, "allow": "bundle:gh-skills"})
    assert saved.status_code == 200, saved.text
    assert uses.record("acme", "github", "research", "ada", "bundle:gh-skills")["on"] is True
    # A skills bundle that names no credential for the entry cannot be allowed.
    assert client.put("/api/v1/lockbox/entries/github/uses/bundle:other-skills", json={"on": True}).status_code == 400


def test_a_skills_bundles_row_says_what_its_installed_version_asks_for_when_that_is_less(
        world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.security.lockbox_bundles import AskingBundle

    declared = {"access": "write"}

    def reading(_client: Any, tenant_id: str, bundle_id: str, entry: str) -> AskingBundle:
        return AskingBundle("gh-skills", version="v3", publisher="vendor", kind="skills", access=declared["access"],
                            hosts=("api.github.com",))

    monkeypatch.setattr("motet.core.security.lockbox_bundles.bundles_asking",
                        lambda _client, tenant_id: {"github": [reading(None, tenant_id, "gh-skills", "github")]}
                        if tenant_id == "acme" else {})
    monkeypatch.setattr("motet.core.security.lockbox_bundles.asking_bundle", reading)
    client = _client()
    client.put("/api/v1/lockbox/entries/github", json={"token": TOKEN})
    use_url = "/api/v1/lockbox/entries/github/uses/bundle:gh-skills"

    def row() -> Dict[str, Any]:
        found = client.get("/api/v1/lockbox/entries/github").json()["uses"]
        return next(use for use in found if use["consumer"] == "bundle:gh-skills")

    held = client.put(use_url, json={"on": True, "access": "read"}).json()["use"]
    assert (held["access"], held["asked"]) == ("read", "write")
    assert row()["asked"] == "write"  # held to read against a declared write: the row says what was asked

    # The version moves to read. The row follows it before anyone touches the use, and the record is left alone.
    declared["access"] = "read"
    assert (row()["access"], row()["asked"]) == ("read", "read")
    assert uses.record("acme", "github", "research", "ada", "bundle:gh-skills")["asked"] == "write"
    # Switching the use on stores the installed version's level; what the person allowed is unchanged.
    switched = client.put(use_url, json={"on": True}).json()["use"]
    assert (switched["access"], switched["asked"]) == ("read", "read")
    assert uses.record("acme", "github", "research", "ada", "bundle:gh-skills")["asked"] == "read"

    # The next version asks for write: the row says what the person last answered for, so a screen asks again.
    declared["access"] = "write"
    assert (row()["access"], row()["asked"]) == ("read", "read")
    assert client.get("/api/v1/lockbox/entries/github").json()["asked_by"][-1]["access"] == "write"


def test_the_services_of_an_organization_are_the_templates_and_its_remote_servers_that_sign_in(world: _World) -> None:
    services = lockbox_api.lockbox_services("acme")
    assert {name: service["kinds"] for name, service in services.items()} == {
        "github": ["token"], "google_workspace": ["sign_in"], "org_linear": ["sign_in"]}
    assert services["google_workspace"]["title"] == "Google Workspace" and services["google_workspace"]["description"]
    assert (services["org_linear"]["source"], services["google_workspace"]["source"]) == ("organization", "platform")
    # A template is a service whether or not the organization installed a server that uses it.
    assert set(lockbox_api.lockbox_services("globex")) == {"github", "google_workspace"}


def test_both_api_models_carry_every_field_of_an_entrys_description() -> None:
    """``EntryDescription`` is answered by ``GET /api/v1/lockbox/entries`` (``LockboxEntry``) and by the worker
    seat's ``POST /api/v1/vault/entry-describe`` (``VaultEntryDescribeResponse``). A field added to the dataclass
    and to one model only would be dropped by the other; none of the three has a field for a value."""
    from dataclasses import fields

    from motet.interfaces.api.v1 import vault as vault_api

    described = {field.name for field in fields(lb.EntryDescription)}
    assert described <= set(lockbox_api.LockboxEntry.model_fields)
    assert described == set(vault_api.VaultEntryDescribeResponse.model_fields)
    # What the person's own route adds is about the service and its servers, never about the stored entry.
    assert set(lockbox_api.LockboxEntry.model_fields) - described == {
        "description", "kinds", "help", "asked_by", "replaces", "code_reaches", "listed", "sign_in_reach",
        "install_url", "installations", "source", "narrowed", "added_by", "sent_to", "signs_in_at", "tokens_at"}
    for names in (described, set(lockbox_api.LockboxEntry.model_fields)):
        assert not names & {"value", "token", "access_token", "refresh_token", "secret"}


# ------------------------------------------------------------------ the agent's own code in a workspace

OWN_WORKSPACE = "ws_0123456789abcdef"


@pytest.fixture
def owned(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ada owns the conversation ``conv-1`` and the workspace ``OWN_WORKSPACE`` in research, and nothing else."""
    from motet.core.conversations import ownership
    from motet.core.distributed.seats import own_workspaces

    def _authorize(*, project_id: str, tenant_id: str, principal_id: str, conversation_id: str,
                   bind_if_unclaimed: bool) -> None:
        assert bind_if_unclaimed is False  # asking about a use never claims a conversation
        if (tenant_id, project_id, principal_id, conversation_id) != ("acme", "research", "ada", "conv-1"):
            raise ownership.ConversationAccessDenied(conversation_id=conversation_id)

    def _owned(tenant_id: str, workspace_id: str, *, project_id: str, owner_id: str) -> Any:
        mine = (tenant_id, workspace_id, project_id, owner_id) == ("acme", OWN_WORKSPACE, "research", "ada")
        return object() if mine else None

    monkeypatch.setattr(ownership, "authorize_conversation_access_sync", _authorize)
    monkeypatch.setattr(own_workspaces, "owned", _owned)


def _setting(redis: MemoryRedis, value: str, project: str = "research") -> None:
    from motet.core.tenancy.agent_accounts import agent_accounts_key

    redis.hset(agent_accounts_key("acme"), project, value)


def _put_use(client: TestClient, consumer: str, entry: str = "github", **body: Any) -> Any:
    return client.put(f"/api/v1/lockbox/entries/{entry}/uses/{consumer}", json=body)


def test_the_agents_own_code_is_allowed_only_where_the_project_lets_members_do_that(
        world: _World, redis: MemoryRedis, owned: None) -> None:
    client = _client()
    client.put("/api/v1/lockbox/entries/github", json={"token": TOKEN})
    listed = client.get("/api/v1/lockbox/entries").json()
    assert listed["agent_accounts"] is False
    rows = {row["entry"]: row for row in listed["entries"]}
    assert rows["github"]["code_reaches"] == "`gh` and `git` to github.com" and rows["org_linear"]["code_reaches"] == ""

    # Off unless an admin of the organization turns it on for the project: nothing can be allowed.
    for consumer in ("conversation:conv-1", f"workspace:{OWN_WORKSPACE}", "conversations"):
        refused = _put_use(client, consumer, on=True)
        assert refused.status_code == 403 and "admin" in refused.json()["detail"], consumer
        assert uses.record("acme", "github", "research", "ada", consumer) is None
    _setting(redis, "on", project="default")  # another project's setting says nothing here
    assert _put_use(client, "conversations", on=True).status_code == 403

    _setting(redis, "on")
    assert client.get("/api/v1/lockbox/entries").json()["agent_accounts"] is True
    allowed = _put_use(client, "conversation:conv-1", on=True)
    assert allowed.status_code == 200, allowed.text
    assert allowed.json()["use"] == {"consumer": "conversation:conv-1", "project_id": "research", "allowed": True,
                                     "on": True, "since": allowed.json()["use"]["since"], "implied": False,
                                     "access": "read", "asked": "", "stale": False,
                                       "service_changed": False, "in_force": None}
    assert _put_use(client, "conversation:conv-1", access="write").json()["use"]["access"] == "write"
    off = _put_use(client, "conversation:conv-1", on=False).json()["use"]
    assert (off["on"], off["access"]) == (False, "write")  # a switch keeps the level
    assert _put_use(client, f"workspace:{OWN_WORKSPACE}").json()["use"]["access"] == "read"
    assert _put_use(client, "conversations", access="read").json()["use"]["consumer"] == "conversations"
    shown = {use["consumer"]: use for use in client.get("/api/v1/lockbox/entries/github").json()["uses"]}
    assert shown["conversation:conv-1"]["access"] == "write" and shown["conversations"]["access"] == "read"

    # Switching a use off is never refused, the setting off included.
    _setting(redis, "off")
    assert _put_use(client, "conversations", on=False).json()["use"]["on"] is False
    assert _put_use(client, "conversations", on=True).status_code == 403
    assert TOKEN not in client.get("/api/v1/lockbox/entries").text


def test_a_use_by_the_agents_own_code_names_the_callers_own_chat_or_workspace_and_an_entry_it_can_use(
        world: _World, redis: MemoryRedis, owned: None) -> None:
    client = _client()
    _setting(redis, "on")
    client.put("/api/v1/lockbox/entries/github", json={"token": TOKEN})

    for consumer in ("conversation:conv-2", "workspace:ws_ffffffffffffffff"):  # someone else's, or no such thing
        for on in (True, False):
            assert _put_use(client, consumer, on=on).status_code == 404, (consumer, on)
        assert uses.record("acme", "github", "research", "ada", consumer) is None
    bob = _client(Principal(id="bob", roles=["user"], tenant_id="acme", project_id="research"))
    assert _put_use(bob, "conversation:conv-1").status_code == 404
    assert _put_use(bob, f"workspace:{OWN_WORKSPACE}").status_code == 404
    elsewhere = _client(Principal(id="ada", roles=["user"], tenant_id="acme", project_id="default"))
    assert _put_use(elsewhere, "conversation:conv-1").status_code == 404  # the chat is another project's

    # An entry no workspace proxy can add to a request cannot be given to the agent's own code.
    _sign_in(world)
    refused = _put_use(client, "conversation:conv-1", entry="org_linear")
    assert refused.status_code == 400 and "cannot use org_linear" in refused.json()["detail"]
    # A level is the agent's own code's: a server and a bundle have none, and there are two levels.
    assert _put_use(client, "mcp:github", access="read").status_code == 400
    assert _put_use(client, "conversation:conv-1", access="admin").status_code == 422
    assert uses.record("acme", "github", "research", "ada", "conversation:conv-1") is None


def test_a_token_saved_with_a_chat_to_allow_is_held_to_the_allow_routes_checks_and_starts_read_only(
        world: _World, redis: MemoryRedis, owned: None) -> None:
    client = _client()
    save = {"token": TOKEN, "allow": "conversation:conv-1"}

    # The project's setting is off: nothing is allowed, and the token is not stored either.
    assert client.put("/api/v1/lockbox/entries/github", json=save).status_code == 403
    assert client.get("/api/v1/lockbox/entries/github").json()["state"] == "needs_connection"

    _setting(redis, "on")
    # A chat that is not the caller's, and an entry no workspace can use, are refused before anything is stored.
    other = client.put("/api/v1/lockbox/entries/github", json={"token": TOKEN, "allow": "conversation:not-mine"})
    assert other.status_code == 404
    assert client.get("/api/v1/lockbox/entries/github").json()["state"] == "needs_connection"

    saved = client.put("/api/v1/lockbox/entries/github", json=save)
    assert saved.status_code == 200, saved.text
    [use] = [u for u in saved.json()["uses"] if u["consumer"] == "conversation:conv-1"]
    assert (use["on"], use["access"]) == (True, "read")

    # Raised by the person, then a new token saved from a card: the card's allow is read only again.
    assert _put_use(client, "conversation:conv-1", on=True, access="write").json()["use"]["access"] == "write"
    again = client.put("/api/v1/lockbox/entries/github", json={"token": OTHER_TOKEN, "allow": "conversation:conv-1"})
    [use] = [u for u in again.json()["uses"] if u["consumer"] == "conversation:conv-1"]
    assert (use["on"], use["access"]) == (True, "read")


@pytest.fixture
def schedules(monkeypatch: pytest.MonkeyPatch) -> Dict[str, Any]:
    """The organization's schedules, by id: ``sched-1`` is Ada's in research and runs one shell command;
    ``sched-none`` has no creator, so it is nobody's."""
    from motet.core.commands.distributed import ScheduleType
    from motet.core.orchestration.scheduling import manager as scheduling
    from motet.core.orchestration.scheduling.models import ScheduleMetadata

    def made(schedule_id: str, **who: Any) -> ScheduleMetadata:
        fields: Dict[str, Any] = {"tenant_id": "acme", "project_id": "research", "created_by": "ada", **who}
        fields.setdefault("made_by", fields["created_by"] or "")
        return ScheduleMetadata(
            schedule_id=schedule_id, command_id=f"cmd-{schedule_id}", command_type="core.agent_turn",
            schedule_type=ScheduleType.RECURRING, metadata={"original_command_data": {"input": "list my PRs"}},
            **fields)

    stored = {"sched-1": made("sched-1"), "sched-ben": made("sched-ben", created_by="ben"),
              "sched-default": made("sched-default", project_id="default"),
              "sched-globex": made("sched-globex", tenant_id="globex"),
              "sched-none": made("sched-none", created_by=None)}

    class _Manager:
        def get_schedule(self, schedule_id: str, tenant_id: Any = None) -> Any:
            found = stored.get(schedule_id)
            return found if found is not None and (not tenant_id or found.tenant_id == tenant_id) else None

    monkeypatch.setattr(scheduling, "ScheduledCommandManager", _Manager)
    return stored


def test_a_person_approves_only_their_own_schedule_and_for_what_it_runs(
        world: _World, redis: MemoryRedis, schedules: Dict[str, Any]) -> None:
    from motet.core.orchestration.scheduling.models import schedule_target_digest

    client = _client()
    client.put("/api/v1/lockbox/entries/github", json={"token": TOKEN})
    digest = schedule_target_digest(schedules["sched-1"])

    # The project's setting for the agent's own code is off here: a schedule's approval does not ask it.
    approved = _put_use(client, "schedule:sched-1", on=True, target="what-a-request-says")
    assert approved.status_code == 200, approved.text
    assert approved.json()["use"] == {"consumer": "schedule:sched-1", "project_id": "research", "allowed": True,
                                      "on": True, "since": approved.json()["use"]["since"], "implied": False,
                                      "access": "read", "asked": "", "stale": False,
                                       "service_changed": False, "in_force": None}
    # The target is read from the stored schedule, never from the request.
    assert uses.record("acme", "github", "research", "ada", "schedule:sched-1")["target"] == digest
    assert uses.schedule_use("acme", "github", "research", "ada", "sched-1", digest) == "read"
    assert _put_use(client, "schedule:sched-1", access="write").json()["use"]["access"] == "write"
    assert uses.schedule_use("acme", "github", "research", "ada", "sched-1", digest) == "write"
    shown = {use["consumer"]: use for use in client.get("/api/v1/lockbox/entries/github").json()["uses"]}
    assert shown["schedule:sched-1"]["access"] == "write"

    assert shown["schedule:sched-1"]["stale"] is False and "target" not in shown["schedule:sched-1"]

    off = _put_use(client, "schedule:sched-1", on=False).json()["use"]
    assert (off["on"], off["access"], off["stale"]) == (False, "write", False)
    assert uses.schedule_use("acme", "github", "research", "ada", "sched-1", digest) is None
    # Switched on again for what it still runs: the level and the target are kept, and nothing is asked.
    assert _put_use(client, "schedule:sched-1", on=True).json()["use"]["access"] == "write"
    assert uses.schedule_use("acme", "github", "research", "ada", "sched-1", digest) == "write"

    # Someone else's schedule, another project's, another organization's, one nobody created, or none: 404, on or
    # off, nothing stored.
    for other in ("sched-ben", "sched-default", "sched-globex", "sched-none", "sched-missing"):
        for on in (True, False):
            assert _put_use(client, f"schedule:{other}", on=on).status_code == 404, (other, on)
        assert uses.record("acme", "github", "research", "ada", f"schedule:{other}") is None
    # An admin who may manage every schedule of the organization still approves only their own.
    admin = _client(Principal(id="ben-admin", roles=["user", "tenant-admin"], tenant_id="acme", project_id="research"))
    assert _put_use(admin, "schedule:sched-1").status_code == 404
    assert uses.record("acme", "github", "research", "ben-admin", "schedule:sched-1") is None

    # An entry no workspace proxy can add to a request, a level that is not one, and a name that is not a use's.
    _sign_in(world)
    refused = _put_use(client, "schedule:sched-1", entry="org_linear")
    assert refused.status_code == 400 and "cannot use org_linear" in refused.json()["detail"]
    assert _put_use(client, "schedule:sched-1", access="admin").status_code == 422
    assert _put_use(client, "schedule:").status_code == 400
    assert TOKEN not in client.get("/api/v1/lockbox/entries").text


def test_approving_a_schedule_clears_its_refused_runs_for_that_account_and_switching_it_off_does_not(
        world: _World, redis: MemoryRedis, schedules: Dict[str, Any]) -> None:
    """A run's row under Automations offers the card's approval; once given, the refused run is no longer shown."""
    from motet.core.orchestration.scheduling import accounts

    client = _client()
    client.put("/api/v1/lockbox/entries/github", json={"token": TOKEN})

    def refused() -> None:
        for entry in ("github", "google_workspace"):
            accounts.record_refused_run("acme", "sched-1", entry, target="t", project_id="research",
                                        principal_id="ada")

    refused()
    assert _put_use(client, "schedule:sched-1", on=True).status_code == 200
    assert accounts.refused(accounts.latest_fire("acme", "sched-1", "github")) is None
    refused()
    assert _put_use(client, "schedule:sched-1", on=False).status_code == 200
    assert accounts.refused(accounts.latest_fire("acme", "sched-1", "github")) is not None
    assert accounts.refused(accounts.latest_fire("acme", "sched-1", "google_workspace")) is not None  # another account's run
    # A token saved from the run's card, allowing the schedule, clears it the same way.
    refused()
    saved = client.put("/api/v1/lockbox/entries/github", json={"token": OTHER_TOKEN, "allow": "schedule:sched-1"})
    assert saved.status_code == 200, saved.text
    assert accounts.refused(accounts.latest_fire("acme", "sched-1", "github")) is None


def _schedule_use_shown(client: TestClient, schedule: str = "sched-1") -> Dict[str, Any]:
    """The schedule's use as the list and the one-entry route show it; the two must agree."""
    [listed] = [use for row in client.get("/api/v1/lockbox/entries").json()["entries"] if row["entry"] == "github"
                for use in row["uses"] if use["consumer"] == f"schedule:{schedule}"]
    [shown] = [use for use in client.get("/api/v1/lockbox/entries/github").json()["uses"]
               if use["consumer"] == f"schedule:{schedule}"]
    assert listed == shown
    return shown


def test_an_approval_of_a_schedule_that_changed_reads_stale_and_is_given_again_only_by_saying_so(
        world: _World, redis: MemoryRedis, schedules: Dict[str, Any]) -> None:
    """What a schedule runs changed after its person approved it: no row says allowed, and no switch or level
    button approves the new target without the request saying the person approves what it runs now."""
    from motet.core.orchestration.scheduling.models import schedule_target_digest

    client = _client()
    client.put("/api/v1/lockbox/entries/github", json={"token": TOKEN})
    digest = schedule_target_digest(schedules["sched-1"])
    assert _put_use(client, "schedule:sched-1", access="write").status_code == 200
    assert _schedule_use_shown(client)["stale"] is False

    schedules["sched-1"].metadata["original_command_data"] = {"input": "merge every open PR"}
    changed = schedule_target_digest(schedules["sched-1"])
    assert changed != digest

    def stored() -> Dict[str, Any]:
        return uses.record("acme", "github", "research", "ada", "schedule:sched-1")

    def fire_level(target: str) -> Any:
        return uses.schedule_use("acme", "github", "research", "ada", "sched-1", target)

    # The row: still the record the person made, and marked as approving nothing the schedule runs now.
    shown = _schedule_use_shown(client)
    assert (shown["allowed"], shown["on"], shown["access"], shown["stale"]) == (True, True, "write", True)
    assert "target" not in shown and digest not in client.get("/api/v1/lockbox/entries").text
    # A fire of what it runs now is given nothing, whatever the row's switch says.
    assert fire_level(changed) is None

    # The switch, and either level button, without saying so: 409, in words, and the record is as it was.
    before = stored()
    for body in ({"on": True}, {"on": True, "access": "read"}, {"on": True, "access": "write"}, {}):
        refused = _put_use(client, "schedule:sched-1", **body)
        assert refused.status_code == 409, (body, refused.text)
        assert "has changed since you allowed it" in refused.json()["detail"]
        assert stored() == before and fire_level(changed) is None

    # Switching it off is never refused, and approves nothing: the record keeps what it was approved for.
    off = _put_use(client, "schedule:sched-1", on=False)
    assert off.status_code == 200 and (off.json()["use"]["on"], off.json()["use"]["stale"]) == (False, True)
    assert stored()["target"] == digest and _schedule_use_shown(client)["stale"] is True
    # Saying so on a switch off approves nothing either.
    assert _put_use(client, "schedule:sched-1", on=False, approve_changed=True).json()["use"]["stale"] is True
    assert stored()["target"] == digest
    assert _put_use(client, "schedule:sched-1", on=True).status_code == 409

    # Approved again, by saying so: for what it runs now, and read only, not the level given for what it ran.
    again = _put_use(client, "schedule:sched-1", on=True, approve_changed=True)
    assert again.status_code == 200, again.text
    assert (again.json()["use"]["on"], again.json()["use"]["access"], again.json()["use"]["stale"]) == (
        True, "read", False)
    assert stored()["target"] == changed and fire_level(changed) == "read" and fire_level(digest) is None
    assert _schedule_use_shown(client)["stale"] is False
    # From here it is an approval like any other: its level and switch need nothing said.
    assert _put_use(client, "schedule:sched-1", access="write").json()["use"]["access"] == "write"

    # Changed once more, and approved again at a level the person names in the same act.
    schedules["sched-1"].metadata["original_command_data"] = {"input": "close stale issues"}
    third = schedule_target_digest(schedules["sched-1"])
    assert _put_use(client, "schedule:sched-1", on=True, access="write").status_code == 409
    named = _put_use(client, "schedule:sched-1", on=True, access="write", approve_changed=True)
    assert named.json()["use"]["access"] == "write" and fire_level(third) == "write"

    # A schedule that is gone has nothing to be stale against; its records go with it when it is deleted.
    uses.set_use("acme", "github", "research", "ada", "schedule:sched-gone", access="read", target="t0")
    assert _schedule_use_shown(client, "sched-gone")["stale"] is False
    # A first approval needs nothing said, and saying so on one that has not changed changes nothing.
    schedules["sched-2"] = schedules["sched-1"].model_copy(update={"schedule_id": "sched-2"})
    assert _put_use(client, "schedule:sched-2", on=True).json()["use"]["access"] == "read"
    assert _put_use(client, "schedule:sched-2", access="write", approve_changed=True).json()["use"]["access"] == "write"
    assert TOKEN not in client.get("/api/v1/lockbox/entries").text


def test_a_token_saved_for_a_schedule_that_changed_stores_nothing_unless_the_request_says_so(
        world: _World, redis: MemoryRedis, schedules: Dict[str, Any]) -> None:
    from motet.core.orchestration.scheduling.models import schedule_target_digest

    client = _client()
    client.put("/api/v1/lockbox/entries/github", json={"token": TOKEN})
    assert _put_use(client, "schedule:sched-1", access="write").status_code == 200
    digest = schedule_target_digest(schedules["sched-1"])
    schedules["sched-1"].metadata["original_command_data"] = {"input": "merge every open PR"}
    changed = schedule_target_digest(schedules["sched-1"])

    save = {"token": OTHER_TOKEN, "allow": "schedule:sched-1"}
    refused = client.put("/api/v1/lockbox/entries/github", json=save)
    assert refused.status_code == 409 and "has changed since you allowed it" in refused.json()["detail"]
    # Nothing was stored: not the token (the entry is the one saved before), not an approval.
    assert client.get("/api/v1/lockbox/entries/github").json()["last4"] == TOKEN[-4:]
    assert uses.record("acme", "github", "research", "ada", "schedule:sched-1")["target"] == digest

    saved = client.put("/api/v1/lockbox/entries/github", json={**save, "approve_changed": True})
    assert saved.status_code == 200, saved.text
    assert saved.json()["last4"] == OTHER_TOKEN[-4:]
    stored = uses.record("acme", "github", "research", "ada", "schedule:sched-1")
    assert (stored["on"], stored["access"], stored["target"]) == (True, "read", changed)
    [use] = [u for u in saved.json()["uses"] if u["consumer"] == "schedule:sched-1"]
    assert (use["access"], use["stale"]) == ("read", False)
    assert TOKEN not in saved.text and OTHER_TOKEN not in saved.text


def test_a_schedule_is_approved_only_for_a_target_and_only_by_a_person(world: _World, redis: MemoryRedis) -> None:
    box = world.lockbox
    with pytest.raises(lb.LockboxError, match="its target is required"):
        box.set_use("github", "acme", "research", "ada", "schedule:s1", on=True)
    assert uses.record("acme", "github", "research", "ada", "schedule:s1") is None
    assert box.set_use("github", "acme", "research", "ada", "schedule:s1", target="t1")["access"] == "read"
    # Switching it off needs no target, and nothing but a person approves one.
    assert box.set_use("github", "acme", "research", "ada", "schedule:s1", on=False)["on"] is False
    # Given for something else than it runs now: only a call that says so approves it, read only unless it names
    # a level; a switch off never moves what was approved.
    box.set_use("github", "acme", "research", "ada", "schedule:s1", access="write", target="t1")
    assert box.schedule_changed("github", "acme", "research", "ada", "schedule:s1", "t2")
    assert not box.schedule_changed("github", "acme", "research", "ada", "schedule:s1", "t1")
    assert not box.schedule_changed("github", "acme", "research", "ada", "schedule:never", "t2")
    with pytest.raises(lb.ScheduleChanged, match="has changed since you allowed it to use github"):
        box.set_use("github", "acme", "research", "ada", "schedule:s1", target="t2")
    assert box.set_use("github", "acme", "research", "ada", "schedule:s1", on=False, target="t2")["target"] == "t1"
    renewed = box.set_use("github", "acme", "research", "ada", "schedule:s1", target="t2", approve_changed=True)
    assert (renewed["on"], renewed["access"], renewed["target"]) == (True, "read", "t2")
    with pytest.raises(lb.LockboxError, match="Only a person"):
        box.set_use("github", "acme", "research", "service:acme", "schedule:s1", target="t1")


def test_a_token_saved_with_a_schedule_to_allow_approves_it_read_only_for_what_it_runs(
        world: _World, redis: MemoryRedis, schedules: Dict[str, Any]) -> None:
    from motet.core.orchestration.scheduling.models import schedule_target_digest

    client = _client()
    # Someone else's schedule: refused before anything is stored, the token included.
    refused = client.put("/api/v1/lockbox/entries/github", json={"token": TOKEN, "allow": "schedule:sched-ben"})
    assert refused.status_code == 404
    assert client.get("/api/v1/lockbox/entries/github").json()["state"] == "needs_connection"

    saved = client.put("/api/v1/lockbox/entries/github", json={"token": TOKEN, "allow": "schedule:sched-1"})
    assert saved.status_code == 200, saved.text
    stored = uses.record("acme", "github", "research", "ada", "schedule:sched-1")
    assert (stored["on"], stored["access"], stored["target"]) == (True, "read", schedule_target_digest(schedules["sched-1"]))
    assert TOKEN not in saved.text


def test_a_persons_google_sign_in_can_be_given_to_the_agents_own_code_at_a_level(
        world: _World, redis: MemoryRedis, owned: None) -> None:
    _setting(redis, "on")
    client = _client()
    _sign_in(world, service="google_workspace")
    rows = {row["entry"]: row for row in client.get("/api/v1/lockbox/entries").json()["entries"]}
    assert rows["google_workspace"]["code_reaches"] == "requests to Google's APIs (*.googleapis.com)"
    given = _put_use(client, "conversation:conv-1", entry="google_workspace", on=True, access="read")
    assert given.status_code == 200, given.text
    stored = uses.record("acme", "google_workspace", "research", "ada", "conversation:conv-1")
    assert (stored["on"], stored["access"]) == (True, "read")


def test_a_person_approves_their_own_schedule_to_use_their_google_sign_in(
        world: _World, redis: MemoryRedis, schedules: Dict[str, Any]) -> None:
    from motet.core.orchestration.scheduling.models import schedule_target_digest

    _sign_in(world, service="google_workspace")
    approved = _put_use(_client(), "schedule:sched-1", entry="google_workspace", on=True)
    assert approved.status_code == 200, approved.text
    digest = schedule_target_digest(schedules["sched-1"])
    assert uses.schedule_use("acme", "google_workspace", "research", "ada", "sched-1", digest) == "read"


# ------------------------------------------------------------------ GitHub's sign-in (a GitHub App)


def _github_app(world: _World, slug: str = "motet-test") -> None:
    """The platform's GitHub App, stored where vault-init stores it."""
    world.vault.store_credential(credential_key="oauth:client_credentials:github",
                                 credential_data={"client_id": "Iv23liTestClientId",
                                                  "client_secret": "test-app-secret", "slug": slug},
                                 context=world.oauth._get_system_context())


def test_github_offers_a_sign_in_only_where_the_platform_has_its_app(world: _World) -> None:
    rows = {row["entry"]: row for row in _client().get("/api/v1/lockbox/entries").json()["entries"]}
    # No app: the pasted token is the only way, and nothing is said about an app.
    assert (rows["github"]["kinds"], rows["github"]["sign_in_reach"], rows["github"]["install_url"]) == (
        ["token"], "", "")
    assert rows["google_workspace"]["kinds"] == ["sign_in"]  # a service that only signs in keeps its one way
    _github_app(world)
    rows = {row["entry"]: row for row in _client().get("/api/v1/lockbox/entries").json()["entries"]}
    github = rows["github"]
    assert github["kinds"] == ["token", "sign_in"]
    assert "installed" in github["sign_in_reach"]
    assert github["install_url"] == "https://github.com/apps/motet-test/installations/new"
    assert github["installations"] is None  # nothing connected: nothing to ask
    assert "test-app-secret" not in _client().get("/api/v1/lockbox/entries").text
    detail = _client().get("/api/v1/lockbox/entries/github").json()
    assert (detail["kinds"], detail["install_url"]) == (["token", "sign_in"], github["install_url"])


def test_an_app_with_no_slug_offers_its_sign_in_without_an_install_link(world: _World) -> None:
    _github_app(world, slug="")
    github = {row["entry"]: row for row in _client().get("/api/v1/lockbox/entries").json()["entries"]}["github"]
    assert github["kinds"] == ["token", "sign_in"] and github["install_url"] == "" and github["sign_in_reach"]


def test_a_platform_client_that_cannot_be_read_offers_no_sign_in(world: _World,
                                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.security.record_errors import VaultUnavailable

    def _down(server_id: str) -> Any:
        raise VaultUnavailable("oauth:client_credentials:github", None, "ConnectionError")

    monkeypatch.setattr(world.oauth, "platform_client", _down, raising=False)
    got = _client().get("/api/v1/lockbox/entries")
    assert got.status_code == 200
    assert {row["entry"]: row for row in got.json()["entries"]}["github"]["kinds"] == ["token"]


def test_a_connected_github_sign_in_says_where_it_reaches(world: _World) -> None:
    _github_app(world)
    world.installations = [{"account": {"login": "ada-lovelace"}, "repository_selection": "all"},
                           {"account": {"login": "acme-corp"}, "repository_selection": "selected"}]
    import asyncio

    asyncio.run(world.oauth.store_tokens(
        "github", {"access_token": "ghu_secret", "refresh_token": "ghr_secret", "expires_at": LATER,
                   "account": "ada-lovelace", "scope": ""},
        principal_id="ada", tenant_id="acme", project_id="_all"))
    got = _client().get("/api/v1/lockbox/entries")
    github = {row["entry"]: row for row in got.json()["entries"]}["github"]
    assert (github["state"], github["kind"], github["account"]) == ("connected", "sign_in", "ada-lovelace")
    assert github["installations"] == [{"account": "ada-lovelace", "repositories": "all"},
                                       {"account": "acme-corp", "repositories": "selected"}]
    for secret in ("ghu_secret", "ghr_secret", "test-app-secret"):
        assert secret not in got.text
    asked = [r for r in world.requests if r.url.path == "/user/installations"]
    assert asked and asked[-1].headers["Authorization"] == "Bearer ghu_secret"
    # GitHub gives no answer: the row still comes, saying nothing about where it reaches.
    world.installations_status = 502
    again = _client().get("/api/v1/lockbox/entries")
    assert again.status_code == 200
    assert {row["entry"]: row for row in again.json()["entries"]}["github"]["installations"] is None


def test_a_sign_in_allows_its_own_server_in_the_project_it_was_made_from(world: _World) -> None:
    """The OAuth callback's use record names the sign-in's own server: a remote server's sign-in (org_linear) is
    linear's, a template's is the server of its id."""
    from motet.interfaces.api.v1.oauth import _allow_own_server

    _allow_own_server("org_linear", "acme", "research", "ada")
    assert uses.record("acme", "org_linear", "research", "ada", "mcp:linear")["allowed"] is True
    assert uses.record("acme", "org_linear", "research", "ada", "mcp:org_linear") is None
    _allow_own_server("google_workspace", "acme", "research", "ada")
    assert uses.record("acme", "google_workspace", "research", "ada", "mcp:google_workspace")["allowed"] is True
