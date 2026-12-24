"""
Motet - Schedule Command Tool

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-23

Description:
    Schedule command tool for the Motet distributed framework.
    Provides the ability to schedule distributed commands for future execution
    with support for immediate, delayed and recurring (cron or interval) schedules.
    Enables LLMs to autonomously schedule commands during reasoning.
    
    IMPORTANT: This tool manages Motet scheduled commands (time-based command execution),
    NOT Google Workspace tasks or other task management systems. Use MCP tools like
    'mcp.google_workspace.create_task' for Google Workspace task management.

Dependencies:
    - pydantic: Data validation and model definitions
    - typing: Type hints and annotations
    - datetime: Time and date handling for scheduling
    - uuid: Unique identifier generation
    - Tool registry and runtime stack
    - Schedule command system
    - Distributed command invoker

Usage:
    from motet.core.tools.builtin.schedule_command import run

    # Schedule a delayed command with absolute time
    result = run({
        "command_type": "core.agent_turn",
        "command_data": {
            "messages": [{"role": "user", "content": "Daily summary"}],
        },
        "schedule_type": "delayed",
        "scheduled_at": "2026-01-09T09:00:00Z",
        "name": "Daily summary"
    })

    # Schedule a delayed command with relative offset (preferred for "in N seconds")
    result = run({
        "command_type": "core.agent_turn",
        "command_data": {
            "messages": [{"role": "user", "content": "Follow up"}],
        },
        "schedule_type": "delayed",
        "delay_seconds": 30,
        "name": "Follow up in 30s"
    })

    # Schedule an agent turn (messages is always a list of {role, content} items)
    result = run({
        "command_type": "core.agent_turn",
        "command_data": {"messages": [{"role": "user", "content": "hi"}]},
        "schedule_type": "recurring",
        "interval_seconds": 300,
        "name": "Agent turn every 5 minutes"
    })
    
    # Schedule a recurring command that stops after 5 runs or at year end
    result = run({
        "command_type": "core.tool_execution",
        "command_data": {"tool_name": "core.web_search", "parameters": {"query": "news"}},
        "schedule_type": "recurring",
        "cron_expression": "0 9 * * *",
        "max_executions": 5,
        "recurring_until": "2026-12-31T00:00:00Z",
        "name": "Daily news check"
    })

Notes:
    - ``describe_call`` words a waiting call for its approval card.
    - Registered with ``asks_person``: each call waits for the person's
      approval (``oversight.call_gate``) and is refused where nothing can
      wait for them, unless the organization's tool policy allows the tool
      by name. A person's own schedule through Automations, the API or the
      CLI, and a bundle's schedules, do not go through this tool
    - Creates scheduled commands for future execution
    - Supports immediate, delayed (one-time) and recurring (cron or interval) schedules;
      conditional schedules are refused
    - Delayed schedules accept scheduled_at (absolute ISO 8601) or delay_seconds (relative)
    - max_executions and recurring_until end a schedule after that many runs or
      after that time; recurring_until must be a future ISO 8601 time (no offset
      means UTC)
    - command_data is validated against the target command's data class before the
      schedule is created; unknown fields are rejected rather than silently dropped,
      so a recurring schedule can never be created against a payload that fails on
      every firing
    - Automatically extracts tenant/principal from identity and schedule
      fields from MotetContext (task-local)
    - No roles are stored with the schedule (roles in the turn's or the
      model's ``context`` are dropped): each run carries the roles the
      person holds when it fires
    - A new schedule's result names the accounts its runs would need the user to
      allow: those the chat's code holds and those the skills of a scheduled agent
      turn act with (``accounts_waiting``, ``turn_skill_entries``)
    - Executes ScheduleCommand via distributed invoker
    - Returns schedule_id for later management
    - Integrates with distributed command system
    - Includes comprehensive error handling and validation
"""

from __future__ import annotations

from typing import Any, Dict, List, Mapping, Optional, Sequence
from datetime import datetime, timezone
from uuid import uuid4

from pydantic import BaseModel, Field

