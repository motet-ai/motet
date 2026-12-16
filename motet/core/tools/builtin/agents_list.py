"""
Motet - Agents List Tool

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-07

Description:
    Built-in tool that lists configured agents visible to the current runtime
    context. Uses the worker-local agent registry state (core + loaded bundles)
    and supports optional filtering by bundle and name. Visibility uses the
    caller's roles as the platform recorded them for the turn (tool execution
    context and the API principal), scoped to its tenant; the model cannot
    name roles.

Dependencies:
    - pydantic: Parameter validation
    - motet.core.agents.discovery: Shared agent listing helper
    - motet.core.tools.registry: Runtime stack context resolution
    - motet.core.tools.protocol: Standard tool response envelope helpers

Usage:
    from motet.core.tools.builtin.agents_list import run
    result = run({"bundle_id": "core"})

Notes:
    - Reads from worker-local registry state populated by bundle reload/startup.
    - Intended for discovery/planning prompts that need available agent IDs.
    - A page stops before its records would pass the observation clip
      (motet.core.tools.windowing.budget_page), so it arrives whole;
      next_offset is None only at the end of the list.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field

from ..protocol import ok, err
from ..registry import ToolRegistry, get_runtime_stack, get_tool_execution_context


class AgentsListParams(BaseModel):
    """Parameters for listing visible agent configurations."""

    bundle_id: Optional[str] = Field(
        default=None,
        description="Optional bundle namespace filter (e.g. 'core' or 'agent-configured').",
    )
    name_contains: Optional[str] = Field(
        default=None,
        description="Case-insensitive substring filter over qualified_id/display_name/description.",
    )
    limit: Optional[int] = Field(default=100, ge=1, le=500, description="Maximum number of agents to return.")
    offset: int = Field(default=0, ge=0,
                        description="Number of agents to skip; pass the previous result's next_offset to page.")


def _resolve_principal_roles() -> List[str]:
    """The caller's roles as the platform recorded them: tool execution context and the API principal."""
    roles: List[str] = []
    ctx = get_tool_execution_context()
    ctx_role = ctx.get("role")
    if isinstance(ctx_role, str) and ctx_role:
        roles.append(ctx_role)
    for role in ctx.get("principal_roles") or []:
        if isinstance(role, str) and role:
            roles.append(role)

    stack = get_runtime_stack()
    if stack is not None:
        principal = getattr(stack, "_principal", None)
        principal_roles = getattr(principal, "roles", None)
        if isinstance(principal_roles, list):
            roles.extend([r for r in principal_roles if isinstance(r, str) and r])
    return sorted(set(roles))


def run(params: Dict[str, Any]) -> Dict[str, Any]:
    """Return visible agents from current worker registry state."""
    try:
        parsed = AgentsListParams(**(params or {}))
    except Exception as exc:
        return err(f"validation error: {exc}")

    try:
        from ...agents.discovery import list_visible_agents

        from ...workers.invoker_context import resolve_current_identity

        roles = _resolve_principal_roles()
        try:
            tenant_id: Optional[str] = resolve_current_identity().tenant_id
        except ValueError:
            tenant_id = None
        agents = list_visible_agents(principal_roles=roles, tenant_id=tenant_id)

        bundle_filter = (parsed.bundle_id or "").strip()
        if bundle_filter:
            if bundle_filter == "core":
                agents = [a for a in agents if not a.get("bundle_id")]
            else:
                agents = [a for a in agents if a.get("bundle_id") == bundle_filter]

        q = (parsed.name_contains or "").strip().lower()
        if q:
            agents = [
                a
                for a in agents
                if q in str(a.get("qualified_id", "")).lower()
                or q in str(a.get("display_name", "")).lower()
                or q in str(a.get("description", "")).lower()
            ]

        from ..windowing import budget_page

        total = len(agents)
        paged, next_offset = budget_page(agents, offset=parsed.offset, limit=parsed.limit or None)

        return ok(
            {
                "total": total,
                "agents": paged,
                "limit": parsed.limit,
                "offset": parsed.offset,
                "next_offset": next_offset,
                "roles_used": roles,
            }
        )
    except Exception as exc:
        return err(f"failed to list agents: {exc}")


def register(registry: ToolRegistry) -> None:
    """Register the built-in agents list tool."""
    registry.register(
        name="core.agents_list",
        description=(
            "List configured agents available on this worker (core + deployed bundles). "
            "Use to find an agent's ID and description, for example before scheduling "
            "a turn for it. Returns one page of agents with total and next_offset; call "
            "again with offset=next_offset until it is null. "
            "Do not use it to pick a teammate for core.handoff: only the agents in "
            "your own handoffs list can take a handoff."
        ),
        func=run,
        tool_schema=AgentsListParams,
        triggers=["agents:", "agents_list:", "list_agents:"],
        category="system",
        default_timeout_seconds=3.0,
        suggested_max_calls=2,
        cost_class="low",
        presentation={"activity": "Listing agents"},
    )


__all__ = ["register", "run", "AgentsListParams"]

