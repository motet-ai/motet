"""
Motet - MCP sign-in prompt in a seat

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-21

Description:
    An MCP call to a server that acts as each caller (an ``oauth2`` server
    such as Google Workspace, or a server whose ``auth`` names a lockbox
    entry with ``from: person``, such as GitHub) is answered with
    ``auth_required`` and a state when the caller's entry cannot be used,
    and Chat Explorer shows its card from it: Connect, Allow or Reconnect.
    Agent turns run in worker seats, which read their tenant's installed
    servers (``{T}:mcp:installed``) and never the platform's server
    definitions, and learn the entry's state from the lockbox, never a
    token. These tests run each check as a seat would: the pre-call check
    (``_check_mcp_service_auth``) for every state, for a sign-in and for a
    token; the reply check (``_check_mcp_result_for_auth_error``), which
    marks an entry whose credential a reply says is dead and lets a reply
    about a missing permission stand; and the answer after a call the
    manager would not build an instance for.

Dependencies:
    - motet.core.commands.builtin.tool: the prompt's helpers
    - motet.core.security.lockbox / connection_health: the state and the reconnect index
    - motet.core.bundles.bundle_registry / mcp_installs: publishing, installing and the installs projection
    - tests.fixtures.memory_redis: the store

Usage:
    pytest tests/unit/core/mcp/test_mcp_auth_prompt.py -q
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Iterator, Any, Dict

import pytest

from motet.core.bundles import bundle_registry as registry
from motet.core.bundles import mcp_installs
from motet.core.commands.builtin import tool as tool_mod
from motet.core.security import connection_health
from motet.core.security.lockbox import EntryState
from tests.fixtures.memory_redis import MemoryRedis

pytestmark = pytest.mark.unit

PINNED = "localhost:5050/motet-mcp-google-workspace@sha256:" + "ab" * 32
AUTH = {
    "type": "oauth2",
    "provider": "google",
    "display_name": "Google Workspace (Acme)",
    "scopes": ["https://www.googleapis.com/auth/drive"],
    "auth_url": "https://accounts.google.com/o/oauth2/v2/auth",
    "env_var": "GOOGLE_OAUTH_TOKEN",
}
SERVER = {"transport": "stdio", "exec_image": PINNED, "command": "workspace-mcp", "visibility": "user", "auth": AUTH}
TOOLS = [{"name": "list_docs_in_folder", "description": "List docs", "inputSchema": {"type": "object"}}]


GITHUB_AUTH = {"type": "api_key", "entry": "github", "from": "person", "env_var": "GITHUB_PERSONAL_ACCESS_TOKEN",
               "display_name": "GitHub"}


class _Lockbox:
    """What the lockbox answers about the caller's entry: a state per server, and nothing secret."""

    def __init__(self) -> None:
        self.states: Dict[str, EntryState] = {}
        self.asked: list = []

    def state_of(self, service_id: str, entry: str, motet: Any) -> EntryState:
        self.asked.append((service_id, entry, motet.tenant_id, motet.project_id, motet.principal_id))
        return self.states.get(service_id, EntryState(state="needs_connection"))


@pytest.fixture
def seat(monkeypatch: pytest.MonkeyPatch) -> Iterator[MemoryRedis]:
    """A seat of ``acme`` that installed google_workspace: it reads the installs and never the platform's definitions."""
    store = MemoryRedis()
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", lambda *a, **k: store)
    mcp_installs._cache.clear()
    catalog = {"type": "mcp", "namespace": "google_workspace", "server": dict(SERVER),
               "server_tools": {"tools": TOOLS, "version": f"v1:sha256:{'ab' * 32}:2"}}
    registry.publish_package(store, owner="platform", name="google_workspace", bundle_version="v1",
                             artifact_bytes=None, catalog=catalog, mode=registry.MODE_HOT, available_to=["acme"])
    registry.install_package(store, tenant_id="acme", publisher="platform", name="google_workspace",
                             bundle_version="v1")
    mcp_installs.publish_installed(store, "acme")
    mcp_installs._cache.clear()

    def _never() -> None:
        raise AssertionError("a seat read the platform's server definitions")

    monkeypatch.setattr(mcp_installs, "server_definitions", _never)
    monkeypatch.setattr("motet.core.distributed.plane_router.resolves_tenants", lambda: False)
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_portal_redis_client", lambda *a, **k: store)
    yield store
    mcp_installs._cache.clear()  # what this seat installed is not the next test's


