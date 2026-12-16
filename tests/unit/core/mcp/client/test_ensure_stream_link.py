"""
Motet - MCP stream link: a worker's ensure and spawn of the seat that serves a server

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-16

Description:
    ``ensure_stream_link`` is what a worker's tool call does before it
    sends a request to an MCP server: ask the platform for the
    seat, hold the link, and send the installed version's ``spawn``. A
    call on a kept link lists the server again, off the call, once after
    the server said its tools changed.

Dependencies:
    - pytest
    - motet.core.mcp.stream_link_client

Usage:
    pytest tests/unit/core/mcp/client/test_ensure_stream_link.py -q

Notes:
    - The platform's ensure, the installed entry and the ``spawn`` exchange
      are stand-ins; the link's end-to-end behaviour is in
      tests/unit/seat/test_mcp_stream_link.py.
"""

from __future__ import annotations

from typing import Any, Dict, List

import pytest

from motet.core.mcp import stream_link_client
from motet.core.mcp.stream_link import forget_link_key, held_link_key
from motet.core.mcp.stream_link_client import StreamLinkError, ensure_stream_link, forget_stream_link

SEAT = "mcp_0a1b2c3d4e"
ENTRY = {
    "config": {"command": "mcp-weather", "args": ["--fast"], "env": {"REGION": "us", "API": "${LINK_TEST_API}"},
               "visibility": "tenant", "lifecycle_duration": "permanent", "exec_image": "weather@sha256:abc",
               "bundle_publisher": "operator", "bundle_version": "1.2.0"},
    "tools": [{"name": "forecast", "description": "Forecast", "inputSchema": {"type": "object"}}],
}


@pytest.fixture
def platform(monkeypatch: pytest.MonkeyPatch):
    """The platform's ensure and the seat's answer to ``spawn``, recorded."""
    seen: Dict[str, List[Any]] = {"ensures": [], "spawns": []}
    entry = {"value": ENTRY}

    def _dispatch(factory: Any, data: Any, *, tenant_id: str, timeout_seconds: int, identity: Any = None) -> Dict[str, Any]:
        seen["ensures"].append(data)
        return {"seat_id": SEAT, "generation": 1, "link": {"host": "seat", "port": 7788, "secret": "seat-secret"},
                "wake_seconds": 0.5}

    def _spawn(self: Any, spawn: Any, *, timeout_seconds: int = 240) -> Dict[str, Any]:
        seen["spawns"].append(spawn)
        return {"ready": True, "already": False, "pid": 7, "revision": spawn.revision}

    monkeypatch.setattr("motet.core.bundles.mcp_installs.installed_mcp_service",
                        lambda tenant, service: entry["value"] if service == "weather" else None)
    monkeypatch.setattr("motet.core.execution.workspace_seat_client.WorkspaceSeatBroker._dispatch",
                        staticmethod(_dispatch))
    monkeypatch.setattr(stream_link_client.StreamLink, "spawn", _spawn)
    # Whether the seat's state stream still names the life a kept link was spawned in.
    seen["open"] = [True]
    monkeypatch.setattr(stream_link_client.StreamLink, "is_open", lambda self: seen["open"][-1])
    monkeypatch.setenv("LINK_TEST_API", "from-the-worker")
    seen["entry"] = entry  # type: ignore[assignment]
    yield seen
    forget_stream_link("acme", "weather:acme")
    forget_link_key(SEAT)


def test_the_first_call_ensures_the_seat_and_spawns_the_installed_version(platform) -> None:
    link = ensure_stream_link(service_id="weather", instance_key="weather:acme", tenant_id="acme")

    assert link.routing_prefix == SEAT and held_link_key(SEAT) is not None
    assert link.request_stream == f"acme:mcp:{SEAT}:mcp-weather-tenant-acme-requests"
    (ensure,) = platform["ensures"]
    assert (ensure.service_id, ensure.instance_key, ensure.tenant_id) == ("weather", "weather:acme", "acme")
    assert (ensure.bundle_publisher, ensure.bundle_version) == ("operator", "1.2.0")
    assert not {"manager_id", "stream_link", "http_port"} & set(type(ensure).model_fields)
    assert ensure.entry_revision == ""  # a server that acts as no person names no entry
    (spawn,) = platform["spawns"]
    assert (spawn.command, spawn.args, spawn.revision) == ("mcp-weather", ["--fast"], "1.2.0")
    assert spawn.env == {"REGION": "us", "API": "from-the-worker"}
    assert spawn.review is not None  # the installed version's review rides the spawn


