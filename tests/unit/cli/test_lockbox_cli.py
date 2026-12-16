"""
Motet - Lockbox CLI tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-21

Description:
    ``motet lockbox connect`` POSTs the sign-in's ``/initiate``, opens the
    authorization URL and polls the entry until it is connected (or times
    out with a hint); ``list`` and ``show`` print entries and never a
    value; ``add`` reads the token from standard input only, sends it once
    and refuses an empty one; ``allow`` sets a use for an MCP server;
    ``refresh`` and ``remove`` call the matching routes; and a service the
    organization does not have reads as not connected.

Dependencies:
    - click.testing.CliRunner
    - motet_sdk.cli.lockbox: the group

Usage:
    pytest tests/unit/cli/test_lockbox_cli.py -q

Notes:
    - ``api_request`` and the browser launcher are replaced; no network is
      used.
"""

from __future__ import annotations

from typing import Any, Dict, List

import pytest
from click.testing import CliRunner

import motet_sdk.cli.lockbox as lockbox_cli
from motet_sdk.cli._output import CliError
from motet_sdk.cli.lockbox import lockbox_group

TOKEN = "ghp_secretsecretsecret4f2a"
SIGNED_IN = {
    "entry": "google_workspace", "title": "Google Workspace", "kinds": ["sign_in"], "state": "connected",
    "kind": "sign_in", "scope": "project", "project_id": "default", "account": "ada@example.com", "last4": "",
    "expires_at": "2026-10-18T12:00:00", "reconnect_reason": "", "scopes": ["calendar.readonly"],
    "has_refresh_token": True, "source": "platform",
    "uses": [{"consumer": "mcp:google_workspace", "project_id": "default", "allowed": True, "on": True}],
}
NOT_YET = {"entry": "google_workspace", "title": "Google Workspace", "kinds": ["sign_in"],
           "state": "needs_connection", "kind": "", "uses": []}
GITHUB = {"entry": "github", "title": "GitHub", "kinds": ["token"], "state": "connected", "kind": "token",
          "scope": "organization", "project_id": None, "account": "ada-lovelace", "last4": "4f2a",
          "expires_at": None, "reconnect_reason": "", "source": "platform", "uses": []}


class _Resp:
    def __init__(self, payload: Any) -> None:
        self._payload = payload

    def json(self) -> Any:
        return self._payload


@pytest.fixture()
def calls(monkeypatch: pytest.MonkeyPatch) -> List[Dict[str, Any]]:
    seen: List[Dict[str, Any]] = []
    shown = [NOT_YET, NOT_YET, SIGNED_IN]

    def fake(method: str, url: str, **kwargs: Any) -> _Resp:
        seen.append({"method": method, "url": url, **kwargs})
        if url.endswith("/initiate"):
            return _Resp({"authorization_url": "https://accounts.example/auth?state=s1", "state": "s1",
                          "instructions": "Visit the URL"})
        if url.endswith("/refresh"):
            return _Resp({"success": True, "expires_at": "2026-10-18T13:00:00", "message": "Tokens refreshed"})
        if url.endswith("/api/v1/lockbox/entries"):
            return _Resp({"project_id": "default", "entries": [
                GITHUB, {**NOT_YET, "entry": "org_linear", "title": "Linear", "source": "organization"},
                {**SIGNED_IN, "state": "needs_reconnect", "reconnect_reason": "refresh_refused"},
                # Nothing installed asks for these and the person has neither: they can add them.
                {**NOT_YET, "entry": "zendesk", "title": "Zendesk", "listed": False},
                {**NOT_YET, "entry": "asana", "title": "Asana", "listed": False}]})
        if "/uses/" in url:
            return _Resp({"entry": "github", "use": {"consumer": "mcp:github", "project_id": "default",
                                                      "allowed": True, "on": kwargs["json"]["on"]}})
        if method == "PUT":
            return _Resp(GITHUB)
        if method == "DELETE":
            return _Resp({"entry": "github", "removed": True, "scope": "organization"})
        if url.endswith("/entries/github"):
            return _Resp(GITHUB)
        return _Resp(shown.pop(0) if len(shown) > 1 else shown[0])

    monkeypatch.setattr(lockbox_cli, "api_request", fake)
    monkeypatch.setattr(lockbox_cli, "get_api_headers", lambda: {})
    monkeypatch.setattr(lockbox_cli.time, "sleep", lambda _s: None)
    return seen


