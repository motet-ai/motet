"""
Motet - MCP CLI tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    ``motet mcp list`` GETs ``/api/v1/mcp/servers`` with the
    organization filter and prints one line per server; ``restart``,
    ``disable`` and ``enable`` POST with the organization in ``tenant_id``,
    named by ``--tenant-id`` or found from the listing, refusing when none
    or several organizations have the server.
    ``mcp server``: ``add`` checks, signs in (an OAuth server's sign-in and
    the admin's own account first) and turns on a first review; ``review``
    keeps each tool's choice and starts a new tool off; ``list``, ``show``,
    ``key`` and ``remove``. ``--trust-changes`` / ``--no-trust-changes``
    send the organization's trust in a server only when given.

Dependencies:
    - motet_sdk.cli.mcp: the group
    - click.testing: CliRunner

Usage:
    pytest tests/unit/cli/test_mcp_cli.py -q
"""

from __future__ import annotations

import json
from typing import Any, Dict, List

import pytest
from click.testing import CliRunner

from motet_sdk.cli.mcp import mcp_group

GITHUB = {
    "service_id": "github",
    "tenant_id": "acme",
    "status": "running",
    "healthy": True,
    "transport": "stdio",
    "auth_type": "oauth2",
    "instance_count": 1,
    "instance_ids": ["mcp_1"],
    "tool_count": 12,
    "last_ready_at": 1792000000.0,
    "disabled": False,
}
FETCH_A = {**GITHUB, "service_id": "fetch", "status": "not_started", "instance_count": 0, "instance_ids": [],
           "last_error": "exit 1"}
FETCH_B = {**FETCH_A, "tenant_id": "beta"}


class _Resp:
    def __init__(self, payload: Any) -> None:
        self._payload = payload

    def json(self) -> Any:
        return self._payload


@pytest.fixture()
def calls(monkeypatch: pytest.MonkeyPatch) -> List[Dict[str, Any]]:
    seen: List[Dict[str, Any]] = []

    def fake(method: str, url: str, **kwargs: Any) -> _Resp:
        seen.append({"method": method, "url": url, **kwargs})
        if method == "GET":
            return _Resp({"status": "success", "servers": [GITHUB, FETCH_A, FETCH_B], "timestamp": 1.0})
        op = url.rsplit("/", 1)[1]
        return _Resp(
            {
                "status": "done",
                "op": op,
                "service_id": url.split("/servers/")[1].split("/")[0],
                "tenant_id": kwargs["params"]["tenant_id"],
                "changed": op != "enable",
            }
        )

    monkeypatch.setattr("motet_sdk.cli.mcp.api_request", fake)
    monkeypatch.setattr("motet_sdk.cli.mcp.get_api_headers", lambda: {})
    return seen


def test_list_prints_servers_and_passes_the_organization(calls: List[Dict[str, Any]]) -> None:
    out = CliRunner().invoke(mcp_group, ["list", "--tenant-id", "acme", "--api-url", "http://x"])
    assert out.exit_code == 0, out.output
    assert calls[0]["url"] == "http://x/api/v1/mcp/servers"
    assert calls[0]["params"] == {"tenant_id": "acme"}
    assert "github" in out.output and "acme" in out.output and "healthy" in out.output and "tools=12" in out.output
    assert "seats=1" in out.output and "not_started" in out.output and "beta" in out.output
    assert "exit 1" in out.output and "3 server(s)" in out.output
    assert "restarts=" not in out.output and "manager" not in out.output

    out = CliRunner().invoke(mcp_group, ["list", "--json", "--api-url", "http://x"])
    assert json.loads(out.output)["servers"][0]["service_id"] == "github" and calls[1]["params"] is None


def test_list_has_no_manager_filter(calls: List[Dict[str, Any]]) -> None:
    out = CliRunner().invoke(mcp_group, ["list", "--manager-id", "m1", "--api-url", "http://x"])
    assert out.exit_code != 0 and "No such option" in out.output and not calls


