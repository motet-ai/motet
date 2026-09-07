"""
Motet - Bundle Tool Offload Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-09-02

Description:
    Bundle-origin tools without on_loop run through run_blocking_io.

Dependencies:
    - pytest
    - motet.core.tools.registry
"""

from __future__ import annotations

from unittest.mock import patch

from motet.core.tools.registry import (
    RegisteredTool,
    ToolRegistry,
    _should_offload_bundle_tool,
)


def test_offload_bundle_name() -> None:
    reg = RegisteredTool(name="acme.scrape", description="d", func=lambda p: p)
    assert _should_offload_bundle_tool(reg) is True


def test_no_offload_core_or_mcp() -> None:
    core = RegisteredTool(name="core.web_search", description="d", func=lambda p: p)
    mcp = RegisteredTool(name="mcp.gmail.send", description="d", func=lambda p: p)
    assert _should_offload_bundle_tool(core) is False
    assert _should_offload_bundle_tool(mcp) is False


def test_no_offload_when_on_loop() -> None:
    reg = RegisteredTool(
        name="acme.scrape", description="d", func=lambda p: p, on_loop=True
    )
    assert _should_offload_bundle_tool(reg) is False


def test_execute_wraps_bundle_tool() -> None:
    registry = ToolRegistry()
    registry.register(
        "acme.echo",
        description="echo",
        func=lambda params: {"result": params.get("q")},
    )
    with patch(
        "motet.core.utils.async_helpers.run_blocking_io",
        side_effect=lambda fn, *a, **k: fn(*a, **k),
    ) as offload:
        result = registry._execute_tool_only("acme.echo", {"q": "hi"})
    assert result.get("result") == "hi" or result.get("status") == "success"
    offload.assert_called_once()


def test_execute_core_tool_not_wrapped() -> None:
    registry = ToolRegistry()
    registry.register(
        "core.echo",
        description="echo",
        func=lambda params: {"result": params.get("q")},
    )
    with patch(
        "motet.core.utils.async_helpers.run_blocking_io",
        side_effect=lambda fn, *a, **k: fn(*a, **k),
    ) as offload:
        registry._execute_tool_only("core.echo", {"q": "hi"})
    offload.assert_not_called()