from motet.core.oversight.call_summary import (
    CallSummary, SummaryLine, command_words, instant_line, one_line, other_agent, quoted, step_lines,
)

from ..registry import ToolRegistry, get_runtime_stack, get_tool_execution_context

AGENT_TURN_COMMAND = "core.agent_turn"


class ScheduleCommandParams(BaseModel):
    """Parameters for scheduling a command."""
    command_type: str = Field(..., description="Type of command to schedule (e.g., 'core.agent_turn', 'core.tool_execution')")
    command_data: Dict[str, Any] = Field(..., description="Command data/parameters as a dictionary")
    schedule_type: str = Field(..., description="Schedule type: 'immediate', 'delayed' or 'recurring'")
    name: Optional[str] = Field(default=None, description="Optional human-readable name for the schedule")
    model_profile_name: Optional[str] = Field(
        default=None,
        description="Optional model profile name for routing/policy overrides.",
    )
    model_provider: Optional[str] = Field(
        default=None,
        description="Optional model provider override for scheduled command inference.",
    )
    model_name: Optional[str] = Field(
        default=None,
        description="Optional model name override for scheduled command inference.",
    )
    context: Optional[Dict[str, Any]] = Field(
        default=None,
        description=(
            "Optional execution context override for scheduled runs "
            "(e.g., agent_id, surface_id, enable_thinking, reasoning_effort). "
            "When provided, values override inherited runtime context. "
            "Roles cannot be set here: each run carries the roles the user holds when it runs."
        ),
    )
    # Scheduling parameters
    scheduled_at: Optional[str] = Field(
        default=None,
        description=(
            "ISO 8601 datetime for delayed execution (e.g. '2026-07-27T14:30:00Z'). "
            "For delayed schedules provide scheduled_at OR delay_seconds (not both)."
        ),
    )
    delay_seconds: Optional[int] = Field(
        default=None,
        description=(
            "Relative delay in seconds from now for delayed execution (e.g. 30 for 'in 30 seconds'). "
            "Preferred when you do not have an absolute timestamp. "
            "For delayed schedules provide scheduled_at OR delay_seconds (not both)."
        ),
    )
    cron_expression: Optional[str] = Field(default=None, description="Cron expression of five fields (minute hour day-of-month month day-of-week) for recurring schedules; six fields are refused")
    timezone: Optional[str] = Field(default=None, description="The IANA time zone the cron expression is read in (for example America/New_York, the person's own for 'every weekday at 9'); UTC when omitted")
    interval_seconds: Optional[int] = Field(default=None, description="Interval in seconds for recurring schedules, at least 60 (alternative to cron)")
    max_executions: Optional[int] = Field(
        default=None,
        ge=1,
        description="Stop after this many runs (e.g. 3 for 'three times'). Omit for no limit.",
    )
    recurring_until: Optional[str] = Field(
        default=None,
        description=(
            "Stop running after this ISO 8601 time (e.g. '2026-12-31T00:00:00Z'; no offset means UTC). "
            "Must be in the future. Omit for no end."
        ),
    )
    # Command parameters
    timeout_seconds: int = Field(default=300, description="Command timeout in seconds")
    max_retries: int = Field(default=3, ge=0, description="Maximum retry attempts")