def test_actions_find_the_organization_from_the_listing(calls: List[Dict[str, Any]]) -> None:
    runner = CliRunner()
    out = runner.invoke(mcp_group, ["restart", "github", "--api-url", "http://x"])
    assert out.exit_code == 0, out.output
    assert calls[0]["method"] == "GET"
    assert calls[1]["method"] == "POST" and calls[1]["url"] == "http://x/api/v1/mcp/servers/github/restart"
    assert calls[1]["params"] == {"tenant_id": "acme"} and "json" not in calls[1]
    assert "restart github for acme: done" in out.output

    out = runner.invoke(mcp_group, ["disable", "fetch", "--tenant-id", "beta", "--api-url", "http://x"])
    assert out.exit_code == 0, out.output
    assert calls[2]["method"] == "POST" and calls[2]["url"].endswith("/fetch/disable")
    assert calls[2]["params"] == {"tenant_id": "beta"} and "disable fetch for beta: done" in out.output

    out = runner.invoke(mcp_group, ["enable", "fetch", "--tenant-id", "beta", "--api-url", "http://x"])
    assert calls[3]["url"].endswith("/fetch/enable") and "enable fetch for beta: no change" in out.output
    assert len(calls) == 4  # a named organization needs no listing


def test_actions_refuse_an_ambiguous_or_unknown_server(calls: List[Dict[str, Any]]) -> None:
    runner = CliRunner()
    out = runner.invoke(mcp_group, ["restart", "fetch", "--api-url", "http://x"])
    assert out.exit_code != 0 and "2 organizations have" in out.output and "--tenant-id" in out.output
    assert len(calls) == 1  # the listing only; nothing done

    out = runner.invoke(mcp_group, ["restart", "nope", "--api-url", "http://x"])
    assert out.exit_code != 0 and "No organization has" in out.output
    assert len(calls) == 2


@pytest.mark.parametrize("command", ["register", "unregister"])
def test_register_and_unregister_are_not_commands(command: str, calls: List[Dict[str, Any]]) -> None:
    out = CliRunner().invoke(mcp_group, [command, "github", "--api-url", "http://x"])
    assert out.exit_code != 0 and "No such command" in out.output and not calls


SCHEMA = {"type": "object"}
LINEAR = {"server_id": "linear", "version": "1.0.1", "url": "https://mcp.linear.app/mcp", "auth": "key",
          "key_header": "", "visibility": "tenant", "enabled": True, "key_stored": True, "connected": None,
          "tools": [{"name": "list_issues", "description": "List", "inputSchema": SCHEMA, "state": "offered",
                     "rule": "none"},
                    {"name": "delete_issue", "description": "Delete", "inputSchema": SCHEMA, "state": "off",
                     "rule": "approve"}],
          "changes": {"new": ["archive_issue"]}}


@pytest.fixture()
def remote(monkeypatch: pytest.MonkeyPatch) -> Dict[str, Any]:
    world: Dict[str, Any] = {"calls": [], "auth": "key", "connected": True, "servers": [LINEAR]}

    def fake(method: str, url: str, **kwargs: Any) -> _Resp:
        world["calls"].append({"method": method, "url": url, "json": kwargs.get("json"),
                               "params": kwargs.get("params")})
        path = url.split("/tenant-servers", 1)[1]
        if method == "GET":
            return _Resp({"servers": world["servers"]} if not path else world["servers"][0])
        if path == "/probe":
            return _Resp({"auth": world["auth"], "tools": [],
                          "oauth": {"issuer": "https://auth.linear.app", "client": "dynamic"}})
        if path == "/review-listing":
            return _Resp({"removed": [], "tools": [
                {"name": "list_issues", "description": "List", "inputSchema": SCHEMA},
                {"name": "delete_issue", "description": "Delete", "inputSchema": SCHEMA},
                {"name": "archive_issue", "description": "Archive", "inputSchema": SCHEMA, "change": "new"}]})
        if method == "PUT":
            return _Resp({**LINEAR, "version": "1.0.2"})
        if method == "DELETE":
            return _Resp({"server_id": "linear", "removed_versions": 2, "removed_rules": ["r1"], "tokens_deleted": 0})
        return _Resp({"issuer": "https://auth.linear.app", "scopes": [], "client": "dynamic"})

    monkeypatch.setattr("motet_sdk.cli.mcp.api_request", fake)
    monkeypatch.setattr("motet_sdk.cli.mcp.get_api_headers", lambda: {})
    monkeypatch.setattr("motet_sdk.cli.lockbox.is_connected", lambda api_url, provider: world["connected"])
    monkeypatch.setattr("motet_sdk.cli.lockbox.connect_account",
                        lambda api_url, provider, **kw: world["calls"].append({"method": "CONNECT", "url": provider}))
    return world