@pytest.fixture
def lockbox(seat: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> _Lockbox:
    found = _Lockbox()
    monkeypatch.setattr(tool_mod, "_person_entry_state", found.state_of)
    evicted: list = []
    monkeypatch.setattr("motet.core.security.lockbox.get_lockbox", lambda: SimpleNamespace(
        vault=SimpleNamespace(evict_credential=lambda key: evicted.append(key) or 0)))
    found.evicted = evicted  # type: ignore[attr-defined]
    return found


def _install_github(store: MemoryRedis) -> None:
    server = {"transport": "stdio", "exec_image": PINNED, "command": "/server/github-mcp-server",
              "visibility": "user", "auth": dict(GITHUB_AUTH)}
    catalog = {"type": "mcp", "namespace": "github", "server": server,
               "server_tools": {"tools": TOOLS, "version": f"v1:sha256:{'cd' * 32}:1"}}
    registry.publish_package(store, owner="platform", name="github", bundle_version="v1", artifact_bytes=None,
                             catalog=catalog, mode=registry.MODE_HOT, available_to=["acme"])
    registry.install_package(store, tenant_id="acme", publisher="platform", name="github", bundle_version="v1")
    mcp_installs.publish_installed(store, "acme")
    mcp_installs._cache.clear()


def _motet(tenant_id: str = "acme") -> SimpleNamespace:
    return SimpleNamespace(tenant_id=tenant_id, principal_id="user_1", project_id="default", task_id="t1",
                           conversation_id="c1")


def test_a_seat_asks_the_user_to_connect_before_the_call(lockbox: _Lockbox) -> None:
    result = tool_mod._check_mcp_service_auth("google_workspace", _motet())
    assert result is not None and result["auth_required"] is True
    assert result["service_id"] == "google_workspace" and result["provider"] == "google"
    assert result["display_name"] == "Google Workspace"  # the service's title, not the server's own name
    assert result["message"] == "Google Workspace requires authorization to continue."
    assert result["authorization_endpoint"] == "/api/v1/oauth/google_workspace/initiate"
    # What the sign-in asks for is its entry's Lockbox template's, not the server's.
    from motet.core.security.lockbox_services import sign_in

    assert result["required_scopes"] == sign_in("google_workspace", None).scopes and result["executed"] is False
    assert (result["state"], result["action"], result["entry"], result["kind"]) == (
        "needs_connection", "connect", "google_workspace", "sign_in")
    # The seat asked the lockbox about the caller, for this server, in the call's project.
    assert lockbox.asked == [("google_workspace", "google_workspace", "acme", "default", "user_1")]


@pytest.mark.parametrize("state, action, says", [
    ("needs_consent", "allow", "Allow this tool to use it in this project"),
    ("needs_reconnect", "reconnect", "needs reconnecting"),
    ("not_a_person", "", "this call runs as no person"),
])
def test_the_prompt_covers_every_state(lockbox: _Lockbox, state: str, action: str, says: str) -> None:
    lockbox.states["google_workspace"] = EntryState(state=state, kind="sign_in", scope="organization",
                                                    segment="_all", reason="expired")
    result = tool_mod._check_mcp_service_auth("google_workspace", _motet())
    assert result is not None and result["auth_required"] is True
    assert (result["state"], result["action"], result["reason"]) == (state, action, "expired")
    assert says in result["message"]
    assert result["allow_endpoint"] == "/api/v1/lockbox/entries/google_workspace/uses/mcp:google_workspace"


def test_a_server_that_asks_for_each_persons_token_prompts_for_one(lockbox: _Lockbox, seat: MemoryRedis) -> None:
    _install_github(seat)
    result = tool_mod._check_mcp_service_auth("github", _motet())
    assert result is not None and result["auth_required"] is True
    assert (result["state"], result["action"], result["entry"], result["kind"], result["consumer"]) == (
        "needs_connection", "connect", "github", "token", "mcp:github")
    assert result["authorization_endpoint"] is None  # there is no sign-in to start
    assert result["entry_endpoint"] == "/api/v1/lockbox/entries/github"
    assert "token of your own" in result["message"] and "Connect it from this prompt" in result["message"]
    assert "motet lockbox" not in result["message"]  # the card takes the token; no command to run
    lockbox.states["github"] = EntryState(state="connected", kind="token", scope="organization", segment="_all")
    assert tool_mod._check_mcp_service_auth("github", _motet()) is None
    # A second person in the same project is asked about themselves, and gets the card.
    del lockbox.states["github"]
    other = SimpleNamespace(tenant_id="acme", principal_id="user_2", project_id="default", task_id="t2",
                            conversation_id="c2")
    assert tool_mod._check_mcp_service_auth("github", other)["state"] == "needs_connection"
    assert lockbox.asked[-1] == ("github", "github", "acme", "default", "user_2")


def test_a_seat_turns_a_dead_credential_in_the_reply_into_a_reconnect_prompt_and_marks_the_entry(
        lockbox: _Lockbox, seat: MemoryRedis) -> None:
    lockbox.states["google_workspace"] = EntryState(state="connected", kind="sign_in", scope="project",
                                                    segment="default")
    reply = {"isError": True, "content": [{"type": "text", "text": "Token has been expired or revoked."}]}
    result = tool_mod._check_mcp_result_for_auth_error(reply, "google_workspace", _motet())
    assert result is not None and result["auth_required"] is True
    assert result["display_name"] == "Google Workspace"
    assert (result["state"], result["action"]) == ("needs_reconnect", "reconnect")
    assert result["original_error"] == "Token has been expired or revoked."
    assert [(e["server_id"], e["project_id"], e["principal_id"], e["reason"])
            for e in connection_health.needs_reconnect("acme", redis=seat)] == [
        ("google_workspace", "default", "user_1", "validation_failed")]
    # This seat's kept state for both of the entry's rows is dropped twice: to ask afresh whether the
    # entry is still the one the call was sent with, and again once it is marked.
    assert len(lockbox.evicted) == 4


def test_a_reply_about_reach_is_not_a_dead_token(lockbox: _Lockbox, seat: MemoryRedis) -> None:
    _install_github(seat)
    lockbox.states["github"] = EntryState(state="connected", kind="token", scope="organization", segment="_all")
    denied = {"isError": True, "content": [{"type": "text", "text": "403 permission denied for this repository"}]}
    assert tool_mod._check_mcp_result_for_auth_error(denied, "github", _motet()) is None  # the reply stands
    assert connection_health.needs_reconnect("acme", redis=seat) == []
    dead = {"isError": True, "content": [{"type": "text", "text": "401 Unauthorized: Bad credentials"}]}
    result = tool_mod._check_mcp_result_for_auth_error(dead, "github", _motet())
    assert result is not None and (result["state"], result["kind"]) == ("needs_reconnect", "token")
    assert [(e["server_id"], e["project_id"], e["reason"]) for e in connection_health.needs_reconnect(
        "acme", redis=seat)] == [("github", "_all", "validation_failed")]  # the entry for every project


def test_the_check_before_a_call_answers_the_revision_the_call_then_names(lockbox: _Lockbox,
                                                                         seat: MemoryRedis) -> None:
    _install_github(seat)
    lockbox.states["github"] = EntryState(state="connected", kind="token", scope="organization", segment="_all",
                                          revision="rev-b")
    assert tool_mod._entry_for_call("github", _motet()) == (None, "rev-b")
    lockbox.states["github"] = EntryState(state="needs_consent", kind="token", revision="rev-b")
    answer, revision = tool_mod._entry_for_call("github", _motet())
    assert answer is not None and answer["state"] == "needs_consent" and revision == ""  # nothing is sent
    assert tool_mod._entry_for_call("weather", _motet()) == (None, "")  # a server that acts as no person


def test_a_refused_reply_never_marks_an_entry_that_has_since_changed(lockbox: _Lockbox, seat: MemoryRedis) -> None:
    """dev-ovh 2026-11-14: an instance built from a deleted token answered 401 and the worker marked the
    person's new, valid entry. A reply is about the entry the call was sent with; when that is no longer the
    entry, nothing is marked and the caller is not told to reconnect."""
    _install_github(seat)
    dead = {"isError": True, "content": [{"type": "text", "text": "401 Unauthorized: Bad credentials"}]}
    lockbox.states["github"] = EntryState(state="connected", kind="token", scope="organization", segment="_all",
                                          revision="rev-b")

    result = tool_mod._check_mcp_result_for_auth_error(dead, "github", _motet(), entry_revision="rev-a")
    assert connection_health.needs_reconnect("acme", redis=seat) == []  # the current entry is not marked
    assert result is not None and "auth_required" not in result and result["executed"] is True
    text = result["result"]["content"][0]["text"]
    assert result["result"]["isError"] is True and "changed while this call ran" in text and "Call the tool again" in text
    assert len(lockbox.evicted) == 2  # asked afresh, not from what this seat kept

    # The same reply for the entry the call was sent with is the entry's own death: marked, Reconnect.
    result = tool_mod._check_mcp_result_for_auth_error(dead, "github", _motet(), entry_revision="rev-b")
    assert result is not None and (result["state"], result["action"]) == ("needs_reconnect", "reconnect")
    assert [(e["server_id"], e["project_id"]) for e in connection_health.needs_reconnect("acme", redis=seat)] == [
        ("github", "_all")]


def test_a_call_the_manager_would_not_build_is_answered_with_the_state(lockbox: _Lockbox) -> None:
    assert tool_mod._auth_required_after_failure("google_workspace", _motet())["state"] == "needs_connection"
    assert len(lockbox.evicted) == 2  # asked afresh
    lockbox.states["google_workspace"] = EntryState(state="connected")
    assert tool_mod._auth_required_after_failure("google_workspace", _motet()) is None
    assert tool_mod._auth_required_after_failure("google_workspace", _motet("globex")) is None  # not installed


def test_the_prompt_names_the_installed_server_else_its_id(seat: MemoryRedis) -> None:
    from motet.core.security.vault_mcp_integration import get_service_auth_config

    installed = get_service_auth_config("google_workspace", "acme")
    assert tool_mod._service_display_name("google_workspace", installed) == "Google Workspace (Acme)"  # no entry
    assert tool_mod._service_display_name("google_workspace", {"type": "oauth2"}) == "Google Workspace"
    assert tool_mod._service_display_name("my-server", None) == "My Server"


def test_the_prompt_names_the_service_by_its_definitions_title_over_the_servers_display_name() -> None:
    """A server that names an entry is named by that service's definition, as the Lockbox and the card name it."""
    named = {"type": "api_key", "entry": "github", "display_name": "Our GitHub bot"}
    assert tool_mod._service_display_name("gh-server", named, "github") == "GitHub"
    assert tool_mod._service_display_name("gh-server", named, "no_such_service") == "Our GitHub bot"


def test_a_tenant_that_did_not_install_the_server_gets_no_prompt(lockbox: _Lockbox) -> None:
    """Another tenant's seat reads only its own installs; the call then answers that the server is not installed."""
    assert tool_mod._check_mcp_service_auth("google_workspace", _motet("globex")) is None
    reply = {"isError": True, "content": [{"type": "text", "text": "Authentication error occurred"}]}
    assert tool_mod._check_mcp_result_for_auth_error(reply, "google_workspace", _motet("globex")) is None


def test_a_connected_user_is_not_prompted(lockbox: _Lockbox) -> None:
    lockbox.states["google_workspace"] = EntryState(state="connected", kind="sign_in", scope="organization",
                                                    segment="_all")
    assert tool_mod._check_mcp_service_auth("google_workspace", _motet()) is None


def test_a_remote_servers_401_marks_the_entry_and_any_other_error_stays_the_calls_failure(
        lockbox: _Lockbox, seat: MemoryRedis) -> None:
    from motet.core.mcp.client import MCPToolError

    _install_github(seat)
    lockbox.states["github"] = EntryState(state="connected", kind="token", scope="organization", segment="_all")
    for other in (MCPToolError("MCP tool error: {'code': -32000, 'message': 'the server answered 500 Server Error'}"),
                  MCPToolError("MCP tool error: {'code': -32000, 'message': 'permission denied for this repo'}"),
                  TimeoutError("the server answered 401 Unauthorized")):
        assert tool_mod._dead_credential_in_error(other, "github", _motet()) is None
    assert connection_health.needs_reconnect("acme", redis=seat) == []
    dead = MCPToolError("MCP tool error: {'code': -32000, 'message': 'the server answered 401 Unauthorized'}")
    result = tool_mod._dead_credential_in_error(dead, "github", _motet())
    assert result is not None and (result["auth_required"], result["state"]) == (True, "needs_reconnect")
    assert [(e["server_id"], e["reason"]) for e in connection_health.needs_reconnect("acme", redis=seat)] == [
        ("github", "validation_failed")]
