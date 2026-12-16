"""
Motet - Per-User MCP Tool Filter Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    Where a turn chooses tools, a service's tools the user's own server did
    not list are hidden for services the user has a current view of:
    the filter itself, tools_search's lexical results, tool_call's refusal and
    the schema exporter's resident tools. A view of another version, another
    user, another project, a non-MCP tool and a context with no user change
    nothing; views that cannot be read offer no MCP tool.

Dependencies:
    - motet.core.mcp.user_tool_views: the filter
    - motet.core.mcp.tool_lists: the user's views (an in-memory Valkey here)

Usage:
    pytest tests/unit/core/mcp/test_user_tool_views.py -q

Notes:
    - The catalog the versions come from is the watcher's loaded config,
      patched to two services.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from motet.core.mcp import tool_lists, user_tool_views
from motet.core.tools.registry import ToolRegistry
from motet.core.workers import mcp_watcher

PINNED = "localhost:5050/motet-mcp-github@sha256:" + "ab" * 32
GITHUB = {"service_id": "github", "command": "github-mcp-server", "args": ["stdio"], "visibility": "user",
          "exec_image": PINNED, "bundle_publisher": "platform", "bundle_version": "github-v1"}
ZOOM = {"service_id": "zoom", "command": "zoom-mcp", "visibility": "user",
        "exec_image": PINNED, "bundle_publisher": "platform", "bundle_version": "zoom-v1"}


@pytest.fixture()
def views(monkeypatch: pytest.MonkeyPatch) -> Any:
    from tests.fixtures.memory_redis import MemoryRedis, pin_redis_manager

    client = MemoryRedis()
    pin_redis_manager(monkeypatch, client)
    monkeypatch.setattr(
        mcp_watcher,
        "_load_services_config",
        lambda fresh=False: {sid: {"catalog": entry} for sid, entry in (("github", GITHUB), ("zoom", ZOOM))},
    )
    user_tool_views.clear_cache()
    tool_lists.store_tool_view("github", tool_lists.service_version(GITHUB), [{"name": "list_repos"}],
                               tenant_id="acme", principal_id="u1")
    tool_lists.store_tool_view("zoom", "an-older-version", [], tenant_id="acme", principal_id="u1")
    yield client
    user_tool_views.clear_cache()


def _ctx(principal: str = "u1", tenant: str = "acme", project: str = "") -> SimpleNamespace:
    return SimpleNamespace(tenant_id=tenant, principal_id=principal, project_id=project)


def test_only_the_tools_the_users_server_lists_pass_for_a_service_with_a_current_view(views) -> None:
    flt = user_tool_views.user_tool_filter("acme", "u1")
    assert flt.permits("mcp.github.list_repos")
    assert not flt.permits("mcp.github.delete_repo")
    assert flt.permits("mcp.zoom.create_meeting")  # its view is for another version
    assert flt.permits("mcp.weather.forecast") and flt.permits("core.current_time")


def test_another_user_and_a_context_without_a_user_are_not_filtered(views) -> None:
    assert user_tool_views.tool_offered_to_user("mcp.github.delete_repo", _ctx(principal="u2"))
    assert user_tool_views.tool_offered_to_user("mcp.github.delete_repo", _ctx(principal="system"))
    assert user_tool_views.tool_offered_to_user("mcp.github.delete_repo", None)


def test_a_view_is_one_projects(views) -> None:
    """The user's server in another project is another instance: its listing says nothing about this one."""
    assert not user_tool_views.tool_offered_to_user("mcp.github.delete_repo", _ctx())
    assert user_tool_views.tool_offered_to_user("mcp.github.delete_repo", _ctx(project="staging"))
    tool_lists.store_tool_view("github", tool_lists.service_version(GITHUB), [{"name": "delete_repo"}],
                               tenant_id="acme", principal_id="u1", project_id="staging")
    user_tool_views.clear_cache()
    assert user_tool_views.tool_offered_to_user("mcp.github.delete_repo", _ctx(project="staging"))
    assert not user_tool_views.tool_offered_to_user("mcp.github.list_repos", _ctx(project="staging"))
    assert user_tool_views.tool_offered_to_user("mcp.github.list_repos", _ctx())


def test_views_that_cannot_be_read_offer_no_mcp_tools(views, monkeypatch) -> None:
    def _down(*_a: Any, **_k: Any) -> Any:
        raise ConnectionError("valkey down")

    monkeypatch.setattr(views, "pipeline", _down)
    user_tool_views.clear_cache()
    assert not user_tool_views.tool_offered_to_user("mcp.github.list_repos", _ctx())
    assert user_tool_views.tool_offered_to_user("core.current_time", _ctx())


def test_items_not_offered_are_dropped(views) -> None:
    items = [{"name": "mcp.github.list_repos"}, {"name": "mcp.github.delete_repo"}, {"name": "core.current_time"}]
    kept = user_tool_views.drop_tools_not_offered_to_user(items, _ctx())
    assert [i["name"] for i in kept] == ["mcp.github.list_repos", "core.current_time"]


def test_tool_call_refuses_a_tool_the_users_server_does_not_offer(views, monkeypatch) -> None:
    from motet.core.tools.builtin import tool_call

    monkeypatch.setattr(tool_call, "get_motet_context_optional", lambda: _ctx())
    out = tool_call.run(registry=SimpleNamespace(get=lambda name: None), params={"tool_name": "mcp.github.delete_repo"})
    assert out.get("success") is False or out.get("status") == "error"
    assert "not offered to this user" in str(out)