def _put(world: Dict[str, Any]) -> Dict[str, Any]:
    """The last turn-on the command sent."""
    return [c for c in world["calls"] if c["method"] == "PUT"][-1]


def test_add_checks_lists_and_turns_on_a_first_review(remote: Dict[str, Any]) -> None:
    out = CliRunner().invoke(mcp_group, ["server", "add", "linear", "--url", "https://mcp.linear.app/mcp", "--key", "k",
                                         "--off", "delete_issue", "--approve", "archive_issue", "--yes",
                                         "--api-url", "http://x"])
    assert out.exit_code == 0, out.output
    body = _put(remote)["json"]
    assert body["key"] == "k" and body["visibility"] == "tenant" and body["auth"] == "key"
    assert [(t["name"], t["state"], t["rule"]) for t in body["tools"]] == [
        ("list_issues", "offered", "none"), ("delete_issue", "off", "none"), ("archive_issue", "offered", "approve")]
    assert "linear is on (version 1.0.2)" in out.output


def test_add_refuses_a_key_server_without_its_key(remote: Dict[str, Any]) -> None:
    out = CliRunner().invoke(mcp_group, ["server", "add", "linear", "--url", "https://mcp.linear.app/mcp", "--yes",
                                         "--api-url", "http://x"])
    assert out.exit_code != 0 and "asks for a key" in out.output
    assert not any(c["method"] == "PUT" for c in remote["calls"])


def test_add_sets_up_an_oauth_sign_in_and_connects_the_admin_first(remote: Dict[str, Any]) -> None:
    remote["auth"], remote["connected"] = "oauth", False
    out = CliRunner().invoke(mcp_group, ["server", "add", "linear", "--url", "https://mcp.linear.app/mcp", "--scope", "project",
                                         "--yes", "--api-url", "http://x"])
    assert out.exit_code == 0, out.output
    order = [c["method"] if c["method"] != "POST" else c["url"].rsplit("/", 1)[1] for c in remote["calls"]]
    assert order == ["probe", "sign-in", "CONNECT", "review-listing", "PUT"]
    assert _put(remote)["json"]["visibility"] == "user"


def test_review_keeps_choices_marks_changes_and_starts_a_new_tool_off(remote: Dict[str, Any]) -> None:
    out = CliRunner().invoke(mcp_group, ["server", "review", "linear", "--yes", "--api-url", "http://x"])
    assert out.exit_code == 0, out.output
    tools = _put(remote)["json"]["tools"]
    assert [(t["name"], t["state"], t["rule"]) for t in tools] == [
        ("list_issues", "offered", "none"), ("delete_issue", "off", "approve"), ("archive_issue", "off", "none")]
    assert "[new since review]" in out.output and "key" not in _put(remote)["json"]

    out = CliRunner().invoke(mcp_group, ["server", "review", "linear", "--on", "archive_issue", "--yes", "--api-url", "http://x"])
    assert [t["state"] for t in _put(remote)["json"]["tools"]][-1] == "offered"
    out = CliRunner().invoke(mcp_group, ["server", "review", "linear", "--on", "nope", "--yes", "--api-url", "http://x"])
    assert out.exit_code != 0 and "lists no tool 'nope'" in out.output


def test_a_review_sends_the_trust_only_when_a_flag_says_so(remote: Dict[str, Any]) -> None:
    out = CliRunner().invoke(mcp_group, ["server", "review", "linear", "--yes", "--api-url", "http://x"])
    assert out.exit_code == 0 and "trust_changes" not in _put(remote)["json"]  # kept as it is
    out = CliRunner().invoke(mcp_group, ["server", "review", "linear", "--trust-changes", "--yes", "--api-url", "http://x"])
    assert out.exit_code == 0, out.output
    assert _put(remote)["json"]["trust_changes"] is True
    assert "Trusted to change its tools while it runs" in out.output
    out = CliRunner().invoke(mcp_group, ["server", "review", "linear", "--no-trust-changes", "--yes", "--api-url", "http://x"])
    assert out.exit_code == 0 and _put(remote)["json"]["trust_changes"] is False


