"""
Motet - Tool Discovery Service Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-11

Description:
    Contract tests for ToolDiscoveryService and the tool_discovery command:
    discover_tools ranks candidates from FunctionDiscoveryVectorStore, yields
    nothing without a store, and the command serializes ToolCandidate lists
    into its response.

Dependencies:
    - pytest: test framework
    - unittest.mock: the vector store, registry and MotetContext stand-ins
    - motet.core.tools.distributed_discovery: ToolDiscoveryService and ToolCandidate

Usage:
    pytest tests/unit/tools/test_tool_discovery_service.py -q

Notes:
    - Discovery is embedding-only: candidates come from the vector store's
      search_functions results.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict
from unittest.mock import MagicMock, patch

import pytest

from motet.core.tools.distributed_discovery import (
    ToolCandidate,
    ToolDiscoveryContext,
    ToolDiscoveryService,
)


def test_discover_tools_returns_tool_candidates_from_vector_store() -> None:
    """discover_tools maps FunctionDiscoveryVectorStore.search_functions → ToolCandidate."""
    store = MagicMock()
    store.search_functions.return_value = [
        {
            "type": "tool",
            "name": "web_search",
            "metadata": {"description": "Search the web"},
            "similarity_score": 0.91,
        },
        {
            "type": "tool",
            "name": "http_get",
            "metadata": {"description": "HTTP GET"},
            "similarity_score": 0.77,
        },
    ]
    registry = MagicMock()
    registry.get.return_value = None

    service = ToolDiscoveryService(
        tool_registry=registry,
        function_discovery_store=store,
    )

    candidates = service.discover_tools(
        content="search the web for weather",
        context_type=ToolDiscoveryContext.DIRECT_QUERY,
        max_tools=5,
    )

    assert isinstance(candidates, list)
    assert len(candidates) == 2
    assert all(isinstance(c, ToolCandidate) for c in candidates)
    assert candidates[0].name == "web_search"
    assert candidates[0].confidence == pytest.approx(0.91)
    assert isinstance(candidates[0].parameters, dict)
    assert isinstance(candidates[0].reasoning, str)
    assert candidates[0].discovery_method  # non-empty embedding/semantic label
    assert candidates[1].name == "http_get"

    store.search_functions.assert_called_once()
    call_kwargs = store.search_functions.call_args
    # query is positional or keyword
    args, kwargs = call_kwargs
    query = kwargs.get("query", args[0] if args else None)
    assert query == "search the web for weather"
    top_k = kwargs.get("top_k", args[1] if len(args) > 1 else None)
    assert top_k == 5


def test_discover_tools_returns_empty_when_store_missing() -> None:
    """Without a vector store, discover_tools yields no candidates."""
    service = ToolDiscoveryService(
        tool_registry=MagicMock(),
        function_discovery_store=None,
    )
    candidates = service.discover_tools(
        content="anything",
        context_type=ToolDiscoveryContext.USER_PROMPT,
        max_tools=3,
    )
    assert candidates == []


def test_tool_discovery_command_serializes_candidates() -> None:
    """tool_discovery runs discover_tools and returns the candidates in its response."""
    from motet.core.commands.command_data_classes import ToolDiscoveryData
    from motet.core.commands.builtin.tool import tool_discovery

    store = MagicMock()
    store.search_functions.return_value = [
        {
            "type": "tool",
            "name": "calculator",
            "metadata": {"description": "Math"},
            "similarity_score": 0.88,
        }
    ]
    registry = MagicMock()
    registry.list_items.return_value = {"calculator": object()}
    registry.get.return_value = None

    mock_motet = SimpleNamespace(
        stack=SimpleNamespace(tool_registry=registry),
        function_discovery_store=store,
    )

    data = ToolDiscoveryData(
        content="add numbers",
        context_type=ToolDiscoveryContext.USER_PROMPT,
        max_tools=3,
    )

    with patch(
        "motet.core.commands.builtin.tool.get_motet_context",
        return_value=mock_motet,
    ):
        cmd = tool_discovery(
            data=data,
            task_id="task-1",  # type: ignore[call-arg]
            conversation_id="conv-1",  # type: ignore[call-arg]
            tenant_id="tenant-1",  # type: ignore[call-arg]
        )
        envelope: Dict[str, Any] = cmd._do_execute({})

    assert envelope.get("status") == "success", envelope
    result = envelope.get("data") or {}
    assert "candidates" in result
    assert result["candidates"]
    first = result["candidates"][0]
    assert first["name"] == "calculator"
    assert first["confidence"] == pytest.approx(0.88)
    assert "parameters" in first
    assert "discovery_method" in first
    assert result.get("registry_tool_count") == 1
    store.search_functions.assert_called()