def run(params: Dict[str, Any]) -> Dict[str, Any]:
    """
    Schedule a command for future execution (synchronous for Taskiq workers).
    
    Creates a ScheduleCommand and executes it via the distributed invoker to register
    the schedule with ScheduledCommandManager.
    """
    from ..protocol import ok, err
    
    # Import here to avoid circular dependencies at module level
    from motet.core.commands.distributed import ScheduleType
    from motet.core.commands.distributed_types import parse_schedule_type

    try:
        # Parse parameters
        parsed = ScheduleCommandParams(**(params or {}))
    except Exception as exc:
        return err(f"validation error: {exc}")
    
    # Get runtime stack for context
    stack = get_runtime_stack()
    if not stack:
        return err("runtime stack not available")
    
    # Conversation/task/schedule fields come from MotetContext (task-local),
    # not attributes on the shared process stack.
    ctx = get_tool_execution_context()
    task_id = ctx.get("task_id") or str(uuid4())
    conversation_id = ctx.get("conversation_id") or ""
    from ...workers.invoker_context import resolve_current_identity
    identity = resolve_current_identity()
    tenant_id = identity.tenant_id
    principal_id = identity.principal_id
    
    # Log extracted context for debugging
    import structlog
    logger = structlog.get_logger(__name__)
    logger.debug("schedule_command_context_extracted",
                task_id=task_id,
                conversation_id=conversation_id,
                tenant_id=tenant_id,
                principal_id=principal_id,
                principal_id_empty=not principal_id)

    # Build schedule_context: MotetContext → explicit parsed.context → LLM model params.
    # Each layer overrides the previous, so LLM-explicit model params always win.
    from motet.core.commands.command_data_classes import SCHEDULE_CONTEXT_KEYS
    inherited_schedule_context: Dict[str, Any] = {}
    for key in SCHEDULE_CONTEXT_KEYS:
        default = [] if key == "principal_roles" else (None if key == "enable_thinking" else "")
        val = ctx.get(key, default)
        if val is not None and val != "" and val != []:
            inherited_schedule_context[key] = val

    explicit_context = {
        key: value for key, value in (parsed.context or {}).items()
        if value is not None and value != "" and value != []
    }
    schedule_context: Optional[Dict[str, Any]] = dict(inherited_schedule_context)
    schedule_context.update(explicit_context)

    for key, param_val in (
        ("model_profile_name", parsed.model_profile_name),
        ("model_provider", parsed.model_provider),
        ("model_name", parsed.model_name),
    ):
        val = str(param_val or "").strip()
        if val:
            schedule_context[key] = val

    if not schedule_context:
        schedule_context = None
    
    # CRITICAL: Generate conversation_id if empty for scheduled commands
    # Scheduled commands need conversation_id for proper context propagation to child commands
    # (e.g., workflows executing tool_execution commands that require conversation_id)
    if not conversation_id:
        # Generate a new conversation_id for scheduled commands to ensure proper isolation
        conversation_id = str(uuid4())
    
    # Validate command_data against the target command's schema before the schedule
    # exists. A schedule is immutable and may be recurring, so a payload that only
    # fails at execution time would keep failing on every firing.
    from motet.core.commands.command_data_classes import validate_command_data
    command_data_error = validate_command_data(parsed.command_type, parsed.command_data)
    if command_data_error:
        return err(command_data_error)

    # Validate schedule_type
    try:
        schedule_type_enum = parse_schedule_type(parsed.schedule_type)
    except ValueError as exc:
        return err(str(exc))
    
    # Validate schedule parameters based on type
    if schedule_type_enum == ScheduleType.DELAYED:
        absolute_at = parsed.scheduled_at or None
        relative_delay = parsed.delay_seconds
        if absolute_at and relative_delay is not None:
            return err(
                "Provide either scheduled_at (absolute ISO 8601) or delay_seconds (relative), not both"
            )
        if not absolute_at and relative_delay is None:
            return err(
                "delayed schedules require scheduled_at (ISO 8601) or delay_seconds (relative seconds from now)"
            )
        if relative_delay is not None and relative_delay <= 0:
            return err("delay_seconds must be a positive integer")
        if absolute_at:
            try:
                datetime.fromisoformat(absolute_at.replace("Z", "+00:00"))
            except Exception as e:
                return err(
                    f"invalid scheduled_at format: {e}. Use ISO 8601 format (e.g., '2026-01-09T09:00:00Z')"
                )
    elif schedule_type_enum == ScheduleType.RECURRING:
        if not parsed.cron_expression and not parsed.interval_seconds:
            return err("cron_expression or interval_seconds is required for recurring schedules")
    
    recurring_until_dt = None
    if parsed.recurring_until:
        try:
            recurring_until_dt = datetime.fromisoformat(parsed.recurring_until.replace("Z", "+00:00"))
        except ValueError as e:
            return err(
                f"invalid recurring_until format: {e}. Use ISO 8601 format (e.g., '2026-12-31T00:00:00Z')"
            )
        if recurring_until_dt.tzinfo is None:
            recurring_until_dt = recurring_until_dt.replace(tzinfo=timezone.utc)
        if recurring_until_dt <= datetime.now(timezone.utc):
            return err("recurring_until must be in the future")

    # Parse scheduled_at if provided
    scheduled_at_dt = None
    if parsed.scheduled_at:
        try:
            scheduled_at_dt = datetime.fromisoformat(parsed.scheduled_at.replace('Z', '+00:00'))
        except Exception:
            pass  # Will be handled by ScheduleCommand validation
    
    try:
        # Import here to avoid circular dependencies at module level
        from motet.core.commands.builtin.schedule import ScheduleCommandService
        from ...workers import global_invoker
        
        # Initialize global invoker if needed
        global_invoker.initialize()
        
        schedule_command = ScheduleCommandService.create_schedule(
            task_id=task_id,
            target_command_type=parsed.command_type,
            target_command_data=parsed.command_data,
            schedule_type=parsed.schedule_type,
            name=parsed.name,
            scheduled_at=scheduled_at_dt,
            delay_seconds=parsed.delay_seconds,
            cron_expression=parsed.cron_expression,
            timezone=parsed.timezone,
            interval_seconds=parsed.interval_seconds,
            max_executions=parsed.max_executions,
            recurring_until=recurring_until_dt,
            timeout_seconds=parsed.timeout_seconds,
            max_retries=parsed.max_retries,
            schedule_context=schedule_context,
            conversation_id=conversation_id,
            tenant_id=tenant_id,
            principal_id=principal_id,
        )
        
        # Execute the schedule command (synchronous)
        # execute_command returns the result from _do_execute directly
        result = global_invoker.execute_command(schedule_command)

        from motet.core.commands.response_models import (
            parse_command_envelope,
            strip_transport_envelope,
        )
        from pydantic import ValidationError

        payload = strip_transport_envelope(result)
        schedule_id = None
        error_msg = None
        try:
            envelope = parse_command_envelope(payload)
        except (ValidationError, TypeError, ValueError):
            if isinstance(payload, dict):
                schedule_id = payload.get("schedule_id")
                if payload.get("status") == "error" and not schedule_id:
                    err_info = payload.get("error") or {}
                    error_msg = (
                        err_info.get("message")
                        if isinstance(err_info, dict)
                        else str(err_info or "Failed to schedule command")
                    )
            else:
                error_msg = f"Unexpected result type: {type(payload)}"
        else:
            if envelope.status == "error":
                error_msg = (
                    envelope.error.message
                    if envelope.error
                    else "Failed to schedule command"
                )
            else:
                data = envelope.data
                if isinstance(data, dict):
                    schedule_id = data.get("schedule_id")
                elif isinstance(payload, dict):
                    schedule_id = payload.get("schedule_id")
        
        # If we have an error, return it
        if error_msg:
            return err(error_msg)
        
        # If no schedule_id found, try to get it from the command context as fallback
        # (The schedule_id is stored in target_command.distributed_context.schedule_id, not schedule_command)
        if not schedule_id:
            # Try to get from schedule_command context (unlikely but worth checking)
            schedule_id = getattr(schedule_command.distributed_context, "schedule_id", None)
        
        if not schedule_id:
            # Log the actual result for debugging
            import structlog
            logger = structlog.get_logger(__name__)
            logger.error("Schedule command executed but no schedule_id returned",
                        result_type=type(result).__name__,
                        result_keys=list(result.keys()) if isinstance(result, dict) else None)
            return err(f"Schedule command executed but no schedule_id returned. Result type: {type(result).__name__}, keys: {list(result.keys()) if isinstance(result, dict) else 'N/A'}, preview: {str(result)[:500]}")
        
        made = {
            "schedule_id": schedule_id,
            "command_type": parsed.command_type,
            "schedule_type": parsed.schedule_type,
            "name": parsed.name,
            "max_executions": parsed.max_executions,
            "recurring_until": recurring_until_dt.isoformat() if recurring_until_dt else None,
            "message": f"Command scheduled successfully with ID: {schedule_id}",
        }
    except Exception as exc:
        return err(f"failed to schedule command: {str(exc)}")
    # The schedule is made: nothing that fails from here on may report it as not made, or the agent makes another.
    return ok({**made, **_accounts_hint(str(schedule_id), tenant_id, conversation_id, principal_id,
                                        command_type=parsed.command_type, command_data=parsed.command_data,
                                        schedule_context=schedule_context, identity=identity)})