def test_tools_lists_the_servers_and_one_servers_review(remote: Dict[str, Any]) -> None:
    out = CliRunner().invoke(mcp_group, ["server", "list", "--api-url", "http://x"])
    assert out.exit_code == 0 and "linear" in out.output and "tools 1/2" in out.output
    assert "1 tool(s) changed since review" in out.output
    out = CliRunner().invoke(mcp_group, ["server", "show", "linear", "--api-url", "http://x"])
    assert "list_issues" in out.output and "new since review: archive_issue" in out.output


def test_check_names_the_add_command_for_a_key_server(remote: Dict[str, Any]) -> None:
    out = CliRunner().invoke(mcp_group, ["server", "check", "https://mcp.linear.app/mcp", "--api-url", "http://x"])
    assert out.exit_code == 0 and "motet mcp server add with --key" in out.output


def test_key_replaces_a_key_from_stdin(remote: Dict[str, Any]) -> None:
    out = CliRunner().invoke(mcp_group, ["server", "key", "linear", "--key-stdin", "--api-url", "http://x"],
                             input="new-key\n")
    assert out.exit_code == 0, out.output
    assert remote["calls"][-1]["url"].endswith("/tenant-servers/linear/key")
    assert remote["calls"][-1]["json"] == {"key": "new-key"}


def test_remove_asks_unless_told_not_to(remote: Dict[str, Any]) -> None:
    out = CliRunner().invoke(mcp_group, ["server", "remove", "linear", "--api-url", "http://x"], input="n\n")
    assert out.exit_code != 0 and not any(c["method"] == "DELETE" for c in remote["calls"])
    assert "Remove the MCP server 'linear'?" in out.output
    out = CliRunner().invoke(mcp_group, ["server", "remove", "linear", "--yes", "--tenant-id", "acme", "--api-url", "http://x"])
    assert out.exit_code == 0 and "2 version(s)" in out.output
    assert remote["calls"][-1]["params"] == {"tenant_id": "acme"}


def test_add_an_image_server_lists_a_draft_and_turns_on_with_its_key(remote: Dict[str, Any]) -> None:
    ref = "ghcr.io/acme/crm-mcp@sha256:" + "ab" * 32
    out = CliRunner().invoke(mcp_group, ["server", "add", "crm", "--image", ref, "--command", "crm-mcp",
                                         "--arg", "--read-only", "--env", "REGION=eu", "--key-env", "CRM_TOKEN",
                                         "--key", "k", "--size", "medium", "--yes", "--api-url", "http://x"])
    assert out.exit_code == 0, out.output
    assert not any(c["url"].endswith("/probe") for c in remote["calls"])  # a URL probe is for remote servers
    listing = next(c for c in remote["calls"] if c["url"].endswith("/review-listing"))["json"]
    image = {"ref": ref, "command": "crm-mcp", "args": ["--read-only"], "env": {"REGION": "eu"},
             "key_env": "CRM_TOKEN", "size_class": "medium"}
    assert listing == {"server_id": "crm", "kind": "image", "url": "", "auth": "key", "image": image}
    body = _put(remote)["json"]
    assert body["kind"] == "image" and body["image"] == image and body["key"] == "k"
    assert (body["visibility"], body["lifecycle_duration"]) == ("tenant", "idle_timeout")
    remote["calls"].clear()
    per_person = CliRunner().invoke(mcp_group, ["server", "add", "crm", "--image", ref, "--command", "crm-mcp",
                                                "--scope", "person", "--per-conversation", "--yes", "--api-url",
                                                "http://x"])
    assert per_person.exit_code == 0, per_person.output
    body = _put(remote)["json"]
    assert (body["visibility"], body["lifecycle_duration"]) == ("user", "conversation")
    refused = CliRunner().invoke(mcp_group, ["server", "add", "crm", "--image", ref, "--api-url", "http://x"])
    assert refused.exit_code != 0 and "--command" in refused.output
    no_pair = CliRunner().invoke(mcp_group, ["server", "add", "crm", "--image", ref, "--command", "crm-mcp",
                                             "--env", "REGION", "--api-url", "http://x"])
    assert no_pair.exit_code != 0 and "--env 'REGION' is not NAME=VALUE" in no_pair.output
    both = CliRunner().invoke(mcp_group, ["server", "add", "crm", "--image", ref, "--url", "https://x", "--api-url",
                                          "http://x"])
    assert both.exit_code != 0 and "--url, its --image" in both.output