def test_a_link_is_ensured_once_per_process_until_the_installed_version_changes(platform) -> None:
    first = ensure_stream_link(service_id="weather", instance_key="weather:acme", tenant_id="acme")
    assert ensure_stream_link(service_id="weather", instance_key="weather:acme", tenant_id="acme") is first
    assert len(platform["ensures"]) == 1 and len(platform["spawns"]) == 1

    platform["entry"]["value"] = {**ENTRY, "config": {**ENTRY["config"], "bundle_version": "1.3.0"}}
    ensure_stream_link(service_id="weather", instance_key="weather:acme", tenant_id="acme")

    assert [spawn.revision for spawn in platform["spawns"]] == ["1.2.0", "1.3.0"]


def test_a_forgotten_link_is_ensured_again(platform) -> None:
    ensure_stream_link(service_id="weather", instance_key="weather:acme", tenant_id="acme")
    forget_stream_link("acme", "weather:acme")

    ensure_stream_link(service_id="weather", instance_key="weather:acme", tenant_id="acme")

    assert len(platform["ensures"]) == 2


def test_a_kept_link_whose_seat_slept_or_serves_another_life_is_ensured_again(platform) -> None:
    first = ensure_stream_link(service_id="weather", instance_key="weather:acme", tenant_id="acme")
    platform["open"].append(False)

    second = ensure_stream_link(service_id="weather", instance_key="weather:acme", tenant_id="acme")

    assert second is not first
    assert len(platform["ensures"]) == 2 and len(platform["spawns"]) == 2


def test_a_call_on_a_kept_link_lists_the_server_again_once_after_it_said_its_tools_changed(
        platform, monkeypatch: pytest.MonkeyPatch) -> None:
    listed: List[Dict[str, Any]] = []

    def _refresh(link: Any, service_id: str, config: Any, *, on_done: Any = None, **kwargs: Any) -> None:
        listed.append({"service_id": service_id, **kwargs})
        on_done(True)

    monkeypatch.setattr("motet.core.mcp.link_tool_view.refresh_in_background", _refresh)
    monkeypatch.setattr(stream_link_client, "TOOLS_REFRESH_MIN_SECONDS", 0.0)
    for held in (stream_link_client._tools_acted, stream_link_client._tools_listing, stream_link_client._tools_busy):
        held.clear()

    link = ensure_stream_link(service_id="weather", instance_key="weather:acme", tenant_id="acme", principal_id="u1")
    assert len(listed) == 1  # the server this call started is listed once, off the call
    ensure_stream_link(service_id="weather", instance_key="weather:acme", tenant_id="acme")
    assert len(listed) == 1  # a kept link whose server announced nothing is not listed again

    link.tools_marker = "1700000000123"  # what the state entry names, read by is_open before each call
    for _ in range(3):
        assert ensure_stream_link(service_id="weather", instance_key="weather:acme", tenant_id="acme") is link
    assert len(listed) == 2  # once for the change, not on every call
    assert listed[1]["baseline"] == ENTRY["tools"] and listed[1]["tenant_id"] == "acme"
    assert len(platform["ensures"]) == 1 and len(platform["spawns"]) == 1  # the call's own path is unchanged


AUTH_ENTRY = {**ENTRY, "config": {**ENTRY["config"], "visibility": "user",
                                 "auth": {"type": "api_key", "env_var": "TOKEN", "entry": "github", "from": "person"}}}
USER_KEY = "weather:acme:default:u1"


@pytest.fixture
def credentials(platform, monkeypatch: pytest.MonkeyPatch):
    """A server that acts as each caller: what the lockbox hands the worker, recorded."""
    seen: Dict[str, Any] = {"reads": [], "value": "tok-1", "expires_at": None, "error": None}
    platform["entry"]["value"] = AUTH_ENTRY

    async def _environment(service_id: str, service_config: Any, ctx: Any):
        seen["reads"].append((service_id, service_config.visibility.value, ctx.principal_id, ctx.tenant_id,
                              ctx.project_id))
        if seen["error"] is not None:
            raise seen["error"]
        return {"REGION": "us", "TOKEN": seen["value"]}, seen["expires_at"]

    monkeypatch.setattr("motet.core.mcp.credentials.instance_environment", _environment)
    yield seen
    forget_stream_link("acme", USER_KEY)


