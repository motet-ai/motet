"""
Motet - Tests: the tool list a worker registers for an MCP server

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    The MCP watcher registers a server's effective tool list: the
    organization's view for the installed version (what a running shared
    instance listed) when there is one, else the list the version's
    publish stored. The view is held to the install's review as it is
    read, and a ``service_ready`` signal drops the server's tools and
    registers them again from fresh state.

Dependencies:
    - tests.fixtures.memory_redis: an in-memory Valkey behind the redis manager
    - motet.core.workers.mcp_watcher: ``_stored_tool_list`` and the signal handler
    - motet.core.mcp.tool_lists: the organization's view

Usage:
    pytest tests/unit/workers/test_mcp_watcher_effective_list.py -q

Notes:
    - The tenant's installed servers are a dict the test changes; no
      watcher thread runs.
"""

from __future__ import annotations

from typing import Any, Dict, List
from unittest.mock import Mock

import pytest

from motet.core.mcp import tool_lists
from motet.core.tools.registry import ToolRegistry
from motet.core.workers import mcp_watcher as mcp
from tests.fixtures.memory_redis import MemoryRedis, pin_redis_manager

pytestmark = pytest.mark.unit

CONFIG = {"transport": "stdio", "command": "srv", "exec_image": f"srv@sha256:{'ab' * 32}",
          "bundle_publisher": "platform", "bundle_version": "v1", "visibility": "project"}


def _tool(name: str, description: str = "does it") -> Dict[str, Any]:
    return {"name": name, "description": description, "inputSchema": {"type": "object"}}


@pytest.fixture
def installed(monkeypatch: pytest.MonkeyPatch) -> Dict[str, Dict[str, Any]]:
    pin_redis_manager(monkeypatch, MemoryRedis())
    entries: Dict[str, Dict[str, Any]] = {
        "srv": {"config": dict(CONFIG), "tools": [_tool("a"), _tool("b")], "list_version": "v1:x:2"}}
    monkeypatch.setattr("motet.core.bundles.mcp_installs.installed_mcp_services", lambda tenant, **_k: entries)
    monkeypatch.setattr("motet.core.workers.worker_assignment.assigned_product_tenant_id", lambda: "acme")
    monkeypatch.setattr("motet.core.mcp.client.get_motet_mcp_client", lambda: Mock())
    monkeypatch.setattr(mcp, "_update_watcher_readiness", lambda *_a: None)
    return entries


def _view(tools: Any, version: str = "") -> None:
    tool_lists.store_tool_view("srv", version or tool_lists.service_version(CONFIG), tools,
                                           tenant_id="acme")


def _effective() -> List[str]:
    found = mcp._stored_tool_list("srv", mcp._load_services_config()["srv"], "worker1")
    return [t["name"] for t in found or []]


def test_with_no_view_the_installed_list_registers(installed: Dict[str, Dict[str, Any]]) -> None:
    assert _effective() == ["a", "b"]


def test_the_organizations_view_for_the_installed_version_is_what_registers(
        installed: Dict[str, Dict[str, Any]]) -> None:
    _view([_tool("a")])  # the running server no longer lists b
    assert _effective() == ["a"]
    _view(None)  # a cleared view
    assert _effective() == ["a", "b"]
    _view([_tool("a")], version="another-version")  # a view of another version says nothing about this one
    assert _effective() == ["a", "b"]


def test_a_view_is_held_to_the_review_unless_the_organization_trusts_the_server(
        installed: Dict[str, Dict[str, Any]]) -> None:
    installed["srv"]["tools_off"] = ["c"]
    _view([_tool("a", "the server's words"), _tool("c"), _tool("d")])
    # Held to its review: only reviewed names, whatever a view holds.
    assert _effective() == ["a"]
    # Trusted to change: everything the server lists but the tools turned off.
    installed["srv"]["trust_changes"] = True
    assert _effective() == ["a", "d"]


def test_a_server_with_one_instance_per_person_registers_its_installed_list(
        installed: Dict[str, Dict[str, Any]]) -> None:
    installed["srv"]["config"]["visibility"] = "user"
    installed["srv"]["trust_changes"] = True
    tool_lists.store_tool_view("srv", tool_lists.service_version(installed["srv"]["config"]),
                                           [_tool("a"), _tool("mine_alone")], tenant_id="acme", principal_id="u1")
    assert _effective() == ["a", "b"]  # a person's view is that person's: it is never what workers register


def test_the_signal_drops_the_servers_tools_and_registers_the_effective_list_again(
        installed: Dict[str, Dict[str, Any]]) -> None:
    registry = ToolRegistry()
    generation = mcp._current_watcher_generation()
    registered: set = set()
    signal = {"type": "message", "data": b"service_ready:srv"}

    mcp._handle_pubsub_message(signal, registry, "worker1", registered, set(), generation=generation)
    assert sorted(registry.get_all_tool_names()) == ["mcp.srv.a", "mcp.srv.b"]

    # A worker stored what the running server lists now, and the platform announced it.
    installed["srv"]["trust_changes"] = True
    _view([_tool("a", "new words"), _tool("d")])
    mcp._handle_pubsub_message(signal, registry, "worker1", registered, set(), generation=generation)
    assert sorted(registry.get_all_tool_names()) == ["mcp.srv.a", "mcp.srv.d"]
    assert registry.get("mcp.srv.a").description == "new words" and registered == {"srv"}

    # Every tool gone: nothing of the server stays registered.
    _view([])
    mcp._handle_pubsub_message(signal, registry, "worker1", registered, set(), generation=generation)
    assert registry.get_all_tool_names() == [] and registered == set()
