"""
Motet - The agent's lockbox tools

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-23

Description:
    ``core.lockbox_list``, ``core.lockbox_ask`` and ``core.lockbox_remove``
    read a person's Lockbox through ``Lockbox.describe`` and
    ``Lockbox.state``, for token entries and sign-ins alike. These tests
    run the three tools over a real ``Lockbox`` on an in-memory vault: the
    list names each entry with what it takes, its state, the account and a
    token's stored last four, what asks for it (installed servers and
    bundles, the askers the Lockbox API answers from), and never a value;
    connect answers the card
    for the entry's state (a token field for a service that takes a token,
    the sign-in for one that takes a sign-in, Allow, Reconnect) or says it
    is connected; remove deletes the entry the project uses. A call that
    runs as no person reads nothing, a vault that cannot be read is never
    "not connected", and a query that says lockbox, token or credential
    pins the three tools.

Dependencies:
    - motet.core.tools.builtin.lockbox_list / lockbox_ask / lockbox_remove: the tools under test
    - motet.core.security.lockbox / oauth_manager: the real lockbox over a stand-in vault
    - motet.core.commands.builtin.auth_handler: AUTH_CARD_FIELDS
    - httpx.MockTransport: the provider's check endpoint, answered in this process
    - tests.fixtures.memory_redis.MemoryRedis

Usage:
    pytest tests/unit/tools/test_lockbox_tools.py -q

Notes:
    - No test reaches a provider: the token check is answered by a mock
      transport and a sign-in's revoke is a stand-in.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional
from unittest.mock import AsyncMock

import httpx
import pytest

from motet.core.audit.events import audit_stream_key
from motet.core.commands.builtin.auth_handler import AUTH_CARD_FIELDS
from motet.core.security import connection_health as health
from motet.core.security import lockbox as lb
from motet.core.security import lockbox_templates as templates
from motet.core.security import lockbox_uses
from motet.core.security.lockbox_bundles import AskingBundle
from motet.core.security.oauth_manager import OAuthManager
from motet.core.security.record_errors import VaultUnavailable
from motet.core.tools.builtin import lockbox_ask, lockbox_list, lockbox_remove
from motet.core.types import Principal
from tests.fixtures.memory_redis import MemoryRedis

pytestmark = pytest.mark.unit

TENANT, PROJECT = "acme", "default"
TOKEN = "ghp_adaadaadaadaadaada4f2a"
ACCESS = "ya29.adas-access-token"
PROVIDERS = {"google_workspace": {"display_name": "Google Workspace", "scopes": ["email"], "provider": "google",
                                  "description": "Mail, calendar and files"}}
ASKING = {"github": [{"server_id": "github", "title": "GitHub"}],
          "google_workspace": [{"server_id": "google_workspace", "title": "Google Workspace"}]}
SKILLS = AskingBundle("gh-skills", version="v3", publisher="vendor", kind="skills", access="write",
                      hosts=("api.github.com",))
TOOLS = AskingBundle("crm-tools", version="v7", publisher="vendor", kind="tools", hosts=("api.github.com",))


class _Vault:
    """Rows by id, given only to the person who stored them; ``down`` makes every read an outage."""

    def __init__(self) -> None:
        self.rows: Dict[str, Dict[str, Any]] = {}
        self.owners: Dict[str, str] = {}
        self.reads: List[str] = []
        self.down = False

    def store_credential(self, *, credential_key: str, credential_data: Dict[str, Any], context: Any, **_kw: Any) -> bool:
        self.rows[credential_key] = dict(credential_data)
        self.owners[credential_key] = context.principal_id
        return True

    def get_credential(self, credential_key: str, context: Any, **_kw: Any) -> Optional[Dict[str, Any]]:
        self.reads.append(credential_key)
        if self.down:
            raise VaultUnavailable(credential_key, TENANT, "ConnectionError: valkey down")
        if self.owners.get(credential_key) != context.principal_id:
            return None
        return dict(self.rows[credential_key])

    def delete_credential(self, *, credential_key: str, context: Any, **_kw: Any) -> bool:
        self.owners.pop(credential_key, None)
        return self.rows.pop(credential_key, None) is not None


class _World:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.vault, self.redis = _Vault(), MemoryRedis()
        # The tenant's catalog is projected, as a provisioned tenant's is: its services are known.
        self.redis.set(f"{TENANT}:tenant:catalog_rev", "1")
        self.oauth = OAuthManager.__new__(OAuthManager)
        self.oauth.vault_client = self.vault  # type: ignore[assignment]
        self.lockbox = lb.Lockbox(
            vault=self.vault, oauth=self.oauth, redis=self.redis,
            transport=httpx.MockTransport(lambda request: httpx.Response(200, json={"login": "ada-lovelace"})))
        self.identity = SimpleNamespace(principal_id="ada", tenant_id=TENANT, project_id=PROJECT)
        self.asking = {entry: list(servers) for entry, servers in ASKING.items()}
        self.bundles: Dict[str, List[AskingBundle]] = {}
        # The package's ``registry`` attribute is the registry object; the module is patched by its own name.
        monkeypatch.setattr(sys.modules["motet.core.tools.registry"], "get_runtime_stack", lambda: object())
        monkeypatch.setattr("motet.core.workers.invoker_context.resolve_current_identity", lambda **_k: self.identity)
        monkeypatch.setattr("motet.core.security.vault_mcp_integration.person_entry_servers",
                            lambda tenant_id: self.asking)
        monkeypatch.setattr("motet.core.security.lockbox_bundles.bundles_asking",
                            lambda _client, tenant_id: self.bundles)
        monkeypatch.setattr("motet.core.security.lockbox.get_lockbox", lambda: self.lockbox)
        monkeypatch.setattr("motet.core.distributed.redis_manager.get_portal_redis_client",
                            lambda *a, **k: self.redis)
        monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", lambda *a, **k: self.redis)
        monkeypatch.setattr("motet.core.workers.events.global_bus.publish", lambda event: None)

    async def save_token(self, allow: bool = True) -> None:
        await self.lockbox.save_token("github", TENANT, "ada", TOKEN)
        if allow:
            self.lockbox.set_use("github", TENANT, PROJECT, "ada", "mcp:github")

    async def sign_in(self) -> None:
        await self.oauth.store_tokens("google_workspace", {
            "access_token": ACCESS, "refresh_token": "rt", "expires_at": "2999-01-01T00:00:00",
            "account": "ada@example.com"}, principal_id="ada", tenant_id=TENANT, project_id=PROJECT)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Any:
    templates.reload_templates(Path(__file__).resolve().parents[3] / "config" / "lockbox_templates.yaml")
    yield _World(monkeypatch)
    templates.reload_templates()


def _entry(out: Dict[str, Any], entry: str) -> Dict[str, Any]:
    return next(row for row in out["entries"] if row["entry"] == entry)


# ------------------------------------------------------------------- list


def test_an_empty_lockbox_lists_what_installed_servers_ask_for(world: _World) -> None:
    out = lockbox_list.run({})
    assert [(row["name"], row["takes"], row["state"]) for row in out["entries"]] == [
        ("GitHub", "a token or a sign-in", "needs_connection"), ("Google Workspace", "a sign-in", "needs_connection")]
    assert (out["total_count"], out["connected_count"], out["not_connected_count"]) == (2, 0, 2)
    assert "Not connected: GitHub, Google Workspace." in out["message"]
    assert "OAuth" not in out["message"]


@pytest.mark.asyncio
async def test_the_list_names_the_account_and_a_tokens_last_four_and_never_a_value(world: _World) -> None:
    """motet_dev 2026-11-13: with a valid GitHub token saved, core.lockbox_list answered "No OAuth services are
    configured." and the agent told the person an administrator had to set up OAuth."""
    await world.save_token()
    await world.sign_in()
    out = lockbox_list.run({})
    assert _entry(out, "github") == {
        "entry": "github", "name": "GitHub", "takes": "a token or a sign-in", "state": "connected", "kind": "token",
        "account": "ada-lovelace", "scope": "organization", "last4": "4f2a",
        "used_by": [{"server": "github", "name": "GitHub", "allowed": True}]}
    google = _entry(out, "google_workspace")
    assert (google["kind"], google["state"], google["account"]) == ("sign_in", "connected", "ada@example.com")
    assert "last4" not in google  # a sign-in has no characters to show
    assert google["used_by"] == [{"server": "google_workspace", "name": "Google Workspace", "allowed": True}]
    said = json.dumps(out)
    assert TOKEN not in said and ACCESS not in said and "refresh_token" not in said
    assert "GitHub (token ending 4f2a, as ada-lovelace)" in out["message"]
    assert "Google Workspace (sign-in, as ada@example.com)" in out["message"]
    assert world.redis.xrange(audit_stream_key(TENANT)) == []  # a list is not a use: no audit row