def _ensure_as(person: str = "u1", revision: str = "rev-1"):
    return ensure_stream_link(service_id="weather", instance_key=USER_KEY, tenant_id="acme", project_id="default",
                              principal_id=person, entry_revision=revision)


def test_a_credentialed_servers_spawn_carries_the_callers_environment(platform, credentials) -> None:
    _ensure_as()

    assert credentials["reads"] == [("weather", "user", "u1", "acme", "default")]  # read as the caller
    (spawn,) = platform["spawns"]
    assert spawn.env == {"REGION": "us", "TOKEN": "tok-1"} and spawn.revision == "1.2.0:rev-1"


def test_the_credential_is_read_once_until_the_callers_entry_has_another_revision(platform, credentials) -> None:
    _ensure_as()
    _ensure_as()
    assert len(credentials["reads"]) == 1 and len(platform["spawns"]) == 1

    credentials["value"] = "tok-2"
    _ensure_as(revision="rev-2")

    assert [spawn.env["TOKEN"] for spawn in platform["spawns"]] == ["tok-1", "tok-2"]
    assert platform["spawns"][-1].revision == "1.2.0:rev-2"
    # Each ensure names the entry's revision, which the platform keeps on the seat's record for its idle pass.
    assert [ensure.entry_revision for ensure in platform["ensures"]] == ["rev-1", "rev-2"]


def test_a_token_that_is_due_is_read_again_and_the_server_spawned_with_it(platform, credentials) -> None:
    credentials["expires_at"] = "2000-01-01T00:00:00+00:00"  # long past
    _ensure_as()
    credentials["value"] = "refreshed"
    _ensure_as()

    assert [spawn.env["TOKEN"] for spawn in platform["spawns"]] == ["tok-1", "refreshed"]


def test_a_caller_with_no_usable_entry_starts_no_seat(platform, credentials) -> None:
    from motet.core.mcp.credentials import MCPCredentialUnavailable

    credentials["error"] = MCPCredentialUnavailable("GitHub is not connected for this user: connect it, then call again")

    with pytest.raises(MCPCredentialUnavailable, match="not connected"):
        _ensure_as()

    assert platform["ensures"] == [] and platform["spawns"] == []


def test_an_http_server_its_seat_starts_is_spawned_with_the_url_it_listens_on(platform) -> None:
    platform["entry"]["value"] = {**ENTRY, "config": {**ENTRY["config"], "transport": "http", "start_server": True,
                                                      "base_url": "http://127.0.0.1:3301/mcp"}}

    ensure_stream_link(service_id="weather", instance_key="weather:acme", tenant_id="acme")

    (spawn,) = platform["spawns"]
    assert spawn.http_url == "http://127.0.0.1:3301/mcp" and spawn.command == "mcp-weather"


def test_an_http_server_that_is_only_a_url_is_refused(platform) -> None:
    platform["entry"]["value"] = {**ENTRY, "config": {**ENTRY["config"], "transport": "http",
                                                      "base_url": "https://example.com/mcp"}}

    with pytest.raises(StreamLinkError, match="runs in its seat"):
        ensure_stream_link(service_id="weather", instance_key="weather:acme", tenant_id="acme")
    assert platform["ensures"] == []


def test_a_server_that_is_not_installed_is_refused(platform) -> None:
    with pytest.raises(StreamLinkError, match="not installed"):
        ensure_stream_link(service_id="github", instance_key="github:acme", tenant_id="acme")


