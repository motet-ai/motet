"""
Motet - Manage Schedule Tool

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-08

Description:
    Manage schedule tool for the Motet distributed framework.
    Provides the ability to suspend, resume, cancel, or delete scheduled commands.
    Enables LLMs to manage scheduled commands they create during reasoning.
    
    IMPORTANT: This tool manages Motet scheduled commands (time-based command execution),
    NOT Google Workspace tasks or other task management systems. Use MCP tools like
    'mcp.google_workspace.update_task' for Google Workspace task management.

Dependencies:
    - pydantic: Data validation and model definitions
    - typing: Type hints and annotations
    - Tool registry and runtime stack
    - Scheduled command manager
    - Schedule models

Usage:
    from motet.core.tools.builtin.manage_schedule import run

    # Suspend a scheduled command
    result = run({
        "schedule_id": "schedule_123",
        "action": "suspend"
    })
    
    # Resume a paused scheduled command, or start a failed one again
    result = run({
        "schedule_id": "schedule_123",
        "action": "resume"
    })
    
    # Cancel a scheduled command
    result = run({
        "schedule_id": "schedule_123",
        "action": "cancel"
    })
    
    # Delete a scheduled command
    result = run({
        "schedule_id": "schedule_123",
        "action": "delete"
    })

Notes:
    - Manages scheduled commands (suspend, resume, cancel, delete)
    - Automatically verifies schedule ownership via principal_id
    - Only allows management of schedules created by the current user
    - Includes comprehensive error handling and validation
    - The result after suspend/resume/cancel carries the schedule's status,
      execution_count, max_executions and recurring_until
    - Integrates with ScheduledCommandManager
"""

from __future__ import annotations

from typing import Any, Dict, Literal

from pydantic import BaseModel, Field

from ..registry import ToolRegistry, get_runtime_stack


class ManageScheduleParams(BaseModel):
    """Parameters for managing a scheduled command."""
    schedule_id: str = Field(..., description="Schedule ID of the command to manage")
    action: Literal["suspend", "resume", "cancel", "delete"] = Field(
        ...,
        description="Action to perform. ONLY these 4 operations are supported: 'suspend' (pause execution), 'resume' (resume a paused schedule, or start one that ended failed again), 'cancel' (cancel schedule), 'delete' (permanently delete schedule). "
        "NOT supported: 'update', 'modify', 'edit' - Schedule attributes cannot be changed after creation. To change attributes, delete the schedule and create a new one."
    )


def run(params: Dict[str, Any]) -> Dict[str, Any]:
    """
    Manage a scheduled command (suspend, resume, cancel, or delete).
    
    Sends ``core.schedule_change`` to the platform worker, which allows
    only schedules of the caller's tenant and project, created by the caller.
    """
    from ..protocol import ok, err
    
    try:
        # Parse parameters
        parsed = ManageScheduleParams(**(params or {}))
    except Exception as exc:
        return err(f"validation error: {exc}")
    
    # Get runtime stack for context
    stack = get_runtime_stack()
    if not stack:
        return err("runtime stack not available")
    
    from ...workers.invoker_context import resolve_current_identity
    identity = resolve_current_identity()

    try:
        from ...commands.builtin.schedule import schedule_change
        from ...commands.command_data_classes import ScheduleChangeData
        from ...workers.platform_request import ask_platform

        # The platform worker holds the schedules: it checks the tenant,
        # motet and principal and makes the change.
        answer = ask_platform(
            schedule_change, ScheduleChangeData(schedule_id=parsed.schedule_id, action=parsed.action),
            tenant_id=identity.tenant_id, project_id=identity.project_id, principal_id=identity.principal_id,
        )
        return ok(answer)
    except Exception as exc:
        return err(f"failed to {parsed.action} schedule: {str(exc)}")


def _fmt(res: Dict[str, Any]) -> str:
    """Format result for observation."""
    if "error" in res:
        return f"manage_schedule(error={res['error']})"
    
    action = res.get("action", "unknown")
    schedule_id = res.get("schedule_id", "unknown")
    return f"manage_schedule(action={action}, schedule_id={schedule_id})"


def register(registry: ToolRegistry) -> None:
    registry.register(
        name="core.manage_schedule",
        description=(
            "Suspend (pause), resume, cancel (stop future runs) or delete (remove permanently) "
            "one Motet scheduled command you created. Use when the user wants a schedule paused, "
            "restarted or stopped, or one that ended failed started again (resume); get its schedule_id from core.scheduled_commands_list first. "
            "Only these 4 actions exist: a schedule's attributes (cron_expression, interval_seconds, "
            "max_executions, recurring_until, name, scheduled_at, command_data) cannot be updated. "
            "To change one, delete it here and create a new one with core.schedule_command. "
            "Do not use it for Google Workspace tasks or other task systems; use their MCP tools "
            "(e.g. mcp.google_workspace.update_task) instead. Returns the schedule_id, the action "
            "and the schedule's new status."
        ),
        func=run,
        tool_schema=ManageScheduleParams,
        triggers=["manage_schedule:", "schedule_manage:", "pause:", "resume:", "cancel:", "delete:", "suspend:", "stop_schedule:"],
        priority=5,
        observation_formatter=_fmt,
        category="system",
        default_timeout_seconds=5.0,
        suggested_max_calls=10,
        cost_class="low",
        presentation={"activity": "Updating a schedule"},
    )


__all__ = ["register"]
