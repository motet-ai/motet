"""
Motet - MCP Server Gallery Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-08

Description:
    The gallery lists the mcp packages other publishers open to an
    organization, the operator's first, with the newest version's tools as
    review shows them, its floor and the scopes it allows; never the
    organization's own servers or a package not open to it. An install
    carries its review (the tools turned off, the instance scope): the
    projection leaves the tools off out and the instance's hold refuses
    them. A publisher's newer version shows as an update with what its
    tools changed against the review. A review that names a tool the
    version does not list, or a scope wider than its floor, is refused;
    an install with a review carries it and is pinned to its version. A
    call the MCP client finds is to a server the organization has not
    installed is answered with a notice and where to install it. Each
    server carries the seat classes the organization may run it in, from
    the version's minimum up to its plan's largest (the platform's own
    held to no plan).

Dependencies:
    - pytest
    - motet.core.mcp.gallery: the module under test
    - motet.core.bundles.bundle_registry / mcp_installs: packages, installs and the projection
    - tests.fixtures.memory_redis: the store

Usage:
    pytest tests/unit/core/mcp/test_gallery.py -q
"""

from __future__ import annotations

from typing import Any, Dict, List

import pytest

from motet.core.bundles import bundle_registry as registry
from motet.core.bundles import mcp_installs
from motet.core.mcp import gallery
from motet.core.mcp.tool_review import review_for_installed
from tests.fixtures.memory_redis import MemoryRedis

pytestmark = pytest.mark.unit

PINNED = "localhost:5050/motet-mcp-playwright@sha256:" + "ab" * 32
PLAYWRIGHT = {"transport": "stdio", "exec_image": PINNED, "command": "start", "visibility": "user",
              "lifecycle_duration": "conversation", "state_model": "stateful",
              "presentation": {"display_name": "Browser"}}
WEATHER = {"transport": "stdio", "exec_image": PINNED, "command": "mcp-weather", "visibility": "project",
           "lifecycle_duration": "permanent"}


def _tool(name: str, schema: Dict[str, Any] | None = None, read_only: bool = False) -> Dict[str, Any]:
    tool = {"name": name, "description": f"{name} things", "inputSchema": schema or {"type": "object"}}
    if read_only:
        tool["annotations"] = {"readOnlyHint": True}
    return tool


def _publish(redis: MemoryRedis, owner: str, name: str, version: str, server: Dict[str, Any],
             tools: List[Dict[str, Any]], available_to: List[str]) -> None:
    catalog = {"type": "mcp", "namespace": name, "server": dict(server),
               "server_tools": {"tools": tools, "version": f"{version}:sha256:{'ab' * 32}:2"}}
    registry.publish_package(redis, owner=owner, name=name, bundle_version=version, artifact_bytes=None,
                             catalog=catalog, mode=registry.MODE_HOT, available_to=available_to)


@pytest.fixture
def redis(monkeypatch: pytest.MonkeyPatch) -> MemoryRedis:
    store = MemoryRedis()
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", lambda *a, **k: store)
    mcp_installs._cache.clear()
    return store


def test_the_gallery_lists_what_other_publishers_open_to_the_organization(redis: MemoryRedis) -> None:
    _publish(redis, "platform", "playwright", "v1", PLAYWRIGHT, [_tool("browser_navigate"),
                                                                 _tool("browser_snapshot", read_only=True)], ["*"])
    _publish(redis, "vendor", "weather", "w1", WEATHER, [_tool("get_daily")], ["acme"])
    _publish(redis, "vendor", "secret", "s1", WEATHER, [_tool("x")], ["globex"])
    _publish(redis, "acme", "own", "o1", WEATHER, [_tool("y")], [])
    listed = gallery.gallery("acme")
    assert [(s["server_id"], s["publisher"]) for s in listed] == [("playwright", "platform"), ("weather", "vendor")]
    browser = listed[0]
    assert browser["name"] == "Browser" and browser["installed"] is None
    assert [t["name"] for t in browser["newest"]["tools"]] == ["browser_navigate", "browser_snapshot"]
    assert browser["newest"]["choices"] == [{"visibility": "user", "lifecycle_duration": "conversation"}]
    assert len(listed[1]["newest"]["choices"]) == 6
    # One server read on its own is what the gallery lists; one not open to the organization, or its own, is none.
    assert [gallery.gallery_server("acme", s["server_id"]) for s in listed] == listed
    assert gallery.gallery_server("acme", "secret") is None and gallery.gallery_server("acme", "own") is None


