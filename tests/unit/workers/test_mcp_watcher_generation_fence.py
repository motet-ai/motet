"""
Motet - MCP Watcher Generation Fence Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    Unit tests for the MCP watcher generation fence: ``stop_mcp_watcher``
    bumps the watcher generation, and discovery work captured under an
    older generation is discarded instead of registering tools. This is
    what stops discovery threads that outlive a stop — including threads
    frozen inside a VM snapshot and woken in a restored clone — from
    registering tools or retrying against dead streams after a restart
    clears the stop event. A service's tools are read as data: no server
    is asked for them.

Dependencies:
    - motet.core.workers.mcp_watcher: generation state and
      discovery entry points

Usage:
    pytest tests/unit/workers/test_mcp_watcher_generation_fence.py -q

Notes:
    - No Redis client or watcher thread; discovery internals are patched.
    - Registration goes to a real ToolRegistry, or a Mock where the test
      asserts nothing registers.
"""

from __future__ import annotations

from unittest.mock import Mock

import pytest

from motet.core.tools.registry import ToolRegistry
from motet.core.workers import mcp_watcher as mcp


@pytest.fixture(autouse=True)
def _quiet_watcher_state():
    """Leave global watcher state as we found it."""
    started_pid = mcp._mcp_watcher_started_pid
    yield
    mcp._mcp_watcher_started_pid = started_pid
    mcp._mcp_watcher_stop.clear()


def test_stop_bumps_generation() -> None:
    before = mcp._current_watcher_generation()
    mcp.stop_mcp_watcher()
    assert mcp._current_watcher_generation() == before + 1


def test_stale_generation_detection() -> None:
    current = mcp._current_watcher_generation()
    assert not mcp._watcher_generation_stale(current)
    assert not mcp._watcher_generation_stale(None)  # legacy callers unfenced
    assert mcp._watcher_generation_stale(current - 1)


def test_stale_discovery_aborts_before_list_tools(monkeypatch) -> None:
    """A fenced thread must not even load config or issue list_tools."""
    boom = Mock(side_effect=AssertionError("config load must not run"))
    monkeypatch.setattr(mcp, "_load_services_config", boom)

    stale = mcp._current_watcher_generation() - 1
    count = mcp._discover_and_register_tools_for_service(
        "zoom", Mock(), "worker1", generation=stale
    )

    assert count == 0
    boom.assert_not_called()


def test_generation_bumped_mid_flight_discards_result(monkeypatch) -> None:
    """A stop while the stored list is being read orphans what was read."""
    monkeypatch.setattr(
        mcp,
        "_load_services_config",
        lambda fresh=False: {"zoom": {"visibility": "project", "lifecycle_duration": "permanent"}},
    )

    generation = mcp._current_watcher_generation()

    def _stored(*_args):
        # Simulate quiesce/snapshot happening during the read.
        mcp.stop_mcp_watcher()
        return [{"name": "echo", "description": "echo"}]

    monkeypatch.setattr(mcp, "_stored_tool_list", _stored)
    monkeypatch.setattr("motet.core.mcp.client.get_motet_mcp_client", lambda: Mock())

    registry = Mock()
    count = mcp._discover_and_register_tools_for_service(
        "zoom", registry, "worker1", generation=generation
    )

    assert count == 0
    registry.register_many.assert_not_called()


def test_current_generation_registers_normally(monkeypatch) -> None:
    monkeypatch.setattr(
        mcp,
        "_load_services_config",
        lambda fresh=False: {"zoom": {"visibility": "project", "lifecycle_duration": "permanent",
                                      "installed_tools": [{"name": "echo", "description": "echo"}]}},
    )
    monkeypatch.setattr("motet.core.workers.worker_assignment.assigned_product_tenant_id", lambda: None)
    client = Mock()
    monkeypatch.setattr("motet.core.mcp.client.get_motet_mcp_client", lambda: client)

    registry = ToolRegistry()
    count = mcp._discover_and_register_tools_for_service(
        "zoom", registry, "worker1", generation=mcp._current_watcher_generation()
    )

    assert count == 1
    assert registry.get_all_tool_names() == ["mcp.zoom.echo"]
    client.list_tools.assert_not_called()


def test_parallel_discover_passes_generation(monkeypatch) -> None:
    seen: list[int | None] = []

    def _fake_discover(sid, registry, worker_id, generation=None):
        seen.append(generation)
        return 1

    monkeypatch.setattr(
        mcp, "_discover_and_register_tools_for_service", _fake_discover
    )

    registered: set[str] = set()
    mcp._discover_services_parallel(
        ["a", "b", "c"],
        object(),
        "worker1",
        registered,
        set(),
        phase="catchup",
        generation=42,
    )

    assert seen == [42, 42, 42]
    assert registered == {"a", "b", "c"}