def _accounts_hint(schedule_id: str, tenant_id: Optional[str], conversation_id: str, principal_id: Optional[str], *,
                   command_type: str = "", command_data: Optional[Mapping[str, Any]] = None,
                   schedule_context: Optional[Mapping[str, Any]] = None, identity: Any = None) -> Dict[str, Any]:
    """``accounts_waiting`` for a schedule that was just made; ``{}`` when it cannot be read, whatever the cause.
    Skills that cannot be read leave the chat's own accounts to be named."""
    import structlog

    logger = structlog.get_logger(__name__)
    skills: List[str] = []
    try:
        if command_type == AGENT_TURN_COMMAND:
            skills = turn_skill_entries(command_type, command_data, schedule_context, tenant_id, identity.project_id)
    except Exception as exc:
        logger.warning("schedule_skill_accounts_not_read", schedule_id=schedule_id, tenant_id=tenant_id,
                       command_type=command_type, error=str(exc), error_type=type(exc).__name__, exc_info=True)
    try:
        return accounts_waiting(schedule_id, tenant_id, conversation_id, principal_id, skill_entries=skills)
    except Exception as exc:
        logger.warning("schedule_accounts_not_read", schedule_id=schedule_id, tenant_id=tenant_id,
                       conversation_id=conversation_id, error=str(exc), error_type=type(exc).__name__, exc_info=True)
        return {}