def test_an_installs_review_leaves_its_tools_off_out_and_the_hold_refuses_them(redis: MemoryRedis) -> None:
    _publish(redis, "platform", "playwright", "v1", PLAYWRIGHT, [_tool("browser_navigate"), _tool("browser_close")],
             ["*"])
    registry.install_package(redis, tenant_id="acme", publisher="platform", name="playwright", bundle_version="v1",
                             tools_off=["browser_close"], follow="pin")
    mcp_installs.publish_installed(redis, "acme")
    entry = mcp_installs.installed_mcp_service("acme", "playwright")
    assert [t["name"] for t in entry["tools"]] == ["browser_navigate"] and entry["tools_off"] == ["browser_close"]
    assert review_for_installed(entry)["off"] == ["browser_close"]
    mine = gallery.gallery_server("acme", "playwright")["installed"]
    assert mine == {"version": "v1", "instance": {}, "tools_off": ["browser_close"], "approve": [], "follow": "pin",
                    "update": None, "trust_changes": False, "questions": True, "changes": None}


def test_a_newer_version_is_an_update_with_what_it_changed_against_the_review(redis: MemoryRedis) -> None:
    _publish(redis, "platform", "playwright", "v1", PLAYWRIGHT, [_tool("browser_navigate"), _tool("browser_close")],
             ["*"])
    registry.install_package(redis, tenant_id="acme", publisher="platform", name="playwright", bundle_version="v1",
                             tools_off=["browser_close"], follow="pin")
    _publish(redis, "platform", "playwright", "v2", PLAYWRIGHT,
             [_tool("browser_navigate", {"type": "object", "properties": {"url": {"type": "string"}}}),
              _tool("browser_close"), _tool("browser_pdf")], ["*"])
    update = gallery.gallery_server("acme", "playwright")["installed"]["update"]
    assert update == {"version": "v2", "changes": {"new": ["browser_pdf"], "schema_changed": ["browser_navigate"]}}


def test_a_review_names_only_the_versions_tools_and_a_scope_within_its_floor(redis: MemoryRedis) -> None:
    catalog = {"server": PLAYWRIGHT, "server_tools": {"tools": [_tool("browser_navigate")]}}
    assert gallery.review_problem(catalog, tools_off=["browser_navigate"], instance={}) == ""
    assert "lists no nope" in gallery.review_problem(catalog, tools_off=["nope"], instance={})
    assert "shared more widely" in gallery.review_problem(
        catalog, tools_off=[], instance={"visibility": "tenant", "lifecycle_duration": "conversation"})


def test_an_install_with_a_review_carries_it_and_is_pinned(redis: MemoryRedis) -> None:
    from types import SimpleNamespace

    from motet.core.bundles.bundle_registry_ops import _install_published
    from motet.core.bundles.deploy_models import BundleTargeting, McpInstallReview

    _publish(redis, "platform", "weather", "w1", WEATHER, [_tool("get_daily"), _tool("get_alerts")], ["*"])
    review = McpInstallReview(instance={"visibility": "user", "lifecycle_duration": "idle_timeout"},
                              tools_off=["get_alerts"])
    _install_published(redis, SimpleNamespace(principal_id="admin", command_id="c1"), bundle_id="weather",
                       bundle_version="w1", targeting=BundleTargeting(tenant_ids=["acme"]), publisher="platform",
                       mcp_review=review)
    install = registry.get_install(redis, "acme", "weather")
    assert (install.instance, install.tools_off, install.follow) == (
        {"visibility": "user", "lifecycle_duration": "idle_timeout"}, ["get_alerts"], "pin")


def test_the_answer_to_a_call_of_an_uninstalled_server_says_where_to_install_it() -> None:
    answer = gallery.not_installed_answer("mcp.google_workspace.search_docs", "Acme")
    assert answer["not_installed"] is True and answer["display_name"] == "Google Workspace"
    assert answer["service_id"] == "google_workspace" and answer["gallery_url"] == "/manage/acme/tools/mcp-servers"
    assert "Gallery" in answer["message"] and "mcp.google_workspace.search_docs" in answer["message"]
    assert gallery.find_not_installed({"status": "success", "result": answer}) == answer
    assert gallery.find_not_installed({"status": "success", "result": {"content": []}}) is None


