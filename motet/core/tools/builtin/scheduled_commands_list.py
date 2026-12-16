"""
Motet - Scheduled Commands List Tool

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-07

Description:
    Scheduled commands list tool for the Motet distributed framework.
    Provides the ability to list and query scheduled commands with filtering
    by status, schedule type, and other criteria. Enables LLMs to inspect
    and manage scheduled commands during reasoning.
    
    IMPORTANT: This tool lists Motet scheduled commands (time-based command execution),
    NOT Google Workspace tasks or other task management systems. Use MCP tools like
    'mcp.google_workspace.list_tasks' for Google Workspace task management.

Dependencies:
    - pydantic: Data validation and model definitions
    - typing: Type hints and annotations
    - Tool registry and runtime stack
    - Scheduled command manager
    - Schedule models and filters

Usage:
    from motet.core.tools.builtin.scheduled_commands_list import run

    # List all scheduled commands
    result = run({})
    
    # List active scheduled commands
    result = run({
        "status": "active",
        "limit": 20
    })
    
    # List recurring scheduled commands
    result = run({
        "schedule_type": "recurring",
        "limit": 10
    })

Notes:
    - Lists scheduled commands with optional filtering
    - Supports filtering by status, schedule_type, tenant_id, created_by
    - Includes pagination with limit and offset
    - Automatically filters by tenant/principal context from runtime stack
    - Returns schedule metadata including next execution time, and always
      execution_count beside max_executions and recurring_until
    - The platform worker answers (``core.schedule_list``); the tool reads
      no schedule itself
    - Includes comprehensive error handling
"""

from __future__ import annotations

from typing import Any, Dict, Optional

from pydantic import BaseModel, Field

from ..registry import ToolRegistry, get_runtime_stack


class ScheduledCommandsListParams(BaseModel):
    """Parameters for listing scheduled commands."""
    status: Optional[str] = Field(default=None, description="Filter by status: active, paused, completed, cancelled, failed, expired")
    schedule_type: Optional[str] = Field(default=None, description="Filter by schedule type: immediate, delayed, recurring")
    limit: int = Field(default=50, ge=1, le=200, description="Maximum number of scheduled commands to return")
    offset: int = Field(default=0, ge=0, description="Number of scheduled commands to skip; pass the previous "
                        "result's next_offset to page")
    include_metadata: bool = Field(default=True, description="Include full schedule metadata in results")


def run(params: Dict[str, Any]) -> Dict[str, Any]:
    """
    List scheduled commands with optional filtering (synchronous for Taskiq workers).
    
    Sends ``core.schedule_list`` to the platform worker, which lists the
    caller's tenant's and project's schedules, its own when it names a
    principal.
    """
    from ..protocol import ok, err
    
    try:
        # Parse parameters
        parsed = ScheduledCommandsListParams(**(params or {}))
    except Exception as exc:
        return err(f"validation error: {exc}")
    
    # Get runtime stack for context
    stack = get_runtime_stack()
    if not stack:
        return err("runtime stack not available")
    
    from ...workers.invoker_context import resolve_current_identity
    identity = resolve_current_identity()

    try:
        from ...commands.builtin.schedule import schedule_list
        from ...commands.command_data_classes import ScheduleListData
        from ...workers.platform_request import ask_platform

        # The platform worker holds the schedules and scopes the listing to
        # the caller's tenant, project and principal.
        listing = ask_platform(
            schedule_list,
            ScheduleListData(status=parsed.status, schedule_type=parsed.schedule_type, limit=parsed.limit,
                             offset=parsed.offset, include_metadata=parsed.include_metadata),
            tenant_id=identity.tenant_id, project_id=identity.project_id, principal_id=identity.principal_id,
        )
        if isinstance(listing, dict):
            # The listing counts only its own page: a full page may have more after it.
            shown = len(listing.get("schedules") or [])
            listing = {**listing, "next_offset": parsed.offset + shown if shown >= parsed.limit else None}
        return ok(listing)
    except Exception as exc:
        return err(f"failed to list scheduled commands: {str(exc)}")


def _fmt(res: Dict[str, Any]) -> str:
    """Format result for observation."""
    if "error" in res:
        return f"scheduled_commands_list(error={res['error']})"
    
    total = res.get("total", 0)
    return f"scheduled_commands_list(count={total})"


def register(registry: ToolRegistry) -> None:
    registry.register(
        name="core.scheduled_commands_list",
        description=(
            "List the Motet scheduled commands the current user created, filtered by status or "
            "schedule type and paged: a full page carries next_offset, the offset of the next "
            "one (null when the list has ended). Use to inspect schedules or to find the "
            "schedule_id that core.manage_schedule needs. Returns each schedule's id, name, "
            "type, status, timing and next run. Do not use it for Google Workspace tasks or "
            "other task systems; use their MCP tools (e.g. mcp.google_workspace.list_tasks) "
            "instead. Schedules cannot be edited: to change one, delete it with "
            "core.manage_schedule and create a new one with core.schedule_command."
        ),
        func=run,
        tool_schema=ScheduledCommandsListParams,
        triggers=["scheduled_commands_list:", "scheduled_commands:", "list_scheduled_commands:", "schedules_list:", "schedules:", "list_schedules:", "scheduled:"],
        priority=5,
        observation_formatter=_fmt,
        category="system",
        default_timeout_seconds=5.0,
        suggested_max_calls=5,
        cost_class="low",
        presentation={"activity": "Listing schedules"},
    )


__all__ = ["register"]
