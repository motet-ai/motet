"""
Motet - Tools List Tool

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-06

Description:
    The core.tools_list built-in: a paged listing of the tool registry for
    planning and reasoning. Filters on category, name or description
    substring, and MCP-only; pages with offset and limit; and trims each
    record to a caller-chosen field set so a catalog of a hundred tools fits
    in one observation. The result carries total and next_offset so the
    model pages instead of guessing substrings. The tools only the calling
    person's own MCP servers list (``motet.core.mcp.user_tool_views``) are
    listed beside the registry's, for that person only.

Dependencies:
    - re: key=value parsing for the ``tools:`` trigger syntax
    - pydantic: parameter validation
    - motet.core.tools.registry: the registry being described
    - motet.core.config: global tool allow / deny lists

Usage:
    from motet.core.tools.builtin.tools_list import run

    page = run(registry, {"fields": ["name", "category", "description"], "limit": 50})
    page["result"]["tools"]        # this page
    page["result"]["total"]        # matches across all pages
    page["result"]["next_offset"]  # None on the last page

    run(registry, {"category": "web", "offset": 50, "limit": 50})

Notes:
    - Registered with presentation.observation_clip=head so a page that still
      exceeds the head budget keeps its start, and offload_result=False so a
      page is never stored as a tool_artifact.
    - A page stops before its records would pass the head-clip budget
      (motet.core.tools.windowing.budget_page), so it arrives whole and
      next_offset is None only at the real end of the list.
    - A default record is name, description, category, triggers, priority,
      data_types, keywords, expose_to_agents. Schema and x-imf are opt-in
      (include_schema, include_x_imf); tool_describe has both for one tool.
      ``fields`` keeps only the named keys; unknown names are ignored.
    - The ``tools:`` trigger accepts ``key=value`` tokens; ``fields`` there is
      ``|``-separated (``fields=name|description``) because ``,`` splits tokens.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field, field_validator

from ..protocol import ok, err
from ..registry import ToolRegistry
from ...config import get_config
from ..windowing import budget_page


class ToolsListParams(BaseModel):
    """Filters, paging, and field selection for one page of the tool catalog."""

    category: Optional[str] = Field(default=None, description="Filter by category")
    name_contains: Optional[str] = Field(default=None, description="Substring match against name/description")
    mcp_only: bool = Field(default=False, description="Only include MCP proxy tools")
    include_schema: bool = Field(default=False, description="Include JSON schema in results")
    include_x_imf: bool = Field(
        default=False,
        description="Include x-imf extensions (presentation, planner hints, resilience) per tool",
    )
    fields: Optional[List[str]] = Field(
        default=None,
        description=(
            "Keep only these keys of each tool record, e.g. [\"name\", \"category\", "
            "\"description\"] for a compact listing. Omit for full records."
        ),
    )
    offset: int = Field(
        default=0,
        ge=0,
        description="Skip this many matching tools; pass the previous result's next_offset to page.",
    )
    limit: Optional[int] = Field(
        default=100,
        description="Max tools in this page (default 100). The result reports total and next_offset.",
    )

    @field_validator("fields", mode="before")
    @classmethod
    def _split_fields(cls, value: Any) -> Any:
        """Accept ``a|b`` or ``a b`` from the trigger syntax as well as a list."""
        if isinstance(value, str):
            return [t for t in re.split(r"[|\s]+", value) if t]
        return value


def _filter_tools(items: List[Dict[str, Any]], params: ToolsListParams) -> List[Dict[str, Any]]:
    filtered: List[Dict[str, Any]] = []
    name_q = (params.name_contains or "").lower().strip()
    for it in items:
        name = str(it.get("name", ""))
        desc = str(it.get("description", ""))
        category = str(it.get("category", ""))
        if params.category and category != params.category:
            continue
        if name_q and (name_q not in name.lower() and name_q not in desc.lower()):
            continue
        if params.mcp_only and not name.startswith("mcp."):
            continue
        # Optionally drop schema/x-imf
        if not params.include_schema and "schema" in it:
            it = {k: v for k, v in it.items() if k != "schema"}
        if not params.include_x_imf and "x-imf" in it:
            it = {k: v for k, v in it.items() if k != "x-imf"}
        filtered.append(it)
    # Global allow/deny filters
    cfg = get_config()
    allow = set(t.strip() for t in (cfg.tool_allowlist or "").split(",") if t.strip()) if cfg.tool_allowlist else None
    deny = set(t.strip() for t in (cfg.tool_denylist or "").split(",") if t.strip()) if cfg.tool_denylist else None
    if allow is not None:
        filtered = [it for it in filtered if it.get("name") in allow]
    if deny:
        filtered = [it for it in filtered if it.get("name") not in deny]
    return filtered


def _page(items: List[Dict[str, Any]], params: ToolsListParams) -> Dict[str, Any]:
    """One page of ``items``: records trimmed to ``params.fields``, sized to fit the observation."""
    if params.fields:
        keep = set(params.fields)
        items = [{k: v for k, v in it.items() if k in keep} for it in items]
    lim = params.limit if (params.limit is not None and params.limit >= 0) else None
    page, next_offset = budget_page(items, offset=params.offset, limit=lim)
    return {
        "tools": page,
        "total": len(items),
        "offset": min(params.offset, len(items)),
        "next_offset": next_offset,
    }


def run(registry: ToolRegistry, params: Dict[str, Any]) -> Dict[str, Any]:
    """One page of configured tools with optional filters (synchronous for Taskiq workers)."""
    try:
        parsed = ToolsListParams(**(params or {}))
    except Exception as exc:
        return err(f"validation error: {exc}")
    try:
        items = registry.describe()
        # The tools only the caller's own MCP servers list, for that person.
        from .tools_search import added_tools_for_caller

        items = list(items) + list(added_tools_for_caller(registry).values())
    except Exception as exc:
        return err(str(exc))
    from motet.core.commands.context import get_motet_context_optional
    from motet.core.oversight.tool_policy import mark_blocked

    # A tool the organization denies is listed as blocked, never as missing.
    page = _page(_filter_tools(items, parsed), parsed)
    if isinstance(page.get("tools"), list):
        page["tools"] = mark_blocked(page["tools"], get_motet_context_optional())
    return ok(page)


def register(registry: ToolRegistry) -> None:
    registry.register(
        name="core.tools_list",
        description=(
            "List configured tools, one page at a time. Use when you need an inventory "
            "(e.g. every tool of one MCP server or category); to find a tool for a task, "
            "call core.tools_search instead, which ranks by meaning and returns schemas. "
            "Filter by category, name_contains, or mcp_only; pass fields (e.g. name, "
            "category, description) for a compact listing. Returns one page with total "
            "and next_offset; call again with offset=next_offset until it is null."
        ),
        func=lambda p, _r=registry: run(_r, p),
        tool_schema=ToolsListParams,
        triggers=["tools:", "tools_list:", "tool_list:"],
        category="system",
        # A page keeps its start; a page of the registry is not an artifact.
        presentation={"activity": "Listing tools", "observation_clip": "head", "offload_result": False},
        default_timeout_seconds=3.0,
        suggested_max_calls=1,
        cost_class="low",
    )