@pytest.mark.asyncio
async def test_the_list_says_what_is_not_yet_allowed_and_what_needs_reconnect(world: _World) -> None:
    await world.save_token(allow=False)
    out = lockbox_list.run({})
    assert _entry(out, "github")["used_by"] == [{"server": "github", "name": "GitHub", "allowed": False}]
    assert "not yet allowed in this project for: GitHub" in out["message"]
    health.mark_needs_reconnect(TENANT, "github", lb.ALL_PROJECTS, "ada", reason=health.REASON_CHECK_FAILED,
                                redis=world.redis)
    out = lockbox_list.run({})
    assert (_entry(out, "github")["state"], _entry(out, "github")["reconnect_reason"]) == (
        "needs_reconnect", "check_failed")
    assert out["needs_reconnect_count"] == 1 and "Needs reconnect: GitHub." in out["message"]


@pytest.mark.asyncio
async def test_a_service_nothing_asks_for_is_listed_only_when_the_person_has_it(world: _World) -> None:
    world.asking = {"google_workspace": ASKING["google_workspace"]}  # no installed server asks for GitHub
    assert [row["entry"] for row in lockbox_list.run({})["entries"]] == ["google_workspace"]
    await world.save_token()
    assert _entry(lockbox_list.run({}), "github")["used_by"] == []


def test_a_service_only_a_bundle_asks_for_is_listed_and_names_the_bundle(world: _World) -> None:
    world.asking, world.bundles = {}, {"github": [SKILLS]}
    out = lockbox_list.run({})
    assert [(row["entry"], row["state"]) for row in out["entries"]] == [("github", "needs_connection")]
    assert out["entries"][0]["used_by"] == [{"bundle": "gh-skills", "name": "gh-skills", "allowed": False}]
    assert "Not connected: GitHub." in out["message"]


@pytest.mark.asyncio
async def test_a_bundle_is_listed_after_the_servers_and_allowed_only_in_its_project(world: _World) -> None:
    world.bundles = {"github": [TOOLS]}
    await world.save_token()
    lockbox_uses.set_use(TENANT, "github", "elsewhere", "ada", "bundle:crm-tools", redis=world.redis)
    row = _entry(lockbox_list.run({}), "github")
    assert row["used_by"] == [{"server": "github", "name": "GitHub", "allowed": True},
                              {"bundle": "crm-tools", "name": "crm-tools", "allowed": False}]
    lockbox_uses.set_use(TENANT, "github", PROJECT, "ada", "bundle:crm-tools", redis=world.redis)
    assert _entry(lockbox_list.run({}), "github")["used_by"][1]["allowed"] is True


@pytest.mark.asyncio
async def test_a_skills_bundle_that_asks_for_more_than_was_answered_is_not_allowed(world: _World) -> None:
    world.asking, world.bundles = {}, {"github": [SKILLS]}  # the installed version declares write
    await world.save_token(allow=False)
    lockbox_uses.set_use(TENANT, "github", PROJECT, "ada", "bundle:gh-skills", access="read", asked="read",
                         redis=world.redis)
    out = lockbox_list.run({})
    assert _entry(out, "github")["used_by"] == [{"bundle": "gh-skills", "name": "gh-skills", "allowed": False}]
    assert "not yet allowed in this project for: gh-skills" in out["message"]
    # Held to read against a declared write, the person has answered: read is in force.
    lockbox_uses.set_use(TENANT, "github", PROJECT, "ada", "bundle:gh-skills", access="read", asked="write",
                         redis=world.redis)
    assert _entry(lockbox_list.run({}), "github")["used_by"][0]["allowed"] is True


