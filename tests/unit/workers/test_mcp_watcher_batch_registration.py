"""
Motet - MCP Watcher Batch Registration Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    Unit tests for batch tool registration. The MCP watcher registers a
    service's whole tool list with ``ToolRegistry.register_many``: one
    registry lock and one log line per service, never a line per tool. A
    seat's console drains at serial speed and blocks the process when it
    falls behind, so a line per tool would hold every logging thread, the
    claim that starts the watcher among them. These tests pin the log volume
    and that a batch registers exactly what one-at-a-time registration did,
    and that a tool's row label is its server title unless the service
    config names one.

Dependencies:
    - motet.core.registry.base: ScopedRegistry.register_many / unregister_many
    - motet.core.tools.registry: ToolRegistry.register_many / unregister_by_prefix
    - motet.core.workers.mcp_watcher: per-service discovery and registration
    - structlog.testing.capture_logs: counts the registry's log lines

Usage:
    pytest tests/unit/workers/test_mcp_watcher_batch_registration.py -q

Notes:
    - No Redis; the watcher's stored tool list and its servers' config
      are patched.
    - An autouse fixture sets structlog's level filter to DEBUG for each test
      and restores the config after, so the debug summaries are captured even
      after another test ran ``setup_logging`` at INFO.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, Iterator, List
from unittest.mock import Mock

import pytest
import structlog

from motet.core.registry import RegistryScope, ScopedRegistry
from motet.core.tools.registry import ToolRegistry
from motet.core.workers import mcp_watcher as mcp


@pytest.fixture(autouse=True)
def _debug_events_reach_capture() -> Iterator[None]:
    """The registry's summary lines are debug; let them through whatever level an earlier test set.

    ``setup_logging`` (run when the HTTP app is imported) installs a filtering
    wrapper at INFO, which drops debug calls before ``capture_logs`` sees them.
    """
    saved = structlog.get_config()
    structlog.configure(wrapper_class=structlog.make_filtering_bound_logger(logging.DEBUG))
    try:
        yield
    finally:
        structlog.configure(**saved)


def _events(logs: List[Dict[str, Any]], name: str) -> List[Dict[str, Any]]:
    return [entry for entry in logs if entry.get("event") == name]


def _spec(name: str, **extra: Any) -> Dict[str, Any]:
    return {"name": name, "description": f"{name} tool", "func": lambda **_: {}, **extra}


def test_scoped_register_many_takes_every_entry_and_logs_one_line() -> None:
    registry: ScopedRegistry[str] = ScopedRegistry(registry_name="r")
    with structlog.testing.capture_logs() as logs:
        keys = registry.register_many([
            ("a.one", "1", RegistryScope(namespace="a"), None),
            ("b.two", "2", None, {"k": "v"}),
        ])

    assert keys == ["a.one", "b.two"]
    assert registry.get("a.one") == "1"
    assert registry.get_entry("b.two").metadata == {"k": "v"}
    assert _events(logs, "registry_item_registered") == []
    [summary] = _events(logs, "registry_items_registered")
    assert summary["count"] == 2


def test_scoped_unregister_many_returns_what_it_removed() -> None:
    registry: ScopedRegistry[str] = ScopedRegistry(registry_name="r")
    registry.register_many([("a", "1", None, None), ("b", "2", None, None)])
    with structlog.testing.capture_logs() as logs:
        removed = registry.unregister_many(["a", "missing"])

    assert removed == ["a"]
    assert registry.get("a") is None and registry.get("b") == "2"
    assert _events(logs, "registry_item_unregistered") == []
    assert [e["count"] for e in _events(logs, "registry_items_unregistered")] == [1]


def test_tool_register_many_matches_one_at_a_time_registration() -> None:
    one = ToolRegistry()
    one.register("mcp.svc.read", description="read tool", func=lambda **_: {}, category="mcp",
                 triggers=["read:"], max_retries=3)
    batch = ToolRegistry()
    names = batch.register_many([_spec("mcp.svc.read", category="mcp", triggers=["read:"], max_retries=3)])

    assert names == ["mcp.svc.read"]
    a, b = one.get("mcp.svc.read"), batch.get("mcp.svc.read")
    assert (b.category, b.max_retries, b.expose_to_agents) == (a.category, a.max_retries, a.expose_to_agents)
    assert batch.get_scope("mcp.svc.read") == one.get_scope("mcp.svc.read")
    assert b.triggers == a.triggers == ["read:"]


def test_tool_register_many_skips_a_spec_it_cannot_build() -> None:
    registry = ToolRegistry()
    with structlog.testing.capture_logs() as logs:
        names = registry.register_many([
            _spec("mcp.svc.good"),
            {"name": "mcp.svc.no_func", "description": "no func"},
            _spec("mcp.svc.also_good"),
        ])

    assert names == ["mcp.svc.good", "mcp.svc.also_good"]
    assert registry.get("mcp.svc.no_func") is None
    assert [e["tool_name"] for e in _events(logs, "tool_register_failed")] == ["mcp.svc.no_func"]


def test_tool_register_many_of_nothing_registers_and_logs_nothing() -> None:
    registry = ToolRegistry()
    with structlog.testing.capture_logs() as logs:
        assert registry.register_many([]) == []
    assert logs == []


def test_unregister_by_prefix_logs_one_line_and_drops_the_services_tools() -> None:
    registry = ToolRegistry()
    registry.register_many([
        _spec("mcp.svc.a", triggers=["svc-a:"]),
        _spec("mcp.svc.b"),
        _spec("mcp.other.c", triggers=["other-c:"]),
    ])
    with structlog.testing.capture_logs() as logs:
        removed = registry.unregister_by_prefix("mcp.svc.")

    assert removed == 2
    assert registry.get_all_tool_names() == ["mcp.other.c"]
    assert _events(logs, "registry_item_unregistered") == []
    assert [e["count"] for e in _events(logs, "registry_items_unregistered")] == [2]


def _patch_watcher_service(monkeypatch, service_id: str, tools: List[Dict[str, Any]],
                           config: Dict[str, Any] | None = None) -> None:
    service_config = {"visibility": "project", "lifecycle_duration": "permanent", **(config or {})}
    monkeypatch.setattr(mcp, "_load_services_config", lambda fresh=False: {service_id: service_config})
    monkeypatch.setattr(mcp, "_stored_tool_list", lambda sid, cfg, wid: [dict(t) for t in tools])
    monkeypatch.setattr("motet.core.mcp.client.get_motet_mcp_client", lambda: Mock())


def test_the_watcher_registers_a_service_in_one_batch_without_a_line_per_tool(monkeypatch) -> None:
    tools = [{"name": f"tool_{i}", "description": f"does {i}", "inputSchema": {"type": "object"}}
             for i in range(55)]
    _patch_watcher_service(monkeypatch, "google_workspace", tools)
    registry = ToolRegistry()

    with structlog.testing.capture_logs() as logs:
        count = mcp._discover_and_register_tools_for_service(
            "google_workspace", registry, "worker1", generation=mcp._current_watcher_generation()
        )

    assert count == 55
    assert len(registry.get_all_tool_names()) == 55
    assert _events(logs, "registry_item_registered") == []
    assert [e["count"] for e in _events(logs, "registry_items_registered")] == [55]
    assert [e["tool_count"] for e in _events(logs, "mcp_watcher_service_registered")] == [55]


def test_the_watcher_batch_keeps_each_tools_registration_fields(monkeypatch) -> None:
    tools = [
        {"name": "web_search", "description": "search the web", "inputSchema": {"type": "object"}},
        {"name": "browser_click", "description": "click", "inputSchema": {"type": "object"}},
    ]
    presentation = {"default": {"observation_clip": "tail"}, "tools": {"web_search": {"observation_clip": "head"}}}
    _patch_watcher_service(monkeypatch, "playwright", tools, {"presentation": presentation})
    registry = ToolRegistry()

    mcp._discover_and_register_tools_for_service(
        "playwright", registry, "worker1", generation=mcp._current_watcher_generation()
    )

    search = registry.get("mcp.playwright.web_search")
    click = registry.get("mcp.playwright.browser_click")
    assert (search.category, search.priority) == ("search", 5)
    assert (click.category, click.priority) == ("mcp", 10)
    assert (click.max_retries, click.retry_backoff_seconds, click.default_timeout_seconds) == (3, 1.0, 30)
    assert search.presentation == mcp.merge_mcp_tool_presentation(presentation, "web_search")
    assert click.presentation == mcp.merge_mcp_tool_presentation(presentation, "browser_click")
    assert click.tool_schema == tools[1]
    assert "click" in click.keywords
    assert registry.get_scope("mcp.playwright.browser_click").namespace == "mcp"


def test_the_watcher_labels_a_tool_with_its_server_title_unless_the_config_names_one(monkeypatch) -> None:
    tools = [
        {"name": "get_forecast", "title": "Get weather forecast", "inputSchema": {"type": "object"}},
        {"name": "list_alerts", "annotations": {"title": "List weather alerts"}, "inputSchema": {"type": "object"}},
        {"name": "raw", "title": "two\nlines", "inputSchema": {"type": "object"}},
        {"name": "configured", "title": "Configured", "inputSchema": {"type": "object"}},
    ]
    presentation = {"tools": {"configured": {"activity": "Checking the weather"}}}
    _patch_watcher_service(monkeypatch, "weather", tools, {"presentation": presentation})
    registry = ToolRegistry()

    mcp._discover_and_register_tools_for_service(
        "weather", registry, "worker1", generation=mcp._current_watcher_generation()
    )

    labels = {name: (registry.get(f"mcp.weather.{name}").presentation or {}).get("activity")
              for name in ("get_forecast", "list_alerts", "raw", "configured")}
    assert labels == {
        "get_forecast": "Get weather forecast",
        "list_alerts": "List weather alerts",
        "raw": None,
        "configured": "Checking the weather",
    }


def test_each_watcher_tool_calls_its_own_mcp_tool(monkeypatch) -> None:
    tools = [{"name": "a", "description": "a"}, {"name": "b", "description": "b"}]
    _patch_watcher_service(monkeypatch, "svc", tools)
    client = Mock()
    monkeypatch.setattr("motet.core.mcp.client.get_motet_mcp_client", lambda: client)
    registry = ToolRegistry()
    mcp._discover_and_register_tools_for_service("svc", registry, "worker1",
                                                 generation=mcp._current_watcher_generation())

    registry.get("mcp.svc.b").func(x=1)

    client.call_tool.assert_called_once_with(service_id="svc", tool_name="b", params={"x": 1})