def test_add_a_package_server_names_its_registry_name_version_and_executable(remote: Dict[str, Any]) -> None:
    out = CliRunner().invoke(mcp_group, ["server", "add", "everything", "--npm",
                                         "@modelcontextprotocol/server-everything@2.1.0", "--bin",
                                         "mcp-server-everything", "--yes", "--api-url", "http://x"])
    assert out.exit_code == 0, out.output
    image = _put(remote)["json"]["image"]
    assert image["ref"] == "" and image["command"] == ""
    assert image["package"] == {"registry": "npm", "name": "@modelcontextprotocol/server-everything",
                                "version": "2.1.0", "bin": "mcp-server-everything"}
    remote["calls"].clear()
    clock = CliRunner().invoke(mcp_group, ["server", "add", "clock", "--pypi", "mcp-server-time==2026.10.28", "--yes",
                                           "--api-url", "http://x"])
    assert clock.exit_code == 0, clock.output
    assert _put(remote)["json"]["image"]["package"] == {"registry": "pypi", "name": "mcp-server-time",
                                                         "version": "2026.10.28", "bin": ""}
    loose = CliRunner().invoke(mcp_group, ["server", "add", "clock", "--pypi", "mcp-server-time", "--api-url",
                                           "http://x"])
    assert loose.exit_code != 0 and "NAME==VERSION" in loose.output