@pytest.fixture()
def opened(monkeypatch: pytest.MonkeyPatch) -> List[Any]:
    seen: List[Any] = []
    monkeypatch.setattr(lockbox_cli, "_open_browser", lambda location, no_browser: seen.append((location, no_browser)))
    return seen


def test_connect_opens_the_url_and_waits_for_the_entry(calls: List[Dict[str, Any]], opened: List[Any]) -> None:
    out = CliRunner().invoke(lockbox_group, ["connect", "google_workspace", "--api-url", "http://x"])
    assert out.exit_code == 0, out.output
    assert calls[0]["method"] == "POST" and calls[0]["url"] == "http://x/api/v1/oauth/google_workspace/initiate"
    assert opened == [("https://accounts.example/auth?state=s1", False)]
    assert [c["url"] for c in calls[1:]] == ["http://x/api/v1/lockbox/entries/google_workspace"] * 3
    assert "google_workspace: connected, signed in, as ada@example.com, project default only" in out.output
    assert "used by mcp:google_workspace in default: on" in out.output


def test_connect_says_when_the_sign_in_is_this_projects_own(calls: List[Dict[str, Any]], opened: List[Any]) -> None:
    runner = CliRunner()
    runner.invoke(lockbox_group, ["connect", "google_workspace", "--no-wait", "--api-url", "http://x"])
    assert calls[-1]["params"] is None  # unsaid: every project, unless this project has its own sign-in
    runner.invoke(lockbox_group, ["connect", "google_workspace", "--this-project", "--no-wait", "--api-url", "http://x"])
    assert calls[-1]["url"] == "http://x/api/v1/oauth/google_workspace/initiate"
    assert calls[-1]["params"] == {"every_project": "false"}


def test_connect_can_print_the_url_and_return(calls: List[Dict[str, Any]], opened: List[Any]) -> None:
    out = CliRunner().invoke(
        lockbox_group, ["connect", "google_workspace", "--no-browser", "--no-wait", "--api-url", "http://x"])
    assert out.exit_code == 0, out.output
    assert opened == [("https://accounts.example/auth?state=s1", True)]
    assert len(calls) == 1


def test_connect_times_out_with_a_hint(calls: List[Dict[str, Any]], opened: List[Any],
                                       monkeypatch: pytest.MonkeyPatch) -> None:
    ticks = iter([0.0, 10.0, 20.0])
    monkeypatch.setattr(lockbox_cli.time, "monotonic", lambda: next(ticks))
    out = CliRunner().invoke(lockbox_group, ["connect", "google_workspace", "--timeout", "5", "--api-url", "http://x"])
    assert out.exit_code == 1
    assert "was not connected within 5 s" in out.output and "motet lockbox show google_workspace" in out.output


def test_list_and_show_print_entries_and_never_a_value(calls: List[Dict[str, Any]]) -> None:
    runner = CliRunner()
    out = runner.invoke(lockbox_group, ["list", "--api-url", "http://x"])
    assert out.exit_code == 0, out.output
    lines = out.output.splitlines()
    assert lines[0].split() == ["github", "connected", "token", "ending", "4f2a", "as", "ada-lovelace", "GitHub"]
    assert lines[1].split()[:3] == ["org_linear", "not", "connected"] and "(your organization's)" in lines[1]
    assert "(your organization's)" not in lines[0]  # a platform service
    assert lines[2].split()[:3] == ["google_workspace", "needs", "reconnect"]
    # A service the lockbox does not list is named once, as one the person can add.
    assert lines[3] == "You can also add: asana, zendesk (motet lockbox add <service>)" and len(lines) == 4
    out = runner.invoke(lockbox_group, ["show", "github", "--api-url", "http://x"])
    assert out.output.strip() == "github: connected, token ending 4f2a, as ada-lovelace, every project"
    out = runner.invoke(lockbox_group, ["show", "github", "--json", "--api-url", "http://x"])
    assert '"last4": "4f2a"' in out.output and "value" not in out.output