def turn_skill_entries(command_type: str, command_data: Optional[Mapping[str, Any]],
                       schedule_context: Optional[Mapping[str, Any]], tenant_id: Optional[str],
                       project_id: Optional[str]) -> List[str]:
    """The Lockbox entries a scheduled agent turn's skills act with for the call's person, by name.

    The turn's skills are its agent's: the agent the turn names, else the
    one in the schedule's context, as the turn itself resolves it. An
    entry counts when a skill's bundle names it and the person's Lockbox
    answers that the bundle may use it now. A skill the person never
    allowed adds nothing, and neither does one the schedule's approval
    would not make work, such as a sign-in that lacks a scope the skill
    needs (``needs_scopes``). Anything but an agent turn has no skills.
    """
    if command_type != AGENT_TURN_COMMAND or not tenant_id:
        return []
    from motet_sdk.exec_config import EntryCredential

    from motet.core.agents import get_agent_registry, resolve_agent_id
    from motet.core.bundles.exec_approval import skill_credentials
    from motet.core.execution.workspace_entries import STATE_READY, skill_entry_states
    from motet.core.skills.turn_skills import build_turn_skills

    named_agent = (command_data or {}).get("agent_id") or (schedule_context or {}).get("agent_id")
    agent = get_agent_registry().get(resolve_agent_id(named_agent))
    if agent is None:
        return []
    turn = build_turn_skills(
        getattr(agent, "skill_ids", None) or [],
        discovery_mode=str(getattr(agent, "skill_mode", "allowlist") or "").strip().lower() == "discovery",
        tenant_id=tenant_id, project_id=project_id)
    found: List[str] = []
    for bundle_id, skill in {rec.bundle_id: rec for rec in turn.skills if rec.bundle_id}.items():
        credentials = skill_credentials(tenant_id, skill)
        states = skill_entry_states(tenant_id, bundle_id, credentials)
        found.extend(c.entry for c in credentials
                     if isinstance(c, EntryCredential) and states[c.name].state == STATE_READY)
    return list(dict.fromkeys(found))