def test_an_ensure_that_answers_no_secret_is_refused(platform, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("motet.core.execution.workspace_seat_client.WorkspaceSeatBroker._dispatch",
                        staticmethod(lambda *a, **k: {"seat_id": SEAT, "link": {"host": "seat", "port": 7788}}))

    with pytest.raises(StreamLinkError, match="no seat or no link secret"):
        ensure_stream_link(service_id="weather", instance_key="weather:acme", tenant_id="acme")


def test_a_link_whose_state_cannot_be_read_is_ensured_again(platform, monkeypatch: pytest.MonkeyPatch) -> None:
    first = ensure_stream_link(service_id="weather", instance_key="weather:acme", tenant_id="acme")

    def _refused(self: Any) -> bool:
        raise RuntimeError("invalid username-password pair or user is disabled.")

    monkeypatch.setattr(stream_link_client.StreamLink, "is_open", _refused)

    second = ensure_stream_link(service_id="weather", instance_key="weather:acme", tenant_id="acme")

    assert second is not first and len(platform["ensures"]) == 2


def test_a_snapshot_of_the_worker_keeps_no_link_and_no_key(platform) -> None:
    from motet.core.distributed.snapshot_state import reset_snapshot_unsafe
    from motet.core.mcp.stream_link import held_link_key

    ensure_stream_link(service_id="weather", instance_key="weather:acme", tenant_id="acme")
    assert held_link_key(SEAT) is not None

    assert "mcp_stream_links" in reset_snapshot_unsafe()

    assert held_link_key(SEAT) is None
    ensure_stream_link(service_id="weather", instance_key="weather:acme", tenant_id="acme")
    assert len(platform["ensures"]) == 2


def test_a_link_resolves_its_valkey_client_at_each_use(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    made: List[str] = []
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client",
                        lambda client_id="default": made.append(client_id) or SimpleNamespace(
                            xrevrange=lambda *a, **k: []))
    link = stream_link_client.StreamLink(service_id="weather", instance_key="weather:acme", routing_prefix=SEAT,
                                         secret="s", tenant_id="acme")

    # Each operation asks for the process's client anew (nothing is kept on the link), and with no command
    # portal open that is the sync client.
    link.start_event_cursor()
    link.start_event_cursor()
    assert made == [f"mcp_stream_link_{SEAT}"] * 2
    forget_link_key(SEAT)


def test_inside_a_command_a_links_reads_await_the_workers_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    """A link's Valkey operations go through the portal-aware client: on a command portal they are awaited on the
    worker's loop (the async client), so a waiting call's reads stall no other command."""
    seen: List[Any] = []

    def _portal_call(op: Any, *, client_id: str = "default", binary: bool = False, sync_client: Any = None) -> Any:
        seen.append(client_id)
        return []

    monkeypatch.setattr("motet.core.distributed.redis_manager.portal_redis_call", _portal_call)
    link = stream_link_client.StreamLink(service_id="weather", instance_key="weather:acme", routing_prefix=SEAT,
                                         secret="s", tenant_id="acme")
    assert link.call_events("r1", "5-0") == ("5-0", [])
    assert seen == [f"mcp_stream_link_{SEAT}"]
    forget_link_key(SEAT)


def test_a_listing_or_a_resources_request_goes_to_the_seat_a_tool_call_goes_to(platform, monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.mcp.client import MotetMCPClient

    scope = dict(tenant_id="acme", project_id="default", principal_id=None, conversation_id=None, task_id=None)
    assert MotetMCPClient._seat_link("weather", "weather:acme", **scope).routing_prefix == SEAT
    assert len(platform["ensures"]) == 1
    with pytest.raises(StreamLinkError, match="github is not installed"):
        MotetMCPClient._seat_link("github", "github:acme", **scope)
    assert len(platform["ensures"]) == 1


def test_a_call_whose_seat_stopped_fails_in_seconds_and_not_at_its_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    import time as _time

    from motet.core.mcp import client as client_mod
    from motet.core.mcp.client import MCPToolError, MotetMCPClient

    monkeypatch.setattr(client_mod, "SEAT_SILENCE_CHECK_AFTER_S", 0.2)
    mcp = MotetMCPClient.__new__(MotetMCPClient)
    mcp.client_id = "mcp-client-test"
    mcp._pending_requests = {"req-1": {}}
    mcp.stats = {"errors": 0, "requests_processed": 0}

    def _no_answer(*_a: Any, **_k: Any) -> list:
        _time.sleep(0.15)
        return []

    monkeypatch.setattr(mcp, "_xreadgroup", _no_answer, raising=False)
    monkeypatch.setattr(mcp, "_stream_call", lambda client, op: [], raising=False)
    asked: List[int] = []
    started = _time.monotonic()

    with pytest.raises(MCPToolError, match="its seat stopped"):
        mcp._wait_for_response_sync("req-1", "acme:mcp:mcp_x:mcp-weather-tenant-acme-responses", 60_000, object(),
                                    service_id="weather",
                                    seat_reads=lambda: asked.append(1) is None and False)

    assert _time.monotonic() - started < 10 and asked and "req-1" not in mcp._pending_requests


def test_a_changed_review_sends_the_seat_one_new_spawn_and_not_one_per_call(
        platform, monkeypatch: pytest.MonkeyPatch) -> None:
    """The organization turned trust on (or off, or turned a tool off) while the server runs: the next call on the
    kept link spawns again with the new review, which the seat swaps in; later calls keep the link."""
    from motet.core.mcp.tool_review import TRUST_ALL

    listed: List[Any] = []
    answers = iter([False, True, True])  # the seat keeps its server for the second and third spawn

    def _spawn(self: Any, spawn: Any, *, timeout_seconds: int = 240) -> Dict[str, Any]:
        platform["spawns"].append(spawn)
        return {"ready": True, "already": next(answers), "pid": 7, "revision": spawn.revision}

    def _refresh(link: Any, service_id: str, config: Any, *, on_done: Any = None, **kwargs: Any) -> None:
        listed.append(kwargs["review"])
        on_done(True)

    monkeypatch.setattr(stream_link_client.StreamLink, "spawn", _spawn)
    monkeypatch.setattr("motet.core.mcp.link_tool_view.refresh_in_background", _refresh)
    for kept in (stream_link_client._tools_acted, stream_link_client._tools_listing, stream_link_client._tools_busy):
        kept.clear()
    first = ensure_stream_link(service_id="weather", instance_key="weather:acme", tenant_id="acme")
    for _ in range(3):
        assert ensure_stream_link(service_id="weather", instance_key="weather:acme", tenant_id="acme") is first
    assert len(platform["spawns"]) == 1

    # Trust turned on: the same version, command and environment, another review.
    platform["entry"]["value"] = {**ENTRY, "trust_changes": True}
    second = ensure_stream_link(service_id="weather", instance_key="weather:acme", tenant_id="acme")
    for _ in range(3):
        assert ensure_stream_link(service_id="weather", instance_key="weather:acme", tenant_id="acme") is second
    assert len(platform["spawns"]) == 2
    old, new = platform["spawns"]
    assert (new.command, new.env, new.revision) == (old.command, old.env, old.revision)
    assert old.review.get("trust") is None and new.review["trust"] == TRUST_ALL
    # The running server is listed again, once, under the new review: its view follows the rule it is now held to.
    assert [review.get("trust") for review in listed] == [None, TRUST_ALL]

    # A tool turned off under the same trust is another review again; an entry read again that says the same is not.
    platform["entry"]["value"] = {**ENTRY, "trust_changes": True, "tools_off": ["radar"]}
    ensure_stream_link(service_id="weather", instance_key="weather:acme", tenant_id="acme")
    platform["entry"]["value"] = {**ENTRY, "trust_changes": True, "tools_off": ["radar"]}
    ensure_stream_link(service_id="weather", instance_key="weather:acme", tenant_id="acme")
    assert len(platform["spawns"]) == 3 and platform["spawns"][2].review["off"] == ["radar"]


def test_the_review_is_digested_once_per_read_of_the_installed_servers(platform, monkeypatch: pytest.MonkeyPatch) -> None:
    """A call adds no work per tool: the review's digest is kept with the installed entry it was read from."""
    from motet.core.mcp import tool_review

    digested: List[Any] = []
    real = tool_review.review_digest
    monkeypatch.setattr(tool_review, "review_digest", lambda review: digested.append(1) or real(review))
    monkeypatch.setattr("motet.core.mcp.link_tool_view.refresh_in_background", lambda *a, **k: None)

    for _ in range(5):
        ensure_stream_link(service_id="weather", instance_key="weather:acme", tenant_id="acme")
    assert len(digested) == 1
    platform["entry"]["value"] = dict(ENTRY)  # the installed servers were read again (their 5 s cache)
    ensure_stream_link(service_id="weather", instance_key="weather:acme", tenant_id="acme")
    assert len(digested) == 2 and len(platform["spawns"]) == 1