def test_a_service_with_nothing_stored_registers_nothing_and_asks_no_server(monkeypatch) -> None:
    """A server's tools are read as data: with no stored list and no view, nothing registers and no server is asked."""
    config = {"service_id": "zoom", "command": "zoom-mcp", "visibility": "project", "lifecycle_duration": "permanent",
              "bundle_publisher": "platform", "bundle_version": "zoom-v1"}
    monkeypatch.setattr(mcp, "_load_services_config", lambda fresh=False: {"zoom": config})
    monkeypatch.setattr("motet.core.workers.worker_assignment.assigned_product_tenant_id", lambda: None)
    client = Mock()
    monkeypatch.setattr("motet.core.mcp.client.get_motet_mcp_client", lambda: client)

    count = mcp._discover_and_register_tools_for_service(
        "zoom", ToolRegistry(), "worker1", generation=mcp._current_watcher_generation()
    )

    assert count == 0
    client.list_tools.assert_not_called()


def test_the_watchers_loaded_config_keys_the_same_version_the_server_model_names(monkeypatch, tmp_path) -> None:
    """dev-ovh 2026-10-06: the loader renamed command to endpoint and dropped base_url and port,
    so every worker missed every stored list and timed out against discovery instances that were gone."""
    from motet.core.mcp import tool_lists
    from motet.core.mcp.server_config import MCPInstanceConfig, normalize_server_config_dict

    entry = {
        "service_id": "everything_http_test",
        "transport": "http",
        "command": "node",
        "args": ["dist/index.js", "streamableHttp"],
        "env": {"PORT": "3301"},
        "base_url": "http://127.0.0.1:3301/mcp",
        "port": 3301,
        "start_server": True,
        "exec_image": "registry.example/everything:1",
        "visibility": "project",
        "bundle_publisher": "platform",
        "bundle_version": "everything-v1",
    }
    # An installed server's definition, as the platform's projection holds it.
    installed = {"everything_http_test": {"config": {k: v for k, v in entry.items() if k != "service_id"},
                                          "tools": [{"name": "stored"}], "list_version": "x"}}
    monkeypatch.setattr("motet.core.bundles.mcp_installs.installed_mcp_services", lambda tenant, **_k: installed)
    monkeypatch.setattr("motet.core.workers.worker_assignment.assigned_product_tenant_id", lambda: "acme")

    loaded = mcp._load_services_config()["everything_http_test"]
    server_model = MCPInstanceConfig(**normalize_server_config_dict("everything_http_test", dict(entry)))
    seen = {}

    def _load(service_id, version, *, tenant_id=None, principal_id=None):
        seen.update(version=version, tenant_id=tenant_id)
        return None

    monkeypatch.setattr(tool_lists, "load_tool_view_sync", _load)

    # The organization's view is asked for under the version the server's model names; with none, the stored list.
    assert mcp._stored_tool_list("everything_http_test", loaded, "worker1") == [{"name": "stored"}]
    assert seen == {"version": tool_lists.service_version(server_model), "tenant_id": "acme"}


TOOL = {"name": "echo", "description": "echo", "inputSchema": {"type": "object"}}


def _installed(*tools: str) -> dict:
    return {"zoom": {"service_id": "zoom", "command": "zoom-mcp", "visibility": "project",
                     "lifecycle_duration": "permanent",
                     "installed_tools": [{**TOOL, "name": name} for name in tools]}}


def test_a_server_is_ready_as_soon_as_it_is_installed(monkeypatch) -> None:
    """The installed list is the ready list: a server's seat starts on its first call."""
    monkeypatch.setattr(mcp, "_load_configured_service_ids", lambda: ["zoom", "weather"])
    assert mcp._ready_service_ids() == {"zoom", "weather"}
    monkeypatch.setattr(mcp, "_load_configured_service_ids", lambda: [])
    assert mcp._ready_service_ids() == set()


def test_an_announced_change_registers_the_new_versions_tools_and_drops_the_old(monkeypatch) -> None:
    monkeypatch.setattr(mcp, "_update_watcher_readiness", lambda *a, **k: None)
    reads = []
    held = {"now": _installed("echo", "old_tool")}

    def _load(fresh=False):
        reads.append(fresh)
        return held["now"]

    monkeypatch.setattr(mcp, "_load_services_config", _load)
    registry, registered, configured = ToolRegistry(), set(), set()
    generation = mcp._current_watcher_generation()

    def _signal(text: str) -> None:
        mcp._handle_pubsub_message({"type": "message", "data": text.encode()}, registry, "worker1", registered,
                                   configured, generation=generation)

    _signal("service_ready:zoom")
    assert registry.get("mcp.zoom.old_tool") is not None and registered == {"zoom"}
    held["now"] = _installed("echo", "new_tool")
    _signal("service_ready:zoom")
    assert registry.get("mcp.zoom.new_tool") is not None and registry.get("mcp.zoom.old_tool") is None
    assert reads == [True, True]  # past the per-process cache each time
    _signal("service_removed:zoom")
    assert registry.get("mcp.zoom.echo") is None and registered == set() and configured == set()