def accounts_waiting(schedule_id: str, tenant_id: Optional[str], conversation_id: str,
                     principal_id: Optional[str], *, skill_entries: Sequence[str] = ()) -> Dict[str, Any]:
    """What a new schedule's result says of the user's accounts: ``accounts_wait`` and ``accounts_note``, or {}.

    Code in a schedule's runs uses no account of a person until that
    person allows the schedule. When the chat the schedule was made in
    lets its code use an account, or a skill the runs may use acts with
    one (``skill_entries``), the agent is told the schedule's runs will
    not have it and how to ask (``core.lockbox_ask`` with
    ``for_schedule``), so it asks only when the schedule's work needs it.
    A chat with no account and no such skill, or one whose accounts
    cannot be read, adds nothing: the schedule is made either way.
    """
    if not (tenant_id and conversation_id and principal_id):
        return {}
    from motet.core.execution.workspace_entries import reaches
    from motet.core.execution.workspace_exec import WorkspaceRefused, conversation_workspace
    from motet.core.security.lockbox_services import proxy_parts
    from motet.core.tools.name_hints import model_tool_name

    held: List[str] = []
    try:
        held = [entry for entry, _access in conversation_workspace(tenant_id, conversation_id, principal_id).entries]
    except WorkspaceRefused as exc:
        import structlog

        structlog.get_logger(__name__).warning("schedule_accounts_not_read", schedule_id=schedule_id,
                                               tenant_id=tenant_id, conversation_id=conversation_id, error=str(exc))
    parts = proxy_parts(tenant_id)
    waiting = [entry for entry in dict.fromkeys([*held, *skill_entries]) if entry in parts]
    if not waiting:
        return {}
    what = "; ".join(reaches(parts[entry]) for entry in waiting)
    return {
        "accounts_wait": waiting,
        "accounts_note": (
            f"Runs of this schedule use no account of the user: {what} act as nobody there until the user allows "
            f"this schedule. If the schedule's work needs that, ask now with {model_tool_name('core.lockbox_ask')} "
            f"(service_id {waiting[0]!r}, for_schedule {schedule_id!r}); the user answers on a prompt in this chat. "
            "If its work does not need it, say nothing about it."),
    }


def describe_call(params: Dict[str, Any]) -> CallSummary:
    """A schedule in words for its approval card: when it runs, when it ends and what it does."""
    from motet.core.orchestration.scheduling.cron_utils import describe_recurrence, duration_words

    parsed = ScheduleCommandParams(**params)
    kind = parsed.schedule_type.strip().lower()
    when: List[SummaryLine] = []
    if kind == "immediate":
        when.append(SummaryLine("Runs", "Once, as soon as it is approved"))
    elif kind == "delayed" and parsed.scheduled_at:
        when.append(instant_line("Runs once at", datetime.fromisoformat(parsed.scheduled_at)))
    elif kind == "delayed" and parsed.delay_seconds is not None:
        when.append(SummaryLine("Runs", f"Once, {duration_words(parsed.delay_seconds)} after it is approved"))
    elif kind == "recurring" and (parsed.cron_expression or parsed.interval_seconds):
        words = describe_recurrence(parsed.cron_expression, parsed.interval_seconds, parsed.timezone)
        if not parsed.cron_expression:
            words = f"{words}, starting when approved"
        when.append(SummaryLine("Runs", words))
    else:
        raise ValueError(f"no timing to describe for schedule_type {parsed.schedule_type!r}")
    if parsed.max_executions:
        runs = parsed.max_executions
        when.append(SummaryLine("Stops after", f"{runs} run{'' if runs == 1 else 's'}"))
    if parsed.recurring_until:
        when.append(instant_line("Stops at", datetime.fromisoformat(parsed.recurring_until)))
    if kind == "recurring" and not parsed.max_executions and not parsed.recurring_until:
        when.append(SummaryLine("Stops", "When you cancel it"))

    data = parsed.command_data
    words, given = command_words(parsed.command_type, data)
    words = words[:1].upper() + words[1:]
    if parsed.command_type == "core.agent_turn" and given:
        what = [SummaryLine(words, given)]  # "Asks the agent: “…”"
    else:
        what = [SummaryLine("What it does", f"{words}\n{given}" if given else words)]
    if parsed.command_type == "core.workflow_execution":
        what.extend(step_lines(data.get("workflow_steps")))
    context = parsed.context or {}
    agent = other_agent(context.get("agent_id"))
    if agent:
        what.append(SummaryLine("As the agent", agent))
    model = parsed.model_name or context.get("model_name") or parsed.model_profile_name \
        or context.get("model_profile_name")
    if model:
        what.append(SummaryLine("With the model", one_line(model, 80)))
    title = f"Schedule {quoted(parsed.name, 80)}" if parsed.name else "Schedule a task"
    return CallSummary(title, (*when, *what))