def test_add_reads_the_token_from_standard_input_only(calls: List[Dict[str, Any]]) -> None:
    runner = CliRunner()
    out = runner.invoke(lockbox_group, ["add", "github", "--api-url", "http://x"], input=TOKEN + "\n")
    assert out.exit_code == 0, out.output
    assert calls[-1]["method"] == "PUT" and calls[-1]["url"] == "http://x/api/v1/lockbox/entries/github"
    assert calls[-1]["json"] == {"token": TOKEN, "every_project": True}
    assert TOKEN not in out.output and "as ada-lovelace" in out.output

    out = runner.invoke(lockbox_group, ["add", "github", "--this-project", "--allow", "github", "--api-url", "http://x"],
                        input=TOKEN)
    assert calls[-1]["json"] == {"token": TOKEN, "every_project": False, "allow": "mcp:github"}

    sent = len(calls)
    out = runner.invoke(lockbox_group, ["add", "github", "--api-url", "http://x"], input="\n")
    assert out.exit_code == 1 and "No token on standard input" in out.output and len(calls) == sent
    # The token is not an argument or an option: a second positional is a usage error, and nothing is sent.
    out = runner.invoke(lockbox_group, ["add", "github", TOKEN, "--api-url", "http://x"])
    assert out.exit_code == 2 and len(calls) == sent
    assert not any(param.name in ("token", "value") for param in lockbox_cli.add.params)


def test_a_schedule_allowed_for_something_else_than_it_runs_now_is_not_printed_as_on() -> None:
    row = {"entry": "github", "state": "connected", "kind": "token", "last4": "4f2a", "scope": "organization",
           "uses": [{"consumer": "schedule:s1", "project_id": "research", "allowed": True, "on": True,
                     "access": "write", "stale": True},
                    {"consumer": "schedule:s2", "project_id": "research", "allowed": True, "on": True,
                     "access": "read", "stale": False}]}
    lines = lockbox_cli._entry_line(row).splitlines()
    assert lines[1] == ("  used by schedule:s1 in research: needs your approval again (what the schedule runs has "
                        "changed)")
    assert lines[2] == "  used by schedule:s2 in research: on"


def test_allow_sets_a_use_for_an_mcp_server(calls: List[Dict[str, Any]]) -> None:
    runner = CliRunner()
    out = runner.invoke(lockbox_group, ["allow", "github", "github", "--api-url", "http://x"])
    assert out.exit_code == 0, out.output
    assert calls[-1]["method"] == "PUT" and calls[-1]["json"] == {"on": True}
    assert calls[-1]["url"] == "http://x/api/v1/lockbox/entries/github/uses/mcp%3Agithub"
    assert out.output.strip() == "github: used by mcp:github in default: on"
    out = runner.invoke(lockbox_group, ["allow", "github", "mcp:github", "--off", "--api-url", "http://x"])
    assert calls[-1]["json"] == {"on": False} and out.output.strip().endswith(": off")


def test_refresh_and_remove(calls: List[Dict[str, Any]]) -> None:
    runner = CliRunner()
    out = runner.invoke(lockbox_group, ["refresh", "google_workspace", "--api-url", "http://x"])
    assert calls[-1]["url"] == "http://x/api/v1/oauth/google_workspace/refresh"
    assert out.output.strip() == "google_workspace: Tokens refreshed, expires 2026-10-18T13:00:00"

    sent = len(calls)
    out = runner.invoke(lockbox_group, ["remove", "github", "--api-url", "http://x"], input="n\n")
    assert out.exit_code == 1 and len(calls) == sent  # declined: nothing was sent
    out = runner.invoke(lockbox_group, ["remove", "github", "--yes", "--api-url", "http://x"])
    assert calls[-1]["method"] == "DELETE" and calls[-1]["url"] == "http://x/api/v1/lockbox/entries/github"
    assert calls[-1]["params"] is None and out.output.strip() == "github: removed (every project)"
    runner.invoke(lockbox_group, ["remove", "github", "--scope", "project", "--yes", "--api-url", "http://x"])
    assert calls[-1]["params"] == {"scope": "project"}


def test_a_service_the_organization_does_not_have_is_not_connected(monkeypatch: pytest.MonkeyPatch) -> None:
    def missing(method: str, url: str, **kwargs: Any) -> _Resp:
        raise CliError("No service 'nope' to connect in this organization", kind="api", status=404)

    monkeypatch.setattr(lockbox_cli, "api_request", missing)
    monkeypatch.setattr(lockbox_cli, "get_api_headers", lambda: {})
    assert lockbox_cli.is_connected("http://x", "nope") is False

    def refused(method: str, url: str, **kwargs: Any) -> _Resp:
        raise CliError("The lockbox is a signed-in person's", kind="api", status=403)

    monkeypatch.setattr(lockbox_cli, "api_request", refused)
    with pytest.raises(CliError):
        lockbox_cli.is_connected("http://x", "linear")