def test_import_lists_the_ways_to_add_a_server_json_and_adds_one(remote: Dict[str, Any], tmp_path,
                                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    import motet_sdk.cli.mcp as cli

    ref = "ghcr.io/acme/crm-mcp@sha256:" + "cd" * 32
    found = {"name": "io.github.acme/crm-mcp", "title": "", "description": "CRM", "version": "1.2.0",
             "suggested_id": "crm_mcp", "choices": [
                 {"kind": "remote", "label": "sse at https://x", "supported": False, "why_not": "its transport is 'sse'",
                  "url": "https://x", "needs": []},
                 {"kind": "image", "label": "oci ghcr.io/acme/crm-mcp:1.2.0", "supported": True, "why_not": "",
                  "url": "", "needs": [], "image": {"ref": ref, "command": "crm-mcp", "args": ["--stdio"],
                                                    "env": {"REGION": "eu"}, "key_env": "", "size_class": "small"}}]}
    fake = cli.api_request

    def with_import(method: str, url: str, **kwargs: Any):
        if url.endswith("/tenant-servers/import"):
            remote["calls"].append({"method": method, "url": url, "json": kwargs.get("json")})
            return _Resp(found)
        return fake(method, url, **kwargs)

    monkeypatch.setattr(cli, "api_request", with_import)
    path = tmp_path / "server.json"
    path.write_text('{"name": "io.github.acme/crm-mcp"}')
    listed = CliRunner().invoke(mcp_group, ["server", "import", str(path), "--api-url", "http://x"])
    assert listed.exit_code == 0, listed.output
    assert "cannot be added: its transport is 'sse'" in listed.output
    assert f"motet mcp server add crm_mcp --image {ref} --command crm-mcp --arg --stdio --env REGION=eu" \
        in listed.output
    added = CliRunner().invoke(mcp_group, ["server", "import", str(path), "--choice", "2", "--yes",
                                           "--api-url", "http://x"])
    assert added.exit_code == 0, added.output
    body = _put(remote)["json"]
    assert remote["calls"][-1]["url"].endswith("/tenant-servers/crm_mcp")
    assert body["kind"] == "image" and body["image"]["ref"] == ref and body["image"]["args"] == ["--stdio"]
    refused = CliRunner().invoke(mcp_group, ["server", "import", str(path), "--choice", "1", "--api-url", "http://x"])
    assert refused.exit_code != 0 and "cannot be added" in refused.output


def test_import_adds_a_pypi_or_npm_choice_as_a_package_server(remote: Dict[str, Any], tmp_path,
                                                               monkeypatch: pytest.MonkeyPatch) -> None:
    import motet_sdk.cli.mcp as cli

    def package_choice(registry: str, name: str, version: str) -> Dict[str, Any]:
        return {"kind": "image", "label": f"{registry} {name} {version}", "supported": True, "why_not": "",
                "url": "", "needs": [],
                "image": {"ref": "", "command": "", "args": ["--local-timezone=UTC"], "env": {}, "key_env": "",
                          "size_class": "small",
                          "package": {"registry": registry, "name": name, "version": version, "bin": ""}}}

    found = {"name": "io.github.acme/clock", "title": "", "description": "Clock", "version": "1.0.0",
             "suggested_id": "clock", "choices": [package_choice("pypi", "mcp-server-time", "2026.10.28"),
                                                  package_choice("npm", "@acme/clock", "2.1.0")]}
    fake = cli.api_request

    def with_import(method: str, url: str, **kwargs: Any):
        if url.endswith("/tenant-servers/import"):
            return _Resp(found)
        return fake(method, url, **kwargs)

    monkeypatch.setattr(cli, "api_request", with_import)
    path = tmp_path / "server.json"
    path.write_text('{"name": "io.github.acme/clock"}')
    listed = CliRunner().invoke(mcp_group, ["server", "import", str(path), "--api-url", "http://x"])
    assert "motet mcp server add clock --pypi mcp-server-time==2026.10.28 --arg --local-timezone=UTC" in listed.output
    assert "motet mcp server add clock --npm @acme/clock@2.1.0" in listed.output
    for number, package in (("1", {"registry": "pypi", "name": "mcp-server-time", "version": "2026.10.28"}),
                            ("2", {"registry": "npm", "name": "@acme/clock", "version": "2.1.0"})):
        remote["calls"].clear()
        added = CliRunner().invoke(mcp_group, ["server", "import", str(path), "--choice", number, "--yes",
                                               "--api-url", "http://x"])
        assert added.exit_code == 0, added.output
        image = _put(remote)["json"]["image"]
        assert image["package"] == {**package, "bin": ""}
        assert (image["ref"], image["args"]) == ("", ["--local-timezone=UTC"])


def test_add_an_image_by_tag_pins_its_digest_and_takes_the_images_program(remote: Dict[str, Any],
                                                                           monkeypatch: pytest.MonkeyPatch) -> None:
    import motet_sdk.cli.mcp as cli

    ref = "ghcr.io/acme/crm-mcp@sha256:" + "ef" * 32
    fake = cli.api_request

    def with_resolve(method: str, url: str, **kwargs: Any):
        if url.endswith("/tenant-servers/resolve-image"):
            assert kwargs["json"] == {"ref": "ghcr.io/acme/crm-mcp:1.2.0"}
            return _Resp({"ref": ref, "digest": "sha256:" + "ef" * 32, "tag": "1.2.0", "command": "crm-mcp",
                          "args": ["--stdio"]})
        return fake(method, url, **kwargs)

    monkeypatch.setattr(cli, "api_request", with_resolve)
    out = CliRunner().invoke(mcp_group, ["server", "add", "crm", "--image", "ghcr.io/acme/crm-mcp:1.2.0", "--yes",
                                         "--api-url", "http://x"])
    assert out.exit_code == 0, out.output
    assert f"ghcr.io/acme/crm-mcp:1.2.0 is {ref}" in out.output
    image = _put(remote)["json"]["image"]
    assert (image["ref"], image["command"], image["args"]) == (ref, "crm-mcp", ["--stdio"])


GALLERY_WEATHER = {
    "server_id": "weather", "publisher": "platform", "name": "Weather", "remote": False,
    "newest": {"version": "w2", "auth": "none", "floor": {"visibility": "project", "lifecycle_duration": "permanent"},
               "choices": [], "tools": [{"name": "get_daily"}, {"name": "get_alerts"},
                                        {"name": "get_radar"}]},
    "installed": {"version": "w1", "instance": {"visibility": "user"}, "tools_off": ["get_alerts"],
                  "approve": ["get_daily"], "follow": "pin",
                  "update": {"version": "w2", "changes": {"new": ["get_radar"]}}},
}


def test_gallery_add_keeps_the_installs_review_and_starts_a_new_tool_off(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: List[Dict[str, Any]] = []

    def fake(method: str, url: str, **kwargs: Any) -> _Resp:
        sent.append({"method": method, "url": url, "json": kwargs.get("json")})
        if method == "GET":
            return _Resp({"servers": [GALLERY_WEATHER]})
        if method == "DELETE":
            return _Resp({"server_id": "weather", "removed_rules": ["mcp.weather.get_alerts"]})
        return _Resp({**GALLERY_WEATHER, "installed": {**GALLERY_WEATHER["installed"], "version": "w2"}})

    monkeypatch.setattr("motet_sdk.cli.mcp.api_request", fake)
    monkeypatch.setattr("motet_sdk.cli.mcp.get_api_headers", lambda: {})
    listed = CliRunner().invoke(mcp_group, ["gallery", "list", "--api-url", "http://x"])
    assert listed.exit_code == 0 and "update w2" in listed.output
    out = CliRunner().invoke(mcp_group, ["gallery", "add", "weather", "--per-conversation", "--yes",
                                         "--api-url", "http://x"])
    assert out.exit_code == 0, out.output
    put = [c for c in sent if c["method"] == "PUT"][-1]
    assert put["url"].endswith("/api/v1/mcp/gallery/weather")
    states = {t["name"]: t["state"] for t in put["json"]["tools"]}
    assert states == {"get_daily": "offered", "get_alerts": "off", "get_radar": "off"}
    assert {t["name"]: t["rule"] for t in put["json"]["tools"]}["get_daily"] == "approve"  # the review's, kept
    assert (put["json"]["visibility"], put["json"]["lifecycle_duration"]) == ("user", "conversation")
    assert "One per person" not in out.output and "one per person, one per conversation" in out.output
    assert "trust_changes" not in put["json"]  # no flag: the install keeps what it has
    out = CliRunner().invoke(mcp_group, ["gallery", "add", "weather", "--trust-changes", "--yes", "--api-url", "http://x"])
    assert out.exit_code == 0 and [c for c in sent if c["method"] == "PUT"][-1]["json"]["trust_changes"] is True
    assert "Trusted to change its tools while it runs" in out.output
    out = CliRunner().invoke(mcp_group, ["gallery", "add", "weather", "--no-trust-changes", "--yes", "--api-url", "http://x"])
    assert out.exit_code == 0 and [c for c in sent if c["method"] == "PUT"][-1]["json"]["trust_changes"] is False
    removed = CliRunner().invoke(mcp_group, ["gallery", "remove", "weather", "--yes", "--api-url", "http://x"])
    assert removed.exit_code == 0 and "1 rule(s)" in removed.output


def test_gallery_add_gives_the_organizations_key_to_a_server_that_signs_in_with_it(
        monkeypatch: pytest.MonkeyPatch) -> None:
    github = {"server_id": "github", "publisher": "platform", "name": "GitHub", "remote": False,
              "newest": {"version": "g1", "auth": "key", "org_key": True, "choices": [],
                         "floor": {"visibility": "user", "lifecycle_duration": "permanent"},
                         "tools": [{"name": "get_me"}]}, "installed": None}
    sent: List[Dict[str, Any]] = []

    def fake(method: str, url: str, **kwargs: Any) -> _Resp:
        sent.append({"method": method, "json": kwargs.get("json")})
        return _Resp({"servers": [github]} if method == "GET" else {**github, "installed": {"version": "g1"}})

    monkeypatch.setattr("motet_sdk.cli.mcp.api_request", fake)
    monkeypatch.setattr("motet_sdk.cli.mcp.get_api_headers", lambda: {})
    listed = CliRunner().invoke(mcp_group, ["gallery", "list", "--api-url", "http://x"])
    assert "signs in with your organization's key" in listed.output
    refused = CliRunner().invoke(mcp_group, ["gallery", "add", "github", "--yes", "--api-url", "http://x"])
    assert refused.exit_code != 0 and "--key" in refused.output
    out = CliRunner().invoke(mcp_group, ["gallery", "add", "github", "--key-stdin", "--yes", "--api-url", "http://x"],
                             input="github_pat_x\n")
    assert out.exit_code == 0, out.output
    assert [c for c in sent if c["method"] == "PUT"][-1]["json"]["key"] == "github_pat_x"