def test_the_schema_exporter_drops_them_after_its_shared_cache(views, monkeypatch) -> None:
    from motet.core.commands import decorator
    from motet.core.tools.schema_exporter import CanonicalToolSchema, ToolSchemaExporter

    tools = [
        CanonicalToolSchema(name="mcp.github.list_repos", description="", json_schema={}),
        CanonicalToolSchema(name="mcp.github.delete_repo", description="", json_schema={}),
    ]
    monkeypatch.setattr(decorator, "get_motet_context", lambda: _ctx())
    assert [t.name for t in ToolSchemaExporter(ToolRegistry())._offered_to_user(tools)] == ["mcp.github.list_repos"]
    monkeypatch.setattr(decorator, "get_motet_context", lambda: _ctx(principal="u2"))
    assert len(ToolSchemaExporter(ToolRegistry())._offered_to_user(tools)) == 2


def test_the_schema_exporter_shows_a_tool_with_the_users_own_parameters(views, monkeypatch) -> None:
    """The allowed values of the user's account reach that user's model and nobody else's."""
    from motet.core.commands import decorator
    from motet.core.tools.schema_exporter import CanonicalToolSchema, ToolSchemaExporter

    stored = {"type": "object", "properties": {"repo": {"type": "string", "description": "A repository"},
                                               "user_email": {"type": "string"}}, "required": ["repo"]}
    mine = {"type": "object", "properties": {"repo": {"type": "string", "description": "A repository",
                                                      "enum": ["ada/notes", "ada/site"]},
                                             "user_email": {"type": "string"}}, "required": ["repo"]}
    tool_lists.store_tool_view("github", tool_lists.service_version(GITHUB),
                               [{"name": "list_repos", "inputSchema": mine}, {"name": "same", "inputSchema": stored}],
                               tenant_id="acme", principal_id="u1")
    user_tool_views.clear_cache()
    exporter = ToolSchemaExporter(ToolRegistry())
    shared = exporter._extract_json_schema({"inputSchema": stored})
    tools = [CanonicalToolSchema(name="mcp.github.list_repos", description="lists", json_schema=shared),
             CanonicalToolSchema(name="mcp.github.same", description="same", json_schema=shared),
             CanonicalToolSchema(name="core.current_time", description="", json_schema={})]

    monkeypatch.setattr(decorator, "get_motet_context", lambda: _ctx())
    shown = {t.name: t for t in exporter._offered_to_user(tools)}
    assert shown["mcp.github.list_repos"].json_schema["properties"]["repo"]["enum"] == ["ada/notes", "ada/site"]
    assert shown["mcp.github.list_repos"].description == "lists"
    # Every parameter is shown as the user's server lists it: the model fills it.
    assert shown["mcp.github.list_repos"].json_schema["properties"]["user_email"] == {"type": "string"}
    # A tool listed as the service stores it, and a non-MCP tool, are the shared objects.
    assert shown["mcp.github.same"] is tools[1] and shown["core.current_time"] is tools[2]
    assert "enum" not in tools[0].json_schema["properties"]["repo"]  # the shared export is not changed

    monkeypatch.setattr(decorator, "get_motet_context", lambda: _ctx(principal="u2"))
    assert exporter._offered_to_user(tools) == tools


def test_an_unreadable_view_offers_no_mcp_tools(monkeypatch) -> None:
    """A view read error hides and refuses the user's MCP tools instead of passing every one."""
    from motet.core.commands import decorator
    from motet.core.tools.schema_exporter import CanonicalToolSchema, ToolSchemaExporter

    def _boom(tenant_id: Any, principal_id: Any, project_id: Any = None) -> Any:
        raise ConnectionError("valkey down")

    monkeypatch.setattr(user_tool_views, "user_tool_filter", _boom)
    assert not user_tool_views.tool_offered_to_user("mcp.github.list_repos", _ctx())
    assert user_tool_views.tool_offered_to_user("core.current_time", _ctx())
    items = [{"name": "mcp.github.list_repos"}, {"name": "core.current_time"}]
    assert [i["name"] for i in user_tool_views.drop_tools_not_offered_to_user(items, _ctx())] == ["core.current_time"]

    tools = [CanonicalToolSchema(name="mcp.github.list_repos", description="", json_schema={}),
             CanonicalToolSchema(name="core.current_time", description="", json_schema={})]
    monkeypatch.setattr(decorator, "get_motet_context", lambda: _ctx())
    assert [t.name for t in ToolSchemaExporter(ToolRegistry())._offered_to_user(tools)] == ["core.current_time"]


def test_the_schema_exporter_outside_a_command_drops_nothing(monkeypatch) -> None:
    from motet.core.commands import decorator
    from motet.core.tools.schema_exporter import CanonicalToolSchema, ToolSchemaExporter

    def _no_context() -> Any:
        raise RuntimeError("MotetContext not available")

    monkeypatch.setattr(decorator, "get_motet_context", _no_context)
    tools = [CanonicalToolSchema(name="mcp.github.list_repos", description="", json_schema={})]
    assert ToolSchemaExporter(ToolRegistry())._offered_to_user(tools) == tools
