"""
Motet - Tool Describe Builtin

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-06

Description:
    ``core.tool_describe`` returns one tool's or workflow's registry entry
    (description, category, JSON schema, x-imf planner hints) by exact name.
    The model may pass the name in the wire form its tool list shows
    (``core__web_search``) or the canonical form search results use
    (``core.web_search``); both resolve. An unknown name returns an error
    with what a catalog search for it finds (each match's schema in
    ``meta.matches``) or, with no match, the closest known names and an
    instruction to search with ``core.tools_search``.

    A tool only the caller's own MCP server lists (an added tool,
    ``motet.core.mcp.user_tool_views``) is described for that person, as
    their server lists it; for anyone else the name is unknown.

Dependencies:
    - pydantic: parameter schema
    - motet.core.tools.presentation.normalize_tool_name: wire / prefixed names to canonical
    - motet.core.tools.name_hints: not-found message with suggestions
    - motet.core.tools.builtin.tools_search: workflow entries in describe
      shape, the caller's added MCP tools, and the catalog matches for an
      unknown name

Usage:
    from motet.core.tools.builtin.tool_describe import run

    result = run(registry, {"name": "core__web_search", "include_schema": True})
    # {"status": "ok", "data": {"name": "core.web_search", "schema": {...}, ...}}

Notes:
    - Reads ``registry.describe()`` (agent audience), so tools hidden from
      agents are not described.
    - Workflows (``workflow_<id>``) come from the workflow registry export,
      the same entries ``core.tools_search`` returns.
"""

from __future__ import annotations

from typing import Any, Dict, Optional

from pydantic import BaseModel, Field

from ..name_hints import model_tool_name, tool_not_found_message
from ..presentation import normalize_tool_name
from ..protocol import ok, err
from ..registry import ToolRegistry
from .tools_search import added_tools_for_caller, catalog_matches_for_name, workflow_entries_by_name


class ToolDescribeParams(BaseModel):
    """The tool to describe and how much of its entry to return."""

    name: Optional[str] = Field(
        default=None,
        description=(
            "Exact tool or workflow name, as your tool list shows it "
            "(core.web_search) or as core.tools_search returned it "
            "('core.web_search', 'workflow_<id>')."
        ),
    )
    include_schema: bool = Field(
        default=True,
        description="Include the tool's JSON parameter schema (default true).",
    )
    include_x_imf: bool = Field(
        default=True,
        description=(
            "Include x-imf planner hints: timeouts, cost class, presentation "
            "(default true). Set false for a shorter answer."
        ),
    )


def run(registry: ToolRegistry, params: Dict[str, Any]) -> Dict[str, Any]:
    """Describe a specific tool (synchronous for Taskiq workers)."""
    try:
        p = ToolDescribeParams(**(params or {}))
    except Exception as exc:
        return err(f"validation error: {exc}")
    
    tool_name = normalize_tool_name(p.name)
    if not tool_name:
        return err(
            "name is required: pass the exact tool name, e.g. "
            f"{{\"name\": \"{model_tool_name('core.web_search')}\"}}. To find a name, "
            f"call {model_tool_name('core.tools_search')} with what you are trying to do."
        )
    try:
        items = registry.describe()
        it = next((x for x in items if x.get("name") == tool_name), None)
        if not it and tool_name.startswith("workflow_"):
            it = workflow_entries_by_name().get(tool_name)
        if not it and tool_name.startswith("mcp."):
            it = added_tools_for_caller(registry).get(tool_name)
        if not it:
            known = [str(x.get("name") or "") for x in items]
            matches = catalog_matches_for_name(registry, tool_name)
            return err(
                tool_not_found_message(
                    tool_name, known, catalog_matches=[m["name"] for m in matches]
                ),
                meta={"matches": matches} if matches else None,
            )
        if not p.include_schema:
            it = {k: v for k, v in it.items() if k != "schema"}
        if not p.include_x_imf:
            it = {k: v for k, v in it.items() if k != "x-imf"}
        return ok(it)
    except Exception as exc:
        return err(str(exc))


def register(registry: ToolRegistry) -> None:
    registry.register(
        name="core.tool_describe",
        description=(
            "Return one tool's or workflow's entry by exact name: description, "
            "category, JSON parameter schema and x-imf planner hints. Use when "
            "you know a name and need its schema before calling it through "
            "core.tool_call. Accepts the name as your tool list shows it "
            "(core.web_search) or as core.tools_search returned it "
            "('core.web_search'). Do not use it to find tools by what they do; "
            "core.tools_search does that and already returns schemas. Returns "
            "the entry, or an error that lists the closest known names."
        ),
        func=lambda p, _r=registry: run(_r, p),
        tool_schema=ToolDescribeParams,
        triggers=["tool:", "tool_describe:"],
        category="system",
        default_timeout_seconds=3.0,
        suggested_max_calls=1,
        cost_class="low",
        presentation={"activity": "Looking up a tool"},
    )