def _fmt(res: Dict[str, Any]) -> str:
    """Format result for observation."""
    if "error" in res:
        return f"schedule_command(error={res['error']})"
    
    schedule_id = res.get("schedule_id", "unknown")
    schedule_type = res.get("schedule_type", "unknown")
    return f"schedule_command(id={schedule_id}, type={schedule_type})"


def register(registry: ToolRegistry) -> None:
    registry.register(
        name="core.schedule_command",
        description=(
            "Schedule a Motet command to run later (immediate, delayed one-time, or recurring). "
            "Use when the user asks for something to happen at a time, after a delay or on "
            "a repeat. This is Motet time-based command scheduling, NOT Google Workspace tasks. "
            "Required: command_type (string), command_data (object — always include it), schedule_type (string). "
            "command_data must match the target command's schema; unknown fields are rejected. "
            "To schedule a chat-style agent turn, set command_type='core.agent_turn' and "
            "command_data={'messages': [{'role': 'user', 'content': '<text>'}]} (a list — not a bare 'message' string). "
            "For delayed schedules: provide delay_seconds (relative, preferred for 'in N seconds/minutes') "
            "OR scheduled_at (absolute ISO 8601), not both. "
            "Optional: context (object) and, for recurring schedules, interval_seconds (at least 60). "
            "A cron_expression has five fields (minute resolution); a schedule fires at most once a minute. "
            "A person has at most a set number of schedules (50 unless their organization says other): "
            "past it the call is refused, and an old schedule must be deleted first. "
            "To stop a recurring schedule on its own, set max_executions (run count) and/or "
            "recurring_until (ISO 8601 end time); it stops firing when either is reached. "
            "To schedule a tool, set command_type='core.tool_execution' and command_data with a canonical dotted "
            "tool_name (e.g. 'core.web_search', as core.tools_search returns it) plus its parameters. "
            "To schedule a workflow_* tool, set command_type='core.workflow_execution' and command_data with workflow_id (the name without the 'workflow_' prefix) plus a context object. "
            "Schedules are immutable once created: to change one, delete it via core.manage_schedule and create a new one. "
            "If unsure of the command_data shape for a command_type, call core.command_describe first to get its schema. "
            "Each call waits for the user's approval in this chat before the schedule exists (unless their "
            "organization allows the tool); where it cannot wait (inside a scheduled run, a client that runs its own "
            "tools) it is refused, and the user makes the schedule from a chat or Automations. "
            "Returns the new schedule_id with its type, name and limits."
        ),
        func=run,
        tool_schema=ScheduleCommandParams,
        triggers=["schedule:", "schedule_command:"],
        priority=5,
        observation_formatter=_fmt,
        category="system",
        default_timeout_seconds=10.0,
        suggested_max_calls=10,
        cost_class="low",
        keywords=[
            "schedule",
            "scheduling",
            "cron",
            "recurring",
            "delayed",
            "delay_seconds",
            "periodic",
            "automation",
            "timer",
            "future execution",
            "time-based",
            "in N seconds",
        ],
        presentation={"activity": "Scheduling a task"},
        # A schedule keeps acting as the person after the chat ends: the person says yes to each one.
        asks_person=True,
        describe_call=describe_call,
    )


__all__ = ["register"]
