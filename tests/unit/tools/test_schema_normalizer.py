"""
Motet - Tool parameter schema reader tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-12

Description:
    One reader turns a registered tool's ``tool_schema`` into its parameters'
    JSON Schema. The descriptor ``motet.tools`` reports, the normalizer that
    parameter injection and discovery use, and the LLM schema exporter agree
    for both a Pydantic tool and an MCP tool registered as MCP spells it.

Dependencies:
    - pytest
    - motet.core.tools.registry / schema_normalizer / schema_exporter

Usage:
    pytest tests/unit/tools/test_schema_normalizer.py -q

Notes:
    - MCP tools register the whole MCP tool dict; the parameters sit under
      ``inputSchema``.
"""

from __future__ import annotations

from pydantic import BaseModel, Field

from motet.core.tools.registry import RegisteredTool
from motet.core.tools.schema_normalizer import ToolSchemaNormalizer, tool_parameter_schema

_MCP_TOOL = {
    "name": "search",
    "description": "Search the web",
    "inputSchema": {
        "type": "object",
        "properties": {"query": {"type": "string"}},
        "required": ["query"],
    },
}


class _Args(BaseModel):
    query: str = Field(..., description="What to look for")
    limit: int = 5


def _tool(schema) -> RegisteredTool:
    return RegisteredTool(name="mcp.web.search", description="d", func=lambda **_: None, tool_schema=schema)


def test_an_mcp_tool_descriptor_reports_its_parameters_not_the_mcp_wrapper() -> None:
    tool = _tool(_MCP_TOOL)
    assert tool.json_schema == _MCP_TOOL["inputSchema"]
    assert ToolSchemaNormalizer.get_parameter_names(tool) == {"query"}
    assert ToolSchemaNormalizer.get_full_schema(tool)["required"] == ["query"]


def test_a_flat_dict_schema_is_its_own_parameters() -> None:
    flat = _MCP_TOOL["inputSchema"]
    assert tool_parameter_schema(flat) == flat
    assert ToolSchemaNormalizer.get_parameter_names(_tool(flat)) == {"query"}


def test_a_pydantic_tool_reads_the_model_schema() -> None:
    tool = _tool(_Args)
    assert set(tool.json_schema["properties"]) == {"query", "limit"}
    assert ToolSchemaNormalizer.get_parameter_names(tool) == {"query", "limit"}
    assert ToolSchemaNormalizer.get_full_schema(tool)["required"] == ["query"]


def test_a_tool_without_a_schema_has_no_parameters() -> None:
    tool = _tool(None)
    assert tool.json_schema == {}
    assert ToolSchemaNormalizer.get_parameter_names(tool) == set()
    assert ToolSchemaNormalizer.get_full_schema(tool) == {"type": "object", "properties": {}, "required": []}


def test_the_reader_returns_a_copy() -> None:
    out = tool_parameter_schema(_MCP_TOOL)
    out["extra"] = True
    assert "extra" not in _MCP_TOOL["inputSchema"]