def test_a_registry_that_cannot_be_read_fails_the_list_and_not_connect_or_remove(
        world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    def down(_client: Any, _tenant_id: str) -> Any:
        raise ConnectionError("valkey down")

    monkeypatch.setattr("motet.core.security.lockbox_bundles.bundles_asking", down)
    with pytest.raises(ConnectionError):  # never a list that quietly leaves the bundles' services out
        lockbox_list.run({})
    # Connect and remove resolve a name the model gave; they read no bundle.
    assert lockbox_ask.run({"service_id": "github"})["state"] == "needs_connection"
    assert "error" not in lockbox_remove.run({"service_id": "github"})


@pytest.mark.asyncio
@pytest.mark.parametrize("asking, bundles, held", [
    ({}, {"github": [SKILLS]}, False),
    ({}, {"github": [TOOLS, SKILLS]}, True),
    (ASKING, {"github": [TOOLS]}, True),
    ({"google_workspace": ASKING["google_workspace"]}, {}, True),
    ({}, {}, False),
    ({}, {"not_a_service": [SKILLS]}, False),
], ids=["only-a-bundle", "two-bundles-held", "servers-and-a-bundle", "held-nothing-asks", "nothing", "unknown-entry"])
async def test_the_tool_and_the_lockbox_api_list_the_same_services_and_askers(
        world: _World, asking: Dict[str, Any], bundles: Dict[str, List[AskingBundle]], held: bool) -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from motet.interfaces.api.shared.auth import get_current_principal
    from motet.interfaces.api.v1 import lockbox as lockbox_api

    world.asking, world.bundles = asking, bundles
    if held:
        await world.save_token(allow=False)
    app = FastAPI()
    app.include_router(lockbox_api.router)
    app.dependency_overrides[get_current_principal] = lambda: Principal(
        id="ada", roles=["user"], tenant_id=TENANT, project_id=PROJECT)
    rows = TestClient(app).get("/api/v1/lockbox/entries").json()["entries"]

    def named(use: Dict[str, Any]) -> str:
        return f"bundle:{use['bundle']}" if "bundle" in use else f"mcp:{use['server']}"

    screen = {row["entry"]: [asker["consumer"] for asker in row["asked_by"]] for row in rows if row["listed"]}
    agent = {row["entry"]: [named(use) for use in row["used_by"]] for row in lockbox_list.run({})["entries"]}
    assert agent == screen


def test_an_entry_that_could_not_be_read_is_unknown_never_not_connected(world: _World) -> None:
    world.vault.down = True
    out = lockbox_list.run({})
    assert {row["state"] for row in out["entries"]} == {"unknown"}
    assert "VaultUnavailable" in _entry(out, "google_workspace")["state_error"]
    assert out["unknown_count"] == 2 and out["not_connected_count"] == 0
    assert "Could not be checked right now" in out["message"] and "Not connected" not in out["message"]


def test_an_entry_that_is_there_and_does_not_open_needs_reconnect(world: _World,
                                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.security.record_errors import RecordUnreadable

    row = "lockbox:entry:github:acme:default:ada"

    def unreadable(credential_key: str, context: Any, **_kw: Any) -> Optional[Dict[str, Any]]:
        if credential_key == row:
            raise RecordUnreadable("vault", row, TENANT, "InvalidTag")
        return None

    monkeypatch.setattr(world.vault, "get_credential", unreadable)
    out = lockbox_list.run({})
    assert (_entry(out, "github")["state"], _entry(out, "github")["reconnect_reason"]) == (
        "needs_reconnect", "unreadable")
    assert _entry(out, "google_workspace")["state"] == "needs_connection"  # the others are still listed
    card = lockbox_ask.run({"service_id": "github"})
    assert (card["state"], card["action"], card["kind"]) == ("needs_reconnect", "reconnect", "token")
    kept = lockbox_remove.run({"service_id": "github"})
    assert kept["removed"] is False and "could not be read" in kept["error"]


# ---------------------------------------------------------------- connect


def test_connect_answers_the_token_card_for_a_service_that_takes_a_token(world: _World) -> None:
    """motet_dev 2026-11-13: core.lockbox_ask for github answered "Service 'github' is not configured for OAuth"."""
    out = lockbox_ask.run({"service_id": "github"})
    assert out["auth_required"] is True and "error" not in out
    assert (out["state"], out["kind"], out["action"], out["entry"], out["consumer"]) == (
        "needs_connection", "token", "connect", "github", "mcp:github")
    assert out["authorization_endpoint"] is None  # there is no sign-in to start
    assert out["entry_endpoint"] == "/api/v1/lockbox/entries/github"
    assert set(AUTH_CARD_FIELDS) - {"reason"} <= set(out)
    assert "token of your own" in out["message"] and "OAuth" not in out["message"]


def test_connect_keeps_the_sign_in_for_a_service_that_takes_one(world: _World) -> None:
    out = lockbox_ask.run({"service_id": "google_workspace"})
    assert (out["auth_required"], out["state"], out["kind"]) == (True, "needs_connection", "sign_in")
    assert out["authorization_endpoint"] == "/api/v1/oauth/google_workspace/initiate"
    # What the sign-in asks for and who it is with are the service's template's, not a server's.
    from motet.core.security.lockbox_services import sign_in

    assert out["required_scopes"] == sign_in("google_workspace", None).scopes and len(out["required_scopes"]) == 7
    assert out["provider"] == "google"
    assert out["message"] == "Sign in to Google Workspace to continue."


@pytest.mark.asyncio
async def test_connect_says_allow_reconnect_or_connected_for_the_entrys_state(world: _World) -> None:
    await world.save_token(allow=False)
    consent = lockbox_ask.run({"service_id": "github"})
    assert (consent["state"], consent["action"], consent["kind"]) == ("needs_consent", "allow", "token")
    assert consent["allow_endpoint"] == "/api/v1/lockbox/entries/github/uses/mcp:github"

    world.lockbox.set_use("github", TENANT, PROJECT, "ada", "mcp:github")
    connected = lockbox_ask.run({"service_id": "GitHub"})  # the title works as a name too
    assert connected == {
        "connected": True, "service_id": "github", "entry": "github", "display_name": "GitHub", "kind": "token",
        "account": "ada-lovelace", "last4": "4f2a",
        "message": "GitHub is connected in your Lockbox (token ending 4f2a, as ada-lovelace). Nothing more to do."}

    health.mark_needs_reconnect(TENANT, "github", lb.ALL_PROJECTS, "ada", reason=health.REASON_CHECK_FAILED,
                                redis=world.redis)
    dead = lockbox_ask.run({"service_id": "github"})
    assert (dead["state"], dead["action"], dead["reason"]) == ("needs_reconnect", "reconnect", "check_failed")
    assert "Paste a new one" in dead["message"]
    assert TOKEN not in json.dumps([consent, connected, dead])


def test_connect_raises_during_a_vault_outage_instead_of_asking_to_connect(world: _World) -> None:
    world.vault.down = True
    with pytest.raises(VaultUnavailable):
        lockbox_ask.run({"service_id": "google_workspace"})


def test_a_name_that_is_no_service_here_is_an_error_that_lists_what_is(world: _World) -> None:
    out = lockbox_ask.run({"service_id": "dropbox"})
    assert out["connected"] is False and "no service 'dropbox'" in out["error"]
    assert "github" in out["error"] and "OAuth" not in out["error"]
    assert lockbox_remove.run({"service_id": "dropbox"})["removed"] is False


# ----------------------------------------------------------------- remove


@pytest.mark.asyncio
async def test_remove_deletes_the_entry_the_project_uses(world: _World) -> None:
    await world.save_token()
    out = lockbox_remove.run({"service_id": "github"})
    assert (out["removed"], out["entry"], out["kind"], out["scope"]) == (True, "github", "token", "organization")
    assert "token ending 4f2a, as ada-lovelace; your entry for every project" in out["message"]
    assert not [key for key in world.vault.rows if key.startswith("lockbox:entry:github")]
    assert lockbox_uses.uses_of(TENANT, "github", "ada", redis=world.redis) == []  # asked again next time
    again = lockbox_remove.run({"service_id": "github"})
    assert again["removed"] is False and "nothing was removed" in again["message"]

    # A project's own entry is the one removed there; the one for every project stays.
    await world.save_token()
    await world.lockbox.save_token("github", TENANT, "ada", TOKEN, project=PROJECT)
    assert lockbox_remove.run({"service_id": "github"})["scope"] == "project"
    assert list(world.vault.rows) == ["lockbox:entry:github:acme:_all:ada"]


@pytest.mark.asyncio
async def test_removing_a_sign_in_revokes_it_as_the_lockbox_does(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    await world.sign_in()
    revoke = AsyncMock(return_value={"success": True})
    monkeypatch.setattr(world.oauth, "revoke_credentials", revoke)
    out = lockbox_remove.run({"service_id": "google_workspace"})
    assert out["removed"] is True and out["kind"] == "sign_in"
    assert revoke.await_args.args[:3] == ("google_workspace", "ada", TENANT)
    assert revoke.await_args.kwargs == {"revoke_at_provider": True}


# ------------------------------------------------------------- no person


@pytest.mark.parametrize("principal", ["service:nightly", "seat:worker_1", "system"])
def test_a_call_that_runs_as_no_person_reads_nothing(world: _World, principal: str) -> None:
    world.identity = SimpleNamespace(principal_id=principal, tenant_id=TENANT, project_id=PROJECT)
    for tool, params in ((lockbox_list, {}), (lockbox_ask, {"service_id": "github"}),
                         (lockbox_remove, {"service_id": "github"})):
        assert "Only a signed-in person has a Lockbox" in tool.run(params)["error"]
    assert world.vault.reads == []


# ---------------------------------------------------------------- finding


def test_lockbox_words_pin_the_three_tools() -> None:
    from motet.core.reasoning.react.loop_discovery import _OAUTH_PIN_KEYWORDS, _OAUTH_PIN_TOOLS

    assert {"lockbox", "token", "credential"} <= set(_OAUTH_PIN_KEYWORDS)
    assert set(_OAUTH_PIN_TOOLS) == {"core.lockbox_ask", "core.lockbox_remove", "core.lockbox_list"}


def test_the_descriptions_speak_of_the_lockbox_and_not_of_oauth_services() -> None:
    from motet.core.tools.registry import ToolRegistry

    registry = ToolRegistry()
    for module in (lockbox_list, lockbox_ask, lockbox_remove):
        module.register(registry)
    for name in ("core.lockbox_list", "core.lockbox_ask", "core.lockbox_remove"):
        text = registry.get(name).description
        assert "Lockbox" in text and "token" in text and "sign-in" in text
        assert "OAuth service" not in text and "OAuth provider" not in text


# ------------------------------------------------- the agent's own code asks


def _in_chat(world: _World, monkeypatch: pytest.MonkeyPatch, *, owned: bool = True, attached: str = "") -> None:
    """The call runs in Ada's conversation ``c1`` (her own unless said otherwise), with its project's setting set."""
    from motet.core.commands import context as context_mod
    from motet.core.execution import workspace_entries, workspace_exec

    monkeypatch.setattr(context_mod, "get_motet_context_optional", lambda: SimpleNamespace(
        conversation_id="c1", command_id="cmd-1", principal_id="ada", project_id=PROJECT, task_id="t1"))
    monkeypatch.setattr(workspace_exec, "_spawn_parent", lambda conversation_id, tenant_id: None)
    monkeypatch.setattr(workspace_exec, "_attached", lambda tenant_id, conversation_id, principal_id: attached)
    monkeypatch.setattr(workspace_entries, "_owns", lambda tenant, project, person, cid: owned)
    monkeypatch.setattr("motet.core.security.lockbox_uses._client", lambda redis=None: redis or world.redis)


def _allow_code(world: _World, value: str = "on") -> None:
    from motet.core.tenancy.agent_accounts import agent_accounts_key

    world.redis.hset(agent_accounts_key(TENANT), PROJECT, value)


def test_the_agents_code_asks_for_an_account_and_the_card_gives_this_chat_read_access(
        world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    _in_chat(world, monkeypatch)
    _allow_code(world)

    # No entry yet: a token field whose save also gives this chat's code the entry.
    out = lockbox_ask.run({"service_id": "github", "for_code": True})
    assert out["auth_required"] is True
    assert (out["state"], out["kind"], out["action"], out["entry"], out["consumer"]) == (
        "needs_connection", "token", "connect", "github", "conversation:c1")
    assert "the agent's code in this chat can use `gh` and `git` to github.com as you, read only" in out["message"]

    # The entry is there (the tools use it) and this chat's code was not given it: one button.
    asyncio.run(world.save_token())
    out = lockbox_ask.run({"service_id": "github", "for_code": True})
    assert (out["state"], out["action"], out["consumer"]) == ("needs_consent", "allow", "conversation:c1")
    assert "The agent's code in this chat could then use `gh` and `git` to github.com" in out["message"]
    assert TOKEN not in str(out) and "4f2a" not in str(out)

    # Given: nothing to ask, and the agent is told to run the command again.
    world.lockbox.set_use("github", TENANT, PROJECT, "ada", "conversation:c1", on=True, access="read")
    out = lockbox_ask.run({"service_id": "github", "for_code": True})
    assert out["connected"] is True and out["consumer"] == "conversation:c1"
    assert out["message"] == "In this chat, `gh` and `git` to github.com act as the user, read only. Run the command again."
    assert TOKEN not in str(out) and "ada-lovelace" not in str(out)


def test_a_chat_given_an_entry_that_is_gone_gets_the_card_and_not_connected(
        world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    _in_chat(world, monkeypatch)
    _allow_code(world)
    # The chat was given GitHub, and the person has no GitHub entry (now): the agent is not told to run it again.
    world.lockbox.set_use("github", TENANT, PROJECT, "ada", "conversation:c1", on=True, access="write")
    out = lockbox_ask.run({"service_id": "github", "for_code": True})
    assert out.get("connected") is not True and out["auth_required"] is True
    assert (out["state"], out["action"], out["consumer"]) == ("needs_connection", "connect", "conversation:c1")


def test_an_attached_workspace_is_asked_for_as_the_workspace(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    _in_chat(world, monkeypatch, attached="ws_9")
    _allow_code(world)
    asyncio.run(world.save_token())
    out = lockbox_ask.run({"service_id": "github", "for_code": True})
    assert (out["state"], out["consumer"]) == ("needs_consent", "workspace:ws_9")
    assert "The agent's code in this workspace could then use" in out["message"] and "this chat" not in out["message"]


def test_the_stored_text_sends_a_reloaded_chat_to_the_workspace_view(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.commands.builtin.auth_handler import auth_card_fields, auth_instruction

    _in_chat(world, monkeypatch)
    _allow_code(world)
    connect = auth_instruction(auth_card_fields(lockbox_ask.run({"service_id": "github", "for_code": True})))
    assert connect == ("Connect GitHub in your Lockbox by adding a token of your own, then give this chat's code "
                       "access in the Workspace view, under Credentials.")
    asyncio.run(world.save_token())
    allow = auth_instruction(auth_card_fields(lockbox_ask.run({"service_id": "github", "for_code": True})))
    assert allow == "To continue, give this chat's code access in the Workspace view, under Credentials."
    # A tool's own card keeps its words.
    tools = auth_instruction(auth_card_fields({"service_id": "github", "display_name": "GitHub", "kind": "token",
                                               "state": "needs_consent"}))
    assert tools == "Allow GitHub in this project to continue (your Lockbox, under Used by)."


def _narrow(world: _World, monkeypatch: pytest.MonkeyPatch, entry: str = "github", **switches: bool) -> None:
    """The organization's record of ``entry`` with ``switches`` on, as its projection holds it."""
    from motet.core.security import lockbox_services as reader

    monkeypatch.setattr(reader, "_redis", lambda: world.redis)
    world.redis.hset(reader.services_key(TENANT), entry, reader.OrganizationRecord(
        service_id=entry, narrowing=reader.Narrowing(**switches)).to_json())


def test_the_agents_code_is_told_plainly_when_the_organization_does_not_allow_it(
        world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.commands.builtin.auth_handler import auth_card_fields, auth_instruction

    _in_chat(world, monkeypatch)
    _allow_code(world)
    asyncio.run(world.save_token())
    world.lockbox.set_use("github", TENANT, PROJECT, "ada", "conversation:c1", on=True, access="read")
    _narrow(world, monkeypatch, not_for_agent_code=True)
    out = lockbox_ask.run({"service_id": "github", "for_code": True})
    assert out["auth_required"] is True and out.get("connected") is not True
    assert (out["state"], out["reason"], out["action"], out["consumer"]) == (
        "needs_consent", "organization_not_for_code", "", "conversation:c1")
    assert out["message"].startswith("Your organization doesn't let the agent's own code use GitHub.")
    assert auth_instruction(auth_card_fields(out)) == (
        "Your organization doesn't let the agent's own code use GitHub. An admin of your organization decides that.")


def test_a_service_the_organization_does_not_offer_is_not_one_to_add(world: _World,
                                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    _narrow(world, monkeypatch, not_offered=True)
    monkeypatch.setattr("motet.core.security.vault_mcp_integration.person_entry_servers", lambda tenant_id: {})
    asked: Dict[str, Any] = {}
    monkeypatch.setattr("motet.core.security.lockbox.entry_askers", lambda tenant_id: asked)
    out = lockbox_ask.run({"service_id": "github"})
    assert out["connected"] is False and "doesn't offer GitHub" in out["error"]
    assert "auth_required" not in out
    # A bundle the organization installed asks for it: the person may connect it for that bundle.
    asked["github"] = [{"consumer": "bundle:crm-tools", "bundle_id": "crm-tools", "bundle_type": "tools"}]
    assert lockbox_ask.run({"service_id": "github"})["auth_required"] is True


def test_a_chats_code_that_needs_google_asks_the_person_to_sign_in_first(
        world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    _in_chat(world, monkeypatch)
    _allow_code(world)
    out = lockbox_ask.run({"service_id": "google_workspace", "for_code": True})
    assert out["auth_required"] is True and out["entry"] == "google_workspace"
    assert "Sign in to Google Workspace first" in out["message"] and "Workspace view" in out["message"]


def test_the_agents_code_is_told_in_words_when_nothing_can_be_given(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    _in_chat(world, monkeypatch)
    asyncio.run(world.save_token())

    # The project's setting is off: no card, and the agent is told not to ask for a token.
    out = lockbox_ask.run({"service_id": "github", "for_code": True})
    assert out["connected"] is False and "auth_required" not in out
    assert "does not let its members give agents' own code their accounts" in out["error"]
    assert "do not ask them for a GitHub token" in out["error"]

    # A service no workspace can use is refused by name, whatever the setting.
    _allow_code(world)
    monkeypatch.setattr(templates.get_template("google_workspace"), "proxy", None)
    out = lockbox_ask.run({"service_id": "google_workspace", "for_code": True})
    assert out["connected"] is False and "auth_required" not in out
    assert "Code in a workspace cannot use Google Workspace" in out["error"] and "github" in out["error"]

    # A call with no conversation has no chat to give anything to.
    from motet.core.commands import context as context_mod

    monkeypatch.setattr(context_mod, "get_motet_context_optional", lambda: SimpleNamespace(
        conversation_id=None, command_id="cmd-1", principal_id="ada", project_id=PROJECT))
    out = lockbox_ask.run({"service_id": "github", "for_code": True})
    assert out["connected"] is False and "no conversation" in out["error"]


def test_a_chats_code_held_to_read_asks_for_write_and_only_the_cards_click_raises_it(
        world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.commands.builtin.auth_handler import auth_card_fields, auth_instruction

    _in_chat(world, monkeypatch)
    _allow_code(world)
    asyncio.run(world.save_token())
    world.lockbox.set_use("github", TENANT, PROJECT, "ada", "conversation:c1", on=True, access="read")

    # Read only, and a command needed to change something: the card that raises this chat's own use.
    out = lockbox_ask.run({"service_id": "github", "for_code": True, "access": "write"})
    assert out["auth_required"] is True
    assert (out["state"], out["action"], out["reason"], out["access"], out["consumer"]) == (
        "needs_consent", "allow", "access_level", "write", "conversation:c1")
    assert out["allow_endpoint"] == "/api/v1/lockbox/entries/github/uses/conversation:c1"
    # One line; the card's own "What this allows" says what an injected agent could do with it.
    assert "push, merge, comment or delete as you" in out["message"]
    assert "Your other chats stay read only." not in out["message"]
    assert TOKEN not in str(out) and "ada-lovelace" not in str(out)
    assert auth_instruction(auth_card_fields(out)) == (
        "To let the agent's code in this chat change things on GitHub as you, allow read and write on the prompt in "
        "this chat, or under Credentials in the Workspace view.")
    # Asking changed nothing: the use stays read until the person's own click writes it through the uses route.
    assert lockbox_uses.workspace_use(TENANT, "github", PROJECT, "ada", conversation_id="c1",
                                      redis=world.redis)["access"] == "read"

    # Asked without write, a use in force is answered as given, as before.
    assert lockbox_ask.run({"service_id": "github", "for_code": True})["connected"] is True

    # At write already: nothing to ask.
    world.lockbox.set_use("github", TENANT, PROJECT, "ada", "conversation:c1", on=True, access="write")
    out = lockbox_ask.run({"service_id": "github", "for_code": True, "access": "write"})
    assert out["connected"] is True and "read and write" in out["message"]


def test_a_chat_that_holds_an_entry_through_all_chats_is_raised_on_its_own(
        world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    _in_chat(world, monkeypatch)
    _allow_code(world)
    asyncio.run(world.save_token())
    world.lockbox.set_use("github", TENANT, PROJECT, "ada", "conversations", on=True, access="read")

    out = lockbox_ask.run({"service_id": "github", "for_code": True, "access": "write"})
    # The card writes this chat's own use, never the use for all chats, and says so.
    assert (out["reason"], out["access"], out["consumer"]) == ("access_level", "write", "conversation:c1")
    assert "Your other chats stay read only." in out["message"]


def test_an_attached_workspaces_code_is_raised_as_the_workspace(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    _in_chat(world, monkeypatch, attached="ws_9")
    _allow_code(world)
    asyncio.run(world.save_token())
    world.lockbox.set_use("github", TENANT, PROJECT, "ada", "workspace:ws_9", on=True, access="read")
    out = lockbox_ask.run({"service_id": "github", "for_code": True, "access": "write"})
    assert (out["consumer"], out["access"]) == ("workspace:ws_9", "write")
    assert "the agent's code in this workspace can push" in out["message"]


def test_a_scheduled_run_that_asks_for_write_is_answered_in_words(
        world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.execution import workspace_entries

    _in_chat(world, monkeypatch)
    _allow_code(world)
    asyncio.run(world.save_token())
    world.lockbox.set_use("github", TENANT, PROJECT, "ada", "conversation:c1", on=True, access="read")
    monkeypatch.setattr(workspace_entries, "in_a_fire", lambda: True)
    out = lockbox_ask.run({"service_id": "github", "for_code": True, "access": "write"})
    assert out["connected"] is False and "auth_required" not in out
    assert "scheduled run" in out["error"] and "Do not ask for a token" in out["error"]


def test_a_chat_not_given_the_entry_is_asked_read_only_first_even_for_write(
        world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    _in_chat(world, monkeypatch)
    _allow_code(world)
    asyncio.run(world.save_token())
    out = lockbox_ask.run({"service_id": "github", "for_code": True, "access": "write"})
    # A chat's grant starts read only: the first card gives read, and a refused write asks again.
    assert (out["state"], out["action"], out.get("access"), out.get("reason", "")) == (
        "needs_consent", "allow", "", "")


def test_the_connect_tool_tells_the_agent_to_ask_this_way_and_never_for_a_token() -> None:
    from motet.core.tools.registry import ToolRegistry

    registry = ToolRegistry()
    lockbox_ask.register(registry)
    description = registry.get("core.lockbox_ask").description
    assert "for_code=true" in description and "Never ask the user to paste a token into the chat" in description
    assert "for_code" in lockbox_ask.Params.model_json_schema()["properties"]
    assert 'access="write"' in description and "access_level" in description
    assert lockbox_ask.Params.model_json_schema()["properties"]["access"]["enum"] == ["read", "write"]


def _schedules(monkeypatch: pytest.MonkeyPatch, listed: list) -> list:
    """What the platform lists for the caller; each ask is recorded as ``(schedule_id, tenant, project, person,
    own)``."""
    from motet.core.workers import platform_request

    asked: list = []

    def ask_platform(command: Any, data: Any, *, tenant_id: str, project_id: str, principal_id: str) -> dict:
        asked.append((data.schedule_id, tenant_id, project_id, principal_id, data.own))
        return {"schedules": [row for row in listed if row["schedule_id"] == data.schedule_id]}

    monkeypatch.setattr(platform_request, "ask_platform", ask_platform)
    return asked


def test_the_agent_asks_for_one_of_the_persons_schedules_and_the_card_names_it(
        world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    """A schedule's runs use no account until its person allows that schedule; the agent asks with the card."""
    _in_chat(world, monkeypatch)
    listed = [{"schedule_id": "sched-1", "name": "PR digest", "target": "t1"}]
    asked = _schedules(monkeypatch, listed)
    ask = {"service_id": "github", "for_schedule": "sched-1"}

    # No entry yet: a token field whose save also allows the schedule.
    out = lockbox_ask.run(ask)
    # The platform is asked for the caller's own, by the rule the approval route holds it to.
    assert asked == [("sched-1", TENANT, PROJECT, "ada", True)]
    assert out["auth_required"] is True
    assert (out["state"], out["kind"], out["action"], out["entry"], out["consumer"]) == (
        "needs_connection", "token", "connect", "github", "schedule:sched-1")
    assert out["allow_endpoint"] == "/api/v1/lockbox/entries/github/uses/schedule:sched-1"
    assert 'your schedule "PR digest" can use `gh` and `git` to github.com as you in its runs' in out["message"]

    # The entry is there and the schedule was not allowed: one question, and what it means with nobody watching.
    asyncio.run(world.save_token())
    out = lockbox_ask.run(ask)
    assert (out["state"], out["action"], out["consumer"]) == ("needs_consent", "allow", "schedule:sched-1")
    assert 'Your schedule "PR digest" needs it' in out["message"] and "with nobody watching" in out["message"]
    assert "reason" not in out and TOKEN not in str(out) and "4f2a" not in str(out)

    # Allowed for what it runs: nothing to ask.
    world.lockbox.set_use("github", TENANT, PROJECT, "ada", "schedule:sched-1", on=True, target="t1")
    out = lockbox_ask.run(ask)
    assert out["connected"] is True and out["consumer"] == "schedule:sched-1"
    assert out["message"] == ('The user allowed schedule "PR digest" to use `gh` and `git` to github.com as them in '
                              "its runs, read only. Nothing more to do.")

    # What it runs changed since: the person is asked again, and the card says why.
    listed[0]["target"] = "t2"
    out = lockbox_ask.run(ask)
    assert (out["state"], out["action"], out["reason"]) == ("needs_consent", "allow", "schedule_changed")
    assert 'Your schedule "PR digest" changed since you allowed it' in out["message"]

    # Switched off: asked for as one never allowed.
    listed[0]["target"] = "t1"
    world.lockbox.set_use("github", TENANT, PROJECT, "ada", "schedule:sched-1", on=False)
    out = lockbox_ask.run(ask)
    assert out["state"] == "needs_consent" and "reason" not in out

    # Changed, and the entry stopped working too: the card that takes a new token still says the schedule
    # changed, since a token saved from it allows the schedule for what it runs now.
    listed[0]["target"] = "t2"
    health.mark_needs_reconnect(TENANT, "github", lb.ALL_PROJECTS, "ada", reason=health.REASON_CHECK_FAILED,
                                redis=world.redis)
    out = lockbox_ask.run(ask)
    assert (out["state"], out["action"], out["kind"], out["reason"]) == (
        "needs_reconnect", "reconnect", "token", "schedule_changed")
    assert out["message"].startswith('Your schedule "PR digest" changed since you allowed it. Your GitHub token '
                                     "stopped working. Paste a new one")
    assert TOKEN not in str(out)


def test_a_schedule_that_needs_google_asks_for_the_sign_in_and_then_for_that_schedule(
        world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    _in_chat(world, monkeypatch)
    _schedules(monkeypatch, [{"schedule_id": "sched-1", "name": "Inbox digest", "target": "t1"}])
    ask = {"service_id": "google_workspace", "for_schedule": "sched-1"}
    out = lockbox_ask.run(ask)
    assert (out["auth_required"], out["state"], out["kind"]) == (True, "needs_connection", "sign_in")
    assert "Sign in to Google Workspace first" in out["message"]
    asyncio.run(world.sign_in())
    out = lockbox_ask.run(ask)
    assert (out["auth_required"], out["state"], out["consumer"]) == (True, "needs_consent", "schedule:sched-1")
    assert "requests to Google's APIs (*.googleapis.com) would act as you in its runs" in out["message"]


def test_a_schedule_that_is_not_the_persons_or_an_entry_no_workspace_uses_is_answered_in_words(
        world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    _in_chat(world, monkeypatch)
    _schedules(monkeypatch, [{"schedule_id": "sched-1", "name": None, "target": "t1"}])
    asyncio.run(world.save_token())

    out = lockbox_ask.run({"service_id": "github", "for_schedule": "sched-ben"})
    assert out["connected"] is False and "auth_required" not in out
    assert "There is no schedule sched-ben of the user's in this project" in out["error"]

    monkeypatch.setattr(templates.get_template("google_workspace"), "proxy", None)
    out = lockbox_ask.run({"service_id": "google_workspace", "for_schedule": "sched-1"})
    assert out["connected"] is False and "auth_required" not in out
    assert "Code in a scheduled run cannot use Google Workspace" in out["error"]

    # A schedule with no name is called by its id; a platform that cannot be asked is an error to retry.
    out = lockbox_ask.run({"service_id": "github", "for_schedule": "sched-1"})
    assert "Your schedule sched-1 needs it" in out["message"]
    from motet.core.workers import platform_request

    def away(*_a: Any, **_k: Any) -> dict:
        raise TimeoutError("the platform did not answer")

    monkeypatch.setattr(platform_request, "ask_platform", away)
    out = lockbox_ask.run({"service_id": "github", "for_schedule": "sched-1"})
    assert out["connected"] is False and "could not be read" in out["error"]


def test_a_schedule_with_no_creator_raises_no_card_and_the_creators_own_does(
        world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    """The card and the approval route decide whose schedule it is with one rule: its creator's."""
    from motet.core.commands.distributed import ScheduleType
    from motet.core.orchestration.scheduling.models import ScheduleMetadata
    from motet.core.orchestration.scheduling.requests import list_schedules_for
    from motet.core.workers import platform_request

    def made(schedule_id: str, created_by: Any) -> ScheduleMetadata:
        return ScheduleMetadata(schedule_id=schedule_id, command_id=f"cmd-{schedule_id}",
                                command_type="core.agent_turn", schedule_type=ScheduleType.RECURRING,
                                tenant_id=TENANT, project_id=PROJECT, created_by=created_by, made_by=created_by or "",
                                metadata={"original_command_data": {"input": "list my PRs"}})

    stored = {"sched-1": made("sched-1", "ada"), "sched-nobody": made("sched-nobody", None)}

    class _Manager:
        def get_schedule(self, schedule_id: str, tenant_id: Any = None) -> Any:
            return stored.get(schedule_id)

    def ask_platform(command: Any, data: Any, *, tenant_id: str, project_id: str, principal_id: str) -> dict:
        # What the platform's core.schedule_list answers, with the request's own flag.
        return list_schedules_for(_Manager(), tenant_id=tenant_id, project_id=project_id, principal_id=principal_id,
                                  schedule_id=data.schedule_id, include_metadata=data.include_metadata, own=data.own)

    monkeypatch.setattr(platform_request, "ask_platform", ask_platform)
    _in_chat(world, monkeypatch)
    asyncio.run(world.save_token())
    out = lockbox_ask.run({"service_id": "github", "for_schedule": "sched-nobody"})
    assert out["connected"] is False and "auth_required" not in out
    assert "There is no schedule sched-nobody of the user's in this project" in out["error"]
    out = lockbox_ask.run({"service_id": "github", "for_schedule": "sched-1"})
    assert (out["auth_required"], out["consumer"]) == (True, "schedule:sched-1")


def test_the_stored_text_of_a_schedules_request_says_where_it_is_allowed() -> None:
    from motet.core.commands.builtin.auth_handler import auth_card_fields, auth_instruction

    said = auth_instruction(auth_card_fields({"service_id": "github", "display_name": "GitHub", "kind": "token",
                                              "state": "needs_consent", "consumer": "schedule:sched-1"}))
    assert said == ("To let this schedule's runs use GitHub as you, allow it on the prompt in this chat, or in your "
                    "Lockbox under Used by.")


def test_a_new_schedule_tells_the_agent_when_its_runs_will_lack_an_account_the_chat_has(
        world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.execution import workspace_exec
    from motet.core.tools.builtin import schedule_command

    def chat(entries: tuple) -> None:
        monkeypatch.setattr(workspace_exec, "resolve_workspace", lambda *_a, **_k: SimpleNamespace(entries=entries))

    chat((("github", "read"),))
    out = schedule_command.accounts_waiting("sched-1", TENANT, "c1", "ada")
    assert out["accounts_wait"] == ["github"]
    assert "`gh` and `git` to github.com act as nobody there until the user allows this schedule" in out["accounts_note"]
    assert "core__lockbox_ask (service_id 'github', for_schedule 'sched-1')" in out["accounts_note"]
    assert "say nothing about it" in out["accounts_note"]

    chat(())  # a chat whose code was given nothing: nothing to say
    assert schedule_command.accounts_waiting("sched-1", TENANT, "c1", "ada") == {}
    # A schedule made outside a chat, or as nobody.
    chat((("github", "read"),))
    assert schedule_command.accounts_waiting("sched-1", TENANT, "", "ada") == {}
    assert schedule_command.accounts_waiting("sched-1", TENANT, "c1", None) == {}

    def refused(*_a: Any, **_k: Any) -> Any:
        raise workspace_exec.WorkspaceRefused("cannot tell which of your accounts this workspace may use")

    monkeypatch.setattr(workspace_exec, "resolve_workspace", refused)
    assert schedule_command.accounts_waiting("sched-1", TENANT, "c1", "ada") == {}  # the schedule is made either way


def _scheduled_turn(world: _World, monkeypatch: pytest.MonkeyPatch, *, state: Dict[str, Any],
                    skill_mode: str = "allowlist") -> List[Any]:
    """An agent ``core.reviewer`` whose one skill's bundle names the ``github`` entry; ``state`` is what the Lockbox
    answers for the bundle's use. Returns what the turn's skills were built for."""
    from motet_sdk.exec_config import EntryCredential, UpstreamCredential

    from motet.core import agents
    from motet.core.bundles import exec_approval
    from motet.core.execution import workspace_entries
    from motet.core.security.lockbox import EntryState
    from motet.core.security.lockbox_services import proxy_parts
    from motet.core.skills import turn_skills

    built: List[Any] = []
    agent = SimpleNamespace(skill_ids=["gh.triage"], skill_mode=skill_mode)
    monkeypatch.setattr(agents, "resolve_agent_id", lambda raw: raw or "core.default")
    monkeypatch.setattr(agents, "get_agent_registry", lambda: SimpleNamespace(
        get=lambda name: agent if name == "core.reviewer" else None))

    def build(skill_ids: Any, *, discovery_mode: bool, tenant_id: str, project_id: str) -> Any:
        built.append((list(skill_ids), discovery_mode, tenant_id, project_id))
        return SimpleNamespace(skills=(SimpleNamespace(bundle_id="gh-skills", name="triage"),
                                       SimpleNamespace(bundle_id="", name="a-server-skill")))

    monkeypatch.setattr(turn_skills, "build_turn_skills", build)
    credentials = (
        EntryCredential(name="gh_account", entry="github", part=proxy_parts(None)["github"], access="read"),
        UpstreamCredential.from_dict({"name": "deepl", "host": "api.deepl.com", "header": "Authorization"}),
    )
    monkeypatch.setattr(exec_approval, "skill_credentials", lambda tenant, skill: credentials)
    monkeypatch.setattr(workspace_entries, "_identity", lambda: ("ada", PROJECT, None))

    async def _state(entry: str, tenant: str, project: str, principal: str, consumer: str) -> Any:
        assert (entry, tenant, project, principal, consumer) == ("github", TENANT, PROJECT, "ada", "bundle:gh-skills")
        return EntryState(**state)

    monkeypatch.setattr(world.lockbox, "state", _state)
    return built


def test_a_scheduled_turn_names_the_accounts_its_skills_act_with_once_the_person_allowed_the_bundle(
        world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.execution import workspace_exec
    from motet.core.tools.builtin import schedule_command

    built = _scheduled_turn(world, monkeypatch, state={"state": "connected", "kind": "token", "access": "read"})
    turn = {"agent_id": "core.reviewer", "messages": []}
    assert schedule_command.turn_skill_entries("core.agent_turn", turn, None, TENANT, PROJECT) == ["github"]
    assert built == [(["gh.triage"], False, TENANT, PROJECT)]
    # The schedule's context names the agent when the turn does not; the turn's own name wins.
    assert schedule_command.turn_skill_entries(
        "core.agent_turn", {"messages": []}, {"agent_id": "core.reviewer"}, TENANT, PROJECT) == ["github"]
    assert schedule_command.turn_skill_entries(
        "core.agent_turn", {"agent_id": "core.other"}, {"agent_id": "core.reviewer"}, TENANT, PROJECT) == []
    # Only an agent turn has skills.
    assert schedule_command.turn_skill_entries("core.tool_execution", turn, None, TENANT, PROJECT) == []

    # The note is the chat's, in the same words, for a chat whose own code holds nothing.
    monkeypatch.setattr(workspace_exec, "resolve_workspace", lambda *_a, **_k: SimpleNamespace(entries=()))
    out = schedule_command._accounts_hint("sched-1", TENANT, "c1", "ada", command_type="core.agent_turn",
                                          command_data=turn, identity=SimpleNamespace(project_id=PROJECT))
    assert out["accounts_wait"] == ["github"]
    assert "act as nobody there until the user allows this schedule" in out["accounts_note"]
    assert "core__lockbox_ask (service_id 'github', for_schedule 'sched-1')" in out["accounts_note"]
    # An account the chat's code holds as well is named once.
    monkeypatch.setattr(workspace_exec, "resolve_workspace",
                        lambda *_a, **_k: SimpleNamespace(entries=(("github", "read"),)))
    assert schedule_command.accounts_waiting("sched-1", TENANT, "c1", "ada", skill_entries=["github"])[
        "accounts_wait"] == ["github"]


@pytest.mark.parametrize("state", [
    {"state": "needs_consent", "kind": "token"},
    {"state": "needs_connection"},
    {"state": "needs_reconnect", "kind": "token", "reason": "check_failed"},
    {"state": "not_a_person"},
])
def test_a_skill_the_person_cannot_use_now_adds_no_account_to_a_schedules_hint(
        state: Dict[str, Any], world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.tools.builtin import schedule_command

    _scheduled_turn(world, monkeypatch, state=state, skill_mode="discovery")
    assert schedule_command.turn_skill_entries(
        "core.agent_turn", {"agent_id": "core.reviewer"}, None, TENANT, PROJECT) == []


def test_a_skill_whose_sign_in_lacks_a_scope_it_needs_adds_no_account_to_a_schedules_hint(
        world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    """The person allowed the bundle, but approving the schedule would not make the skill work: the hint stays out."""
    from motet.core.bundles import exec_approval
    from motet.core.execution import workspace_entries, workspace_exec
    from motet.core.tools.builtin import schedule_command

    _scheduled_turn(world, monkeypatch, state={"state": "needs_scopes", "kind": "sign_in", "reason": "scopes_missing",
                                               "missing_scopes": ("repo",)})
    turn = {"agent_id": "core.reviewer", "messages": []}
    assert schedule_command.turn_skill_entries("core.agent_turn", turn, None, TENANT, PROJECT) == []
    monkeypatch.setattr(workspace_exec, "resolve_workspace", lambda *_a, **_k: SimpleNamespace(entries=()))
    assert schedule_command._accounts_hint("sched-1", TENANT, "c1", "ada", command_type="core.agent_turn",
                                           command_data=turn, identity=SimpleNamespace(project_id=PROJECT)) == {}
    # The state the hint reads is the one the skill's activation reads, with the scopes it lacks.
    credentials = exec_approval.skill_credentials(TENANT, None)
    found = workspace_entries.skill_entry_states(TENANT, "gh-skills", credentials)["gh_account"]
    assert (found.state, found.missing_scopes) == ("needs_scopes", ("repo",))


def test_a_state_that_cannot_be_asked_adds_no_account_to_a_schedules_hint(
        world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.tools.builtin import schedule_command

    _scheduled_turn(world, monkeypatch, state={"state": "connected"})

    async def _down(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("the vault cannot be read")

    monkeypatch.setattr(world.lockbox, "state", _down)
    assert schedule_command.turn_skill_entries(
        "core.agent_turn", {"agent_id": "core.reviewer"}, None, TENANT, PROJECT) == []


def test_a_chat_whose_accounts_cannot_be_read_still_names_the_accounts_of_its_skills(
        monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.execution import workspace_exec
    from motet.core.tools.builtin import schedule_command

    def refused(*_a: Any, **_k: Any) -> Any:
        raise workspace_exec.WorkspaceRefused("cannot tell which of your accounts this workspace may use")

    monkeypatch.setattr(workspace_exec, "resolve_workspace", refused)
    out = schedule_command.accounts_waiting("sched-1", TENANT, "c1", "ada", skill_entries=["github", "not-a-service"])
    assert out["accounts_wait"] == ["github"]  # an entry with no proxy part cannot be asked for a schedule


def test_skills_that_cannot_be_read_leave_the_chats_own_accounts_in_the_hint(
        monkeypatch: pytest.MonkeyPatch) -> None:
    from structlog.testing import capture_logs

    from motet.core.execution import workspace_exec
    from motet.core.tools.builtin import schedule_command

    def down(*_a: Any, **_k: Any) -> Any:
        raise ConnectionError("valkey is not reachable")

    monkeypatch.setattr(schedule_command, "turn_skill_entries", down)
    monkeypatch.setattr(workspace_exec, "resolve_workspace",
                        lambda *_a, **_k: SimpleNamespace(entries=(("github", "read"),)))
    with capture_logs() as logs:
        out = schedule_command._accounts_hint("sched-1", TENANT, "c1", "ada", command_type="core.agent_turn",
                                              identity=SimpleNamespace(project_id=PROJECT))
    assert out["accounts_wait"] == ["github"]
    assert [(row["event"], row["error_type"]) for row in logs] == [
        ("schedule_skill_accounts_not_read", "ConnectionError")]


def test_a_schedule_that_was_made_is_never_reported_as_failed_because_its_account_hint_could_not_be_read(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """An outage right after the schedule is stored: the agent must not be told it failed, or it makes another."""
    from structlog.testing import capture_logs

    from motet.core.tools.builtin import schedule_command

    def down(*_a: Any, **_k: Any) -> Any:
        raise ConnectionError("valkey is not reachable")

    monkeypatch.setattr(schedule_command, "accounts_waiting", down)
    with capture_logs() as logs:
        assert schedule_command._accounts_hint("sched-1", TENANT, "c1", "ada") == {}
    assert [(row["event"], row["schedule_id"], row["error_type"]) for row in logs] == [
        ("schedule_accounts_not_read", "sched-1", "ConnectionError")]
    # The hint is read after the schedule's own try block has closed, so nothing it raises reaches that handler.
    import inspect

    source = inspect.getsource(schedule_command.run)
    assert source.index("failed to schedule command") < source.index("_accounts_hint(")


# ------------------------------------------------------------------ a skill asks for the person's account

def _skill(world: _World, monkeypatch: pytest.MonkeyPatch, *, access: str = "read", names_entry: bool = True,
           states: Any = ()) -> List[Any]:
    """The turn holds the skill ``gh.triage`` of the installed skills bundle ``gh-skills``, whose credential names
    the ``github`` entry; ``states`` are what the Lockbox answers for the bundle's use, in order."""
    from motet.core.commands import context as context_mod
    from motet.core.security import lockbox_bundles
    from motet.core.security.lockbox import EntryState
    from motet.core.skills import turn_skills

    monkeypatch.setattr(context_mod, "get_motet_context_optional", lambda: SimpleNamespace(
        conversation_id="c1", command_id="cmd-1", principal_id="ada", project_id=PROJECT, task_id="t1"))

    class _Turn:
        def resolve(self, skill_id: str) -> Any:
            if skill_id != "gh.triage":
                raise turn_skills.SkillRefused(f"'{skill_id}' is not one of this turn's skills")
            return SimpleNamespace(skill_id="gh.triage", bundle_id="gh-skills", name="triage")

    monkeypatch.setattr(turn_skills, "turn_skills_for", lambda motet: _Turn())
    bundle = (lockbox_bundles.AskingBundle("gh-skills", version="1.2.0", publisher="acme", kind="skills",
                                            hosts=("api.github.com", "github.com"), access=access)
              if names_entry else
              lockbox_bundles.AskingBundle("gh-skills", version="1.2.0", publisher="acme", kind="skills",
                                            refusal="the installed version of gh-skills names no credential for "
                                                    "the entry github (credentials in config/exec.yaml)"))
    monkeypatch.setattr(lockbox_bundles, "asking_bundle", lambda redis, tenant, bundle_id, entry: bundle)
    answers = [EntryState(**state) for state in states]
    asked: List[Any] = []

    async def _state(entry: str, tenant: str, project: str, principal: str, consumer: str) -> Any:
        asked.append((entry, tenant, project, principal, consumer))
        return answers.pop(0)

    monkeypatch.setattr(world.lockbox, "state", _state)
    return asked


def test_a_skill_asks_for_the_persons_account_and_the_card_says_what_allowing_its_bundle_means(
        world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    ask = {"service_id": "github", "for_skill": "gh.triage"}
    asked = _skill(world, monkeypatch, access="write", states=[
        {"state": "needs_connection"}, {"state": "needs_consent", "kind": "token"},
        {"state": "needs_consent", "kind": "token", "reason": "bundle_asks_more"},
        {"state": "needs_reconnect", "kind": "token", "reason": "check_failed"},
        {"state": "connected", "kind": "token", "access": "read"}])

    # No entry yet: a token field whose save also allows the bundle.
    out = lockbox_ask.run(ask)
    assert asked == [("github", TENANT, PROJECT, "ada", "bundle:gh-skills")]  # asked as the bundle, never a server
    assert out["auth_required"] is True
    assert (out["state"], out["kind"], out["action"], out["consumer"]) == (
        "needs_connection", "token", "connect", "bundle:gh-skills")
    # What the card needs to say what allowing a skills bundle means.
    assert (out["bundle_type"], out["publisher"], out["hosts"], out["access"]) == (
        "skills", "acme", ["api.github.com", "github.com"], "write")
    assert out["allow_endpoint"] == "/api/v1/lockbox/entries/github/uses/bundle:gh-skills"
    assert "gh-skills's skills can use it as you, read and write" in out["message"]

    # The entry is there and the bundle was not allowed: Allow.
    out = lockbox_ask.run(ask)
    assert (out["state"], out["action"], out["bundle_type"]) == ("needs_consent", "allow", "skills")
    assert out["message"].startswith("gh-skills's skills would act as you at GitHub, read and write.")
    assert "reason" not in out

    # Its installed version now declares more than the person allowed: asked again, and the card says why.
    out = lockbox_ask.run(ask)
    assert (out["state"], out["reason"]) == ("needs_consent", "bundle_asks_more")
    assert "now ask to act as you at GitHub, read and write: more than you allowed" in out["message"]

    # The entry stopped working: reconnect it, and the bundle may use the new one.
    out = lockbox_ask.run(ask)
    assert (out["state"], out["action"]) == ("needs_reconnect", "reconnect")
    assert out["message"].startswith("Your GitHub token stopped working. Paste a new one")

    # Allowed: nothing to ask, and the level is the one in force, not the one the bundle declares.
    out = lockbox_ask.run(ask)
    assert out["connected"] is True and out["consumer"] == "bundle:gh-skills"
    assert out["message"] == ("The user allowed gh-skills's skills to use GitHub as them, read only. Nothing more "
                              "to do: run the skill's command again.")
    assert TOKEN not in str(out)


DRIVE = "https://www.googleapis.com/auth/drive"
CHAT = "https://www.googleapis.com/auth/chat.spaces"


def _lacking(*missing: str, reason: str = "scopes_missing") -> Dict[str, Any]:
    return {"state": "needs_scopes", "kind": "sign_in", "reason": reason, "missing_scopes": missing}


def test_a_skill_that_lacks_a_scope_asks_for_exactly_what_the_sign_in_offers(
        world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    ask = {"service_id": "google_workspace", "for_skill": "gh.triage"}
    _skill(world, monkeypatch, states=[_lacking(DRIVE), _lacking(CHAT), _lacking(DRIVE, CHAT),
                                       _lacking(DRIVE, reason="scopes_not_recorded")])

    # On the service's list: Reconnect, for that scope alone.
    out = lockbox_ask.run(ask)
    assert out["auth_required"] is True
    assert (out["state"], out["action"], out["kind"], out["reason"]) == (
        "needs_scopes", "reconnect", "sign_in", "scopes_missing")
    assert (out["required_scopes"], out["missing_scopes"], out["scopes_not_offered"]) == ([DRIVE], [DRIVE], [])
    assert out["authorization_endpoint"] == ("/api/v1/oauth/google_workspace/initiate?add_scopes="
                                             "https%3A%2F%2Fwww.googleapis.com%2Fauth%2Fdrive")
    assert out["message"] == (f"gh-skills's skills need {DRIVE} from Google Workspace, and your sign-in does not "
                              "hold that. Reconnect to grant it.")
    assert (out["consumer"], out["bundle_type"]) == ("bundle:gh-skills", "skills")

    # Off the list: nothing to press, and the card says the sign-in does not offer it.
    out = lockbox_ask.run(ask)
    assert (out["state"], out["action"], out["required_scopes"], out["scopes_not_offered"]) == (
        "needs_scopes", "", [], [CHAT])
    assert out["message"] == (f"gh-skills's skills need {CHAT}, which the Google Workspace sign-in does not offer, "
                              "so reconnecting cannot add it and they cannot run without it.")

    # Some of each: Reconnect asks only for what the list has, and the card names the other.
    out = lockbox_ask.run(ask)
    assert (out["action"], out["required_scopes"], out["missing_scopes"], out["scopes_not_offered"]) == (
        "reconnect", [DRIVE], [DRIVE, CHAT], [CHAT])
    assert CHAT not in out["authorization_endpoint"] and f"They also need {CHAT}, which" in out["message"]

    # A sign-in that records no scopes says so.
    out = lockbox_ask.run(ask)
    assert (out["action"], out["reason"]) == ("reconnect", "scopes_not_recorded")
    assert out["message"].startswith("Your Google Workspace sign-in does not record what it was granted")
    assert TOKEN not in str(out)


def test_a_token_entry_that_is_asked_for_scopes_says_a_token_has_none(
        world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    _skill(world, monkeypatch, states=[{"state": "needs_scopes", "kind": "token", "reason": "scopes_not_recorded",
                                        "missing_scopes": ("repo",)}])
    out = lockbox_ask.run({"service_id": "github", "for_skill": "gh.triage"})
    assert (out["action"], out["kind"], out["required_scopes"]) == ("", "token", [])
    assert out["message"] == ("gh-skills's skills need repo from GitHub, and a GitHub token has no scopes, so they "
                              "cannot use it. Their publisher has to change that.")


def test_activation_names_the_scopes_a_skill_lacks_and_reads_no_value(
        world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    from motet_sdk.exec_config import NetworkPolicy, credentials_from_list, declared_credentials

    from motet.core.bundles.exec_approval import network_view
    from motet.core.execution import workspace_entries
    from motet.core.security.lockbox_services import proxy_parts
    from motet.core.tools.builtin import activate_skill

    (declared,) = declared_credentials({"credentials": [
        {"name": "google", "entry": "google_workspace", "from": "person", "scopes_needed": [DRIVE, CHAT]}]},
        parts=proxy_parts(None))
    credentials = credentials_from_list([declared.as_dict()])
    rec = SimpleNamespace(skill_id="gh.triage", bundle_id="gh-skills", name="triage")
    _skill(world, monkeypatch, states=[_lacking(DRIVE, CHAT)])
    monkeypatch.setattr(workspace_entries, "_identity", lambda: ("ada", PROJECT, None))

    network = network_view(NetworkPolicy("hosts", credentials[0].hosts), credentials)
    note = activate_skill._accounts(TENANT, rec, credentials, network)["accounts_note"]
    [row] = network["credentials"]
    assert (row["state"], row["missing_scopes"], row["scopes_not_offered"]) == ("needs_scopes", [DRIVE, CHAT], [CHAT])
    assert f"google_workspace (needs scopes: {DRIVE}, {CHAT})" in note and 'for_skill set to "gh.triage"' in note
    assert f"The service's sign-in does not offer {CHAT}, so reconnecting cannot add that" in note
    assert TOKEN not in note


def test_a_skill_that_is_not_the_turns_or_whose_bundle_names_no_such_entry_is_answered_in_words(
        world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    asked = _skill(world, monkeypatch, states=[{"state": "not_a_person", "reason": "a service principal"}])
    out = lockbox_ask.run({"service_id": "github", "for_skill": "other.skill"})
    assert out["connected"] is False and "No skill other.skill to ask for" in out["error"] and asked == []
    # A run that is no person's has no Lockbox to ask.
    out = lockbox_ask.run({"service_id": "github", "for_skill": "gh.triage"})
    assert out["connected"] is False and "does not run as one" in out["error"] and "auth_required" not in out
    # The bundle's installed version names no credential for the entry: nothing to allow, and no card.
    asked = _skill(world, monkeypatch, names_entry=False)
    out = lockbox_ask.run({"service_id": "github", "for_skill": "gh.triage"})
    assert out["connected"] is False and "auth_required" not in out and asked == []
    assert "The skill gh.triage does not use GitHub as the user" in out["error"]
    assert "names no credential for the entry github" in out["error"] and "Do not ask the user for a token" in out["error"]


def test_activation_says_which_of_a_skills_accounts_are_ready_and_tells_the_agent_how_to_ask(
        world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    from motet_sdk.exec_config import UpstreamCredential, credentials_from_list, declared_credentials

    from motet.core.bundles.exec_approval import network_view
    from motet.core.execution import workspace_entries
    from motet.core.security.lockbox_services import proxy_parts
    from motet.core.tools.builtin import activate_skill
    from motet_sdk.exec_config import NetworkPolicy

    (declared,) = declared_credentials(
        {"credentials": [{"name": "github", "entry": "github", "from": "person", "access": "read"}]},
        parts=proxy_parts(None))
    (named,) = credentials_from_list([declared.as_dict()])
    credentials = (UpstreamCredential(name="deepl", host="api.deepl.com", header="Authorization", scheme="Bearer"),
                   named)
    rec = SimpleNamespace(skill_id="gh.triage", bundle_id="gh-skills", name="triage")
    asked = _skill(world, monkeypatch, states=[
        {"state": "needs_consent"}, {"state": "connected", "access": "read"}])
    monkeypatch.setattr(workspace_entries, "_identity", lambda: ("ada", PROJECT, None))

    def view() -> Dict[str, Any]:
        return network_view(NetworkPolicy("hosts", ("api.deepl.com", *named.hosts)), credentials)

    # Not allowed yet: the credential says so, and the note tells the agent to ask with the connect tool.
    network = view()
    accounts = activate_skill._accounts(TENANT, rec, credentials, network)
    rows = {row["name"]: row for row in network["credentials"]}
    assert rows["github"]["state"] == "needs_consent" and "state" not in rows["deepl"]  # a bundle's secret has none
    assert asked == [("github", TENANT, PROJECT, "ada", "bundle:gh-skills")]
    note = accounts["accounts_note"]
    assert "github (needs consent)" in note and 'for_skill set to "gh.triage"' in note
    assert "Do not ask the user for a token" in note and "core" in note and TOKEN not in note
    # Ready: marked, and nothing to tell.
    network = view()
    assert activate_skill._accounts(TENANT, rec, credentials, network) == {}
    assert {row["name"]: row.get("state") for row in network["credentials"]} == {"deepl": None, "github": "ready"}
    # A run that is no person's says so and names no tool to call.
    monkeypatch.setattr(workspace_entries, "_identity", lambda: ("", PROJECT, None))
    network = view()
    note = activate_skill._accounts(TENANT, rec, credentials, network)["accounts_note"]
    assert "this run is no person's" in note and "for_skill" not in note
    # A state that cannot be asked is unknown, and the skill is still activated with no note.
    monkeypatch.setattr(workspace_entries, "_identity", lambda: ("ada", PROJECT, None))

    async def _down(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("the vault cannot be read")

    monkeypatch.setattr(world.lockbox, "state", _down)
    network = view()
    assert activate_skill._accounts(TENANT, rec, credentials, network) == {}
    assert {row["name"]: row.get("state") for row in network["credentials"]}["github"] == "unknown"


def test_no_card_offers_read_and_write_for_a_service_the_organization_holds_to_read(
        world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    _in_chat(world, monkeypatch)
    _allow_code(world)
    asyncio.run(world.save_token())
    world.lockbox.set_use("github", TENANT, PROJECT, "ada", "conversation:c1", on=True, access="read")
    _narrow(world, monkeypatch, read_only=True)
    out = lockbox_ask.run({"service_id": "github", "for_code": True, "access": "write"})
    assert out["connected"] is False and "auth_required" not in out
    assert out["error"].startswith("Your organization holds GitHub to read only")
