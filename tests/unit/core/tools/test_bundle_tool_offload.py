"""
Motet - Bundle Tool Offload Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-30

Description:
    Bundle-origin tools (``bundle_of`` their name) run through
    run_blocking_io; core, MCP and other reserved namespaces do not.

Dependencies:
    - pytest
    - motet.core.tools.registry
"""

from __future__ import annotations

import pytest

from unittest.mock import patch

from motet.core.tools.registry import (
    RegisteredTool,
    ToolRegistry,
    _should_offload_bundle_tool,
)


def test_offload_bundle_name() -> None:
    reg = RegisteredTool(name="acme.scrape", description="d", func=lambda p: p)
    assert _should_offload_bundle_tool(reg) is True


def test_no_offload_core_mcp_or_reserved() -> None:
    for name in ("core.web_search", "mcp.gmail.send", "motet_admin.get_worker_summary", "user.x", "bare"):
        reg = RegisteredTool(name=name, description="d", func=lambda p: p)
        assert _should_offload_bundle_tool(reg) is False, name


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


@pytest.fixture(autouse=True)
def _installed_names(monkeypatch: pytest.MonkeyPatch) -> None:
    """The installed catalog these tests route by: which bundle serves each name."""
    from tests.fixtures.bundle_names import serve_names

    serve_names(monkeypatch, {'acme.scrape': 'acme', 'acme.echo': 'acme'})
