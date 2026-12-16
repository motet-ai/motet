"""
Motet - Tools List Tool Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-29

Description:
    Unit tests for the core.tools_list built-in: paging with offset / limit,
    total and next_offset in the result, field selection for a compact
    listing, and the trigger-syntax spelling of fields.

Dependencies:
    - motet.core.tools.registry.ToolRegistry with a few registered stubs
    - motet.core.tools.builtin.tools_list for run

Usage:
    pytest tests/unit/core/tools/test_tools_list.py -q
"""

from __future__ import annotations

from typing import Any, Dict

from motet.core.tools.builtin.tools_list import run
from motet.core.tools.registry import ToolRegistry


def _registry(count: int = 5) -> ToolRegistry:
    registry = ToolRegistry()
    for i in range(count):
        registry.register(
            name=f"stub.tool_{i}",
            description=f"stub tool number {i}",
            func=lambda p: p,
            category="stub" if i % 2 == 0 else "other",
        )
    return registry


def _result(payload: Dict[str, Any]) -> Dict[str, Any]:
    assert payload["status"] == "success", payload
    return payload["result"]


def test_first_page_reports_total_and_next_offset() -> None:
    page = _result(run(_registry(5), {"limit": 2}))
    assert page["total"] == 5
    assert page["offset"] == 0
    assert len(page["tools"]) == 2
    assert page["next_offset"] == 2
    assert [t["name"] for t in page["tools"]] == ["stub.tool_0", "stub.tool_1"]


def test_last_page_has_no_next_offset() -> None:
    page = _result(run(_registry(5), {"offset": 4, "limit": 2}))
    assert len(page["tools"]) == 1
    assert page["next_offset"] is None
    assert page["tools"][0]["name"] == "stub.tool_4"


def test_offset_past_end_is_empty_not_an_error() -> None:
    page = _result(run(_registry(3), {"offset": 10}))
    assert page["tools"] == []
    assert page["total"] == 3
    assert page["offset"] == 3
    assert page["next_offset"] is None


def test_paging_applies_after_filters() -> None:
    page = _result(run(_registry(6), {"category": "stub", "offset": 1, "limit": 1}))
    assert page["total"] == 3
    assert page["tools"][0]["name"] == "stub.tool_2"
    assert page["next_offset"] == 2


def test_fields_trims_each_record() -> None:
    page = _result(run(_registry(2), {"fields": ["name", "category", "missing"]}))
    assert page["tools"][0] == {"name": "stub.tool_0", "category": "stub"}
    assert "description" not in page["tools"][0]


def test_default_record_is_lean() -> None:
    record = _result(run(_registry(1), {}))["tools"][0]
    assert "schema" not in record
    assert "x-imf" not in record
    assert record["name"] == "stub.tool_0"
    assert record["description"] == "stub tool number 0"
    full = _result(run(_registry(1), {"include_x_imf": True, "include_schema": True}))["tools"][0]
    assert "x-imf" in full
    assert "schema" in full


def test_negative_offset_is_a_validation_error() -> None:
    result = run(_registry(1), {"offset": -1})
    assert result["status"] == "error"
    assert "validation error" in result["error"]


def test_a_page_with_schemas_stops_at_the_budget_and_says_so() -> None:
    from motet.core.tools.result_formatting import extract_text_from_mcp_result
    from motet.core.tools.windowing import WINDOW_MAX_CHARS

    registry = ToolRegistry()
    for i in range(200):
        registry.register(name=f"stub.wide_{i}", description="w" * 600, func=lambda p: p, category="stub")
    result = run(registry, {"limit": 500, "include_x_imf": True})
    page = _result(result)
    assert len(extract_text_from_mcp_result(result)) <= WINDOW_MAX_CHARS
    assert page["next_offset"] == len(page["tools"]) < page["total"] == 200


def test_tools_search_is_lean_by_default_and_never_offloaded() -> None:
    from motet.core.tools.builtin.tools_search import ToolsSearchParams, register as register_search

    defaults = ToolsSearchParams(query="list tools")
    assert defaults.include_x_imf is False and defaults.include_schema is True
    registry = ToolRegistry()
    register_search(registry)
    assert registry.get("core.tools_search").presentation == {"activity": "Searching for tools", "offload_result": False}