def test_an_mcp_call_the_client_finds_not_installed_is_answered_and_others_dispatch(
        monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    from motet.core.commands.builtin import tool as tool_mod
    from motet.core.mcp.client import ServerNotInstalled

    calls: List[str] = []

    def dispatch(data: Any, motet: Any) -> Dict[str, Any]:
        calls.append(data.tool_name)
        if data.tool_name.startswith("mcp.github."):
            raise ServerNotInstalled("github")
        return {"tool_name": data.tool_name, "result": {"content": []}, "executed": True}

    monkeypatch.setattr(tool_mod, "_execute_mcp_tool_via_motet", dispatch)
    answered = tool_mod._execute_mcp_tool(SimpleNamespace(tool_name="mcp.github.search_repositories"), None)
    assert answered["not_installed"] is True and answered["service_id"] == "github"
    ran = tool_mod._execute_mcp_tool(SimpleNamespace(tool_name="mcp.playwright.browser_navigate"), None)
    assert ran["executed"] is True and calls == ["mcp.github.search_repositories", "mcp.playwright.browser_navigate"]


def test_a_package_that_reads_the_organizations_key_says_so() -> None:
    takes = gallery.takes_org_key
    assert takes("github", {"auth": {"type": "api_key", "credential_keys": ["github_personal_token",
                                                                             "mcp_server:github:key"]}})
    assert not takes("github", {"auth": {"type": "api_key", "credential_keys": ["github_personal_token"]}})
    assert not takes("weather", {"auth": {"type": "api_key", "credential_keys": ["mcp_server:github:key"]}})
    assert not takes("playwright", {})


def test_the_operators_github_acts_as_each_person_and_installing_it_asks_for_no_key() -> None:
    from pathlib import Path

    import yaml

    from motet.core.mcp.server_config import MCPInstanceConfig
    from motet.core.security.vault_mcp_integration import credential_mapping_for, person_entry

    root = Path(__file__).resolve().parents[4]
    services = yaml.safe_load((root / "config" / "operator_mcp_servers.yaml").read_text())["services"]
    github = next(s for s in services if s.get("service_id") == "github")
    assert (github["auth"]["entry"], github["auth"]["from"], github["visibility"]) == ("github", "person", "user")
    assert "credential_keys" not in github["auth"] and "vault_credential_key" not in github["auth"]
    assert not gallery.takes_org_key("github", github) and gallery.person_entry_id(github) == "github"
    assert gallery.person_entry_id({"auth": {"type": "oauth2"}}) == "" and gallery.person_entry_id({}) == ""
    # It signs in with each person's own token, not a key the organization gives.
    assert gallery.sign_in_kind(github) == "token"
    assert gallery.sign_in_kind({"auth": {"type": "api_key", "credential_keys": ["mcp_server:x:key"]}}) == "key"
    assert gallery.sign_in_kind({"auth": {"type": "oauth2"}}) == "oauth" and gallery.sign_in_kind({}) == "none"
    # It reads no vault key of its own (none to fall back to), and its config loads.
    assert credential_mapping_for("github", github["auth"]).credential_keys == []
    assert person_entry("github", github["auth"]) == "github"
    loaded = MCPInstanceConfig(**github)
    assert (loaded.auth.entry, loaded.auth.entry_from, loaded.auth.env_var) == (
        "github", "person", "GITHUB_PERSONAL_ACCESS_TOKEN")


def test_a_servers_name_is_its_presentations_then_its_sign_ins_then_its_id() -> None:
    assert gallery.display_name("github", {"auth": {"display_name": "GitHub"}}) == "GitHub"
    assert gallery.display_name("x", {"presentation": {"display_name": "X Tool"}, "auth": {"display_name": "Y"}}) == "X Tool"
    assert gallery.display_name("google_workspace", {}) == "Google Workspace"


def test_the_gallery_offers_the_seat_classes_from_the_versions_minimum_up_to_the_plan(
        redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.bundles import seat_settings

    monkeypatch.setattr(seat_settings, "plan_caps", lambda tenant, domain=None: seat_settings.PlanCaps("medium"))
    _publish(redis, "platform", "playwright", "v1", PLAYWRIGHT, [_tool("browser_navigate")], ["*"])
    registry.publish_package(
        redis, owner="vendor", name="weather", bundle_version="w1", artifact_bytes=None, mode=registry.MODE_HOT,
        available_to=["acme"], catalog={"type": "mcp", "namespace": "weather", "server": dict(WEATHER),
                                        "resources": {"min_size": "medium"},
                                        "server_tools": {"tools": [_tool("get_daily")], "version": "w1"}})
    browser, weather = gallery.gallery("acme")
    assert (browser["size_classes"], browser["plan_max_size_class"]) == (["small", "medium"], "medium")
    assert weather["size_classes"] == ["medium"] and weather["newest"]["size_class"] == "medium"
    assert gallery.gallery_server("acme", "weather") == weather
    # The platform's own servers are held to no plan.
    assert seat_settings.mcp_size_choice("platform") == {"size_classes": ["small", "medium", "large"],
                                                         "plan_max_size_class": "xlarge"}
