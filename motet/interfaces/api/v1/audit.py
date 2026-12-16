"""
Motet - Audit API: the history of what ran

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-13

Description:
    Read access to the command audit record: one row per command with who
    it ran for, where, when and how it ended. Newest first, paged with an
    opaque cursor.

    GET /api/v1/audit             rows, filterable by principal, command
                                  type, status, conversation, task and
                                  time, with the name and email of each
                                  principal on the page;
                                  ``reads=exceptions`` keeps the access
                                  rows that are exceptions to privacy,
                                  ``reads=files`` every recorded open or
                                  download of a file; filterable by
                                  person, basis and grant;
                                  ``reads=credentials`` every read of a
                                  credential (each use of a person's
                                  lockbox entry among them), filterable
                                  by person, entry (the command type
                                  ``credential_read:lockbox:<entry>``)
                                  and what used it (``used_by``)
    GET /api/v1/audit/principals  people to filter by, found by name, email
                                  or id
    GET /api/v1/audit/tasks       recent tasks, one row each (their root
                                  command, how many commands ran and failed)
    GET /api/v1/audit/tasks/{id}  one task's commands in order, the flow graph
                                  and a summary; metadata only, no content
    GET /api/v1/audit/commands/{id}/content
                                  "Show inputs and result": one command's
                                  data and result, from its working state
                                  while it lasts, else the activity record;
                                  the command's owner reads it, anyone else
                                  inside a case covering them or with a
                                  reason (an access row), never under off

    Who sees what:
    - A user sees their own commands in their own tenant.
    - A tenant admin (role ``tenant-admin``) sees their tenant.
    - A platform admin sees any tenant, or every tenant when no tenant is
      selected; a read beyond their own tenant is itself recorded
      (``api.audit_read`` under ``platform``).
    The database enforces the same scope: a tenant read runs under a role
    that row-level security holds to that tenant.

Dependencies:
    - ....core.audit.reader: the scoped queries
    - ....core.observability.seat_logs: which rows can have seat log lines
    - ..shared.principals: principal names and emails from the directory
    - ....core.privacy.access: the access bases an access row names
    - ..shared.auth / ..shared.scope: the caller and the Manage scope
    - fastapi / pydantic: the router and the typed response

Usage:
    curl -H "Authorization: Bearer $TOKEN" \
        "http://localhost:8000/api/v1/audit?tenant_id=acme&status=failed&since=2026-10-08T00:00:00Z&limit=50"
    curl -H "Authorization: Bearer $TOKEN" \
        "http://localhost:8000/api/v1/audit/principals?tenant_id=acme&q=acme"
    curl -H "Authorization: Bearer $TOKEN" "http://localhost:8000/api/v1/audit/tasks?tenant_id=acme"
    curl -H "Authorization: Bearer $TOKEN" "http://localhost:8000/api/v1/audit/tasks/$TASK_ID?tenant_id=acme"

Notes:
    - 503 when this API process has no audit read database
      (``MOTET_AUDIT_READ_DATABASE_URL``).
    - Payloads, results, prompts and credentials are never in the record.
    - ``principals`` names who each row ran for and, on an access row, the
      person whose content it read (``subject_id``). A principal the API
      has not authenticated since the directory began has no entry; the
      page shows its id.
    - ``may_have_log_lines`` is false for a row whose command writes no
      seat log lines under its id (a model call, most core commands), so
      Manage does not offer a logs link that opens an empty window.
    - The task reads serve Manage's Tasks and Task Flow on every stack, with
      no debug mode: the record holds no content. A task's rows appear
      within the ingest interval (30 seconds).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Literal, Optional, Tuple

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
import structlog

from ....core.privacy.access import AccessBasis
from ....core.types import Principal
from ..shared.auth import get_authenticated_principal, is_platform_admin, is_tenant_admin
from ..shared.models import PrincipalLabel
from ..shared.principals import resolve_principals, search_principals
from ..shared.scope import ManageAppScope, authorize_manage_app_scope, get_manage_app_scope

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/api/v1/audit", tags=["audit"])

class AuditEvent(BaseModel):
    """One command in the audit record."""

    created_at: datetime = Field(..., description="When the command was created (its envelope's time)")
    command_id: str = Field(..., description="Command id", json_schema_extra={"example": "5f0c…"})
    command_type: Optional[str] = Field(None, description="Command type", json_schema_extra={"example": "core.agent_turn"})
    status: str = Field(..., description="dispatched, started, suspended, completed, failed or cancelled")
    tenant_id: str = Field(..., description="Tenant the command ran for")
    principal_id: Optional[str] = Field(None, description="Principal the command ran for")
    project_id: Optional[str] = Field(None, description="Project the command ran in; on a use of a lockbox entry, "
                                      "the project it was used in", json_schema_extra={"example": "default"})
    task_id: Optional[str] = Field(None, description="Task the command belongs to")
    conversation_id: Optional[str] = Field(None, description="Conversation the command belongs to")
    parent_command_id: Optional[str] = Field(None, description="The command that dispatched this one")
    root_command_id: Optional[str] = Field(None, description="The first command of the work this belongs to")
    worker_id: Optional[str] = Field(None, description="Worker or seat that ran it")
    agent_id: Optional[str] = Field(None, description="Agent, when a turn ran it")
    model_provider: Optional[str] = Field(None, description="Model provider, when known")
    model_name: Optional[str] = Field(None, description="Model name, when known")
    dispatched_at: Optional[datetime] = Field(None, description="When it was enqueued")
    started_at: Optional[datetime] = Field(None, description="When a worker started it")
    finished_at: Optional[datetime] = Field(None, description="When it last finished a slice")
    duration_ms: Optional[int] = Field(None, description="Execution time of the last slice, in milliseconds")
    resume_epoch: Optional[int] = Field(None, description="How many times a resumable command was resumed")
    error_class: Optional[str] = Field(None, description="Exception class of a failure")
    recorded_by: List[str] = Field(default_factory=list, description="Which sides reported it: dispatch, execute, api")
    detail: Optional[str] = Field(
        None,
        description="A note an API action recorded with its row, such as the reason an admin gave for viewing "
                    "a person's memory facts",
        json_schema_extra={"example": "Support ticket 4411: the user asked what is stored"},
    )
    tool_name: Optional[str] = Field(None, description="The tool a tool call ran (its name, never its arguments)",
                                     json_schema_extra={"example": "mcp.github.search_issues"})
    workflow_id: Optional[str] = Field(None, description="The workflow a workflow command ran",
                                       json_schema_extra={"example": "web_research"})
    loop_iteration: Optional[int] = Field(None, description="The agent loop round that issued the command",
                                          json_schema_extra={"example": 2})
    subject_id: Optional[str] = Field(None, description="On an access row, the person whose content was read")
    access_basis: Optional[str] = Field(
        None, description="On an access row, what allowed the read: case, reason, support_share, approval or review",
        json_schema_extra={"example": "case"})
    grant_id: Optional[str] = Field(None, description="On an access row, the grant the read stood on (a case's id)")
    item_ref: Optional[str] = Field(None, description="On an access row, the item read, as kind:id",
                                    json_schema_extra={"example": "file:art_9f2c"})
    may_have_log_lines: bool = Field(
        False,
        description="Whether seat log lines can exist under this command's id: a failed command, a tool call or a "
                    "bundle's own command. False for a model call and other core commands, which write none.",
    )


class AuditEventList(BaseModel):
    """A page of the audit record, newest first."""

    events: List[AuditEvent] = Field(..., description="Rows on this page")
    count: int = Field(..., description="Rows on this page", json_schema_extra={"example": 50})
    next_cursor: Optional[str] = Field(None, description="Pass as cursor for the next page; absent on the last page")
    tenant_id: Optional[str] = Field(None, description="Tenant read; absent when every tenant was read")
    principal_id: Optional[str] = Field(None, description="Principal the rows were limited to, if any")
    principals: Dict[str, PrincipalLabel] = Field(
        default_factory=dict,
        description="Name and email of each principal on this page that the directory knows, by principal id",
    )


class TaskRow(BaseModel):
    """One task in the audit record: the work one request started, folded from its commands."""

    task_id: str = Field(..., description="Task id", json_schema_extra={"example": "5f0c2b1e-7d7a-4d3b-9a39-2f4b1c9e8a10"})
    tenant_id: str = Field(..., description="Tenant the task ran for")
    started_at: datetime = Field(..., description="When its first command was created")
    last_at: Optional[datetime] = Field(None, description="When its last command last finished or started")
    command_count: int = Field(..., description="Commands the task ran", json_schema_extra={"example": 12})
    failed_count: int = Field(..., description="Commands that failed", json_schema_extra={"example": 0})
    root_command_type: Optional[str] = Field(None, description="The command that started the task",
                                             json_schema_extra={"example": "core.agent_turn"})
    status: str = Field(..., description="The root command's status; unknown until its row is recorded",
                        json_schema_extra={"example": "completed"})
    principal_id: Optional[str] = Field(None, description="Principal the task ran for")
    conversation_id: Optional[str] = Field(None, description="Conversation the task belongs to")
    project_id: Optional[str] = Field(None, description="Project the task ran in")


class TaskList(BaseModel):
    """Recent tasks, newest first."""

    tasks: List[TaskRow] = Field(..., description="Tasks in the window, newest first")
    count: int = Field(..., description="Tasks returned", json_schema_extra={"example": 25})
    since: datetime = Field(..., description="Start of the window read")
    tenant_id: Optional[str] = Field(None, description="Tenant read; absent when every tenant was read")
    principals: Dict[str, PrincipalLabel] = Field(default_factory=dict,
                                                  description="Name and email of each principal named, by id")


class TaskFlowNode(BaseModel):
    """One command in a task's flow graph."""

    id: str = Field(..., description="Command id")
    type: str = Field(..., description="Command type", json_schema_extra={"example": "core.tool_execution"})
    status: str = Field(..., description="Its status")
    worker_id: Optional[str] = Field(None, description="Worker or seat that ran it")
    duration_ms: Optional[int] = Field(None, description="Execution time of its last slice, in milliseconds")
    created_at: Optional[datetime] = Field(None, description="When it was created")


class TaskFlowEdge(BaseModel):
    """A command dispatching another."""

    source: str = Field(..., description="The dispatching command's id")
    target: str = Field(..., description="The dispatched command's id")
    type: str = Field("triggers", description="Edge kind")


class TaskFlowGraph(BaseModel):
    """Which command dispatched which."""

    nodes: List[TaskFlowNode] = Field(..., description="One node per command")
    edges: List[TaskFlowEdge] = Field(..., description="Parent to child")


class TaskFlow(BaseModel):
    """One task's commands, flow graph and summary, from the audit record (metadata only, no content)."""

    task_id: str = Field(..., description="Task id")
    tenant_id: Optional[str] = Field(None, description="Tenant read; absent when every tenant was read")
    commands: List[AuditEvent] = Field(..., description=(
        "The task's commands, oldest first; a resumable command's slices folded into one (its latest status, "
        "summed execution time, highest resume epoch)"))
    execution_flow: TaskFlowGraph = Field(..., description="Which command dispatched which")
    summary: Dict[str, Any] = Field(..., description=(
        "total_commands, total_duration_ms (wall time), status_breakdown, worker_breakdown, "
        "command_type_breakdown, slowest_command, success_rate"))
    truncated: bool = Field(False, description="Whether the task has more commands than the read returns (2,000)")
    principals: Dict[str, PrincipalLabel] = Field(default_factory=dict,
                                                  description="Name and email of each principal named, by id")


class PrincipalList(BaseModel):
    """People the caller may filter the audit record by."""

    principals: List[PrincipalLabel] = Field(..., description="Matching people, most recently seen first")
    count: int = Field(..., description="People returned", json_schema_extra={"example": 3})
    tenant_id: Optional[str] = Field(None, description="Tenant searched; absent when every tenant was searched")


@router.get(
    "",
    response_model=AuditEventList,
    summary="List the command audit record",
    description=(
        "Rows of the command audit record, newest first. A user sees their own commands; a tenant admin "
        "sees their tenant; a platform admin sees any tenant, or every tenant when none is selected. With "
        "reads=exceptions, only the reads of a person's content that are exceptions to privacy (a case, a "
        "reason, a support share, an approval, a review: Manage's Access to people's data); with reads=files, "
        "every open and download of a file by anyone but its owner (Manage's File activity). Each access row "
        "names whose content, on what basis, under which grant and which item. With reads=credentials, every "
        "read of a credential: a use of a person's lockbox entry is a row of type credential_read:lockbox:<entry> "
        "that names the person, what used it (used_by filters on it) and the entry's kind, never a value."
    ),
    responses={
        200: {"description": "A page of rows"},
        400: {"description": "Invalid cursor"},
        401: {"description": "Unauthorized"},
        403: {"description": "Foreign tenant, or another principal's commands without an admin role"},
        503: {"description": "The audit record is not readable from this API process"},
    },
)
async def list_audit(
    principal_id: Optional[str] = Query(None, description="Only this principal's commands"),
    command_type: Optional[str] = Query(None, description="Only this command type", json_schema_extra={"example": "core.agent_turn"}),
    status: Optional[str] = Query(None, description="Only this status", json_schema_extra={"example": "failed"}),
    conversation_id: Optional[str] = Query(None, description="Only this conversation"),
    task_id: Optional[str] = Query(None, description="Only this task"),
    subject_id: Optional[str] = Query(None, description="Only reads of this person's content"),
    access_basis: Optional[AccessBasis] = Query(None, description="Only access rows on this basis"),
    grant_id: Optional[str] = Query(None, description="Only access rows under this grant (a case's id)"),
    reads: Optional[Literal["exceptions", "files", "credentials"]] = Query(
        None,
        description="Only access rows: exceptions (reads of a person's content on a case, a reason, a support "
                    "share, an approval or a review) or files (every open and download of a file by anyone but "
                    "its owner, shared files included); or credentials (every read of a credential: a bundle's "
                    "read of a vault row and each use of a person's lockbox entry)",
        json_schema_extra={"example": "exceptions"},
    ),
    used_by: Optional[str] = Query(
        None, description="Only rows this recorded: on a credential read, what used the lockbox entry (mcp:{server})",
        json_schema_extra={"example": "mcp:github"}),
    since: Optional[datetime] = Query(None, description="Created at or after (ISO 8601)"),
    until: Optional[datetime] = Query(None, description="Created before (ISO 8601)"),
    limit: int = Query(50, ge=1, le=200, description="Rows per page"),
    cursor: Optional[str] = Query(None, description="next_cursor from the previous page"),
    scope: ManageAppScope = Depends(get_manage_app_scope),
    principal: Principal = Depends(get_authenticated_principal),
) -> AuditEventList:
    """List audit rows the caller may see, newest first."""
    import asyncio

    from ....core.audit.reader import AuditQuery, list_events

    if access_basis is AccessBasis.OWNER:
        raise HTTPException(status_code=422, detail="An owner's own reads are not recorded")
    tenant_id, principal_id, platform_admin = _read_scope(principal, scope, principal_id)
    query = AuditQuery(
        tenant_id=tenant_id, principal_id=principal_id, command_type=command_type, status=status,
        conversation_id=conversation_id, task_id=task_id, subject_id=subject_id,
        access_basis=access_basis.value if access_basis else None, grant_id=grant_id, reads=reads,
        recorded_by=(used_by or "").strip() or None, since=since, until=until, limit=limit, cursor=cursor,
    )
    try:
        rows, next_cursor = await asyncio.to_thread(list_events, query, admin=platform_admin)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        logger.error("audit_read_failed", tenant_id=tenant_id, error=str(exc), exc_info=True)
        raise HTTPException(status_code=503, detail="The audit record could not be read")
    _record_cross_tenant_read(principal, tenant_id, platform_admin)
    names = await resolve_principals(_directory_tenants(tenant_id), _principals_named(rows))
    return AuditEventList(
        events=[_event(row) for row in rows], count=len(rows), next_cursor=next_cursor,
        tenant_id=tenant_id, principal_id=principal_id, principals=names,
    )


def _read_scope(principal: Principal, scope: ManageAppScope,
                principal_id: Optional[str]) -> Tuple[Optional[str], Optional[str], bool]:
    """(tenant, principal, platform admin) a read covers: a person only their own rows, an admin the tenant's."""
    from ....core.audit.reader import read_database_url

    authorized = authorize_manage_app_scope(principal, scope)
    platform_admin = is_platform_admin(principal)
    if not platform_admin and not is_tenant_admin(principal, authorized.tenant_id):
        if principal_id and principal_id != principal.id:
            raise HTTPException(status_code=403, detail="Only your own commands without an admin role")
        principal_id = principal.id
    if not read_database_url():
        raise HTTPException(status_code=503, detail="The audit record is not readable from this API process")
    return authorized.tenant_id, principal_id, platform_admin


class CommandContent(BaseModel):
    """One command's data and result, and where they came from."""

    command_id: str = Field(..., description="The command", json_schema_extra={"example": "5f0c2d3e-…"})
    source: Literal["working_state", "activity_record", "none"] = Field(
        ..., description="working_state (kept a few minutes after the command), activity_record (kept while a "
                         "case's diagnostics part recorded its scope), or none (no longer kept anywhere)")
    data: Optional[Any] = Field(None, description="What the command was given")
    result: Optional[Any] = Field(None, description="What it returned, or its error")
    kept_until: Optional[str] = Field(None, description="When the activity record deletes it (ISO 8601)")
    read_errors: Dict[str, str] = Field(default_factory=dict,
                                        description="Parts that are stored but do not open, by name")
    access_basis: str = Field(..., description="Why the caller may read it: owner, case or reason",
                              json_schema_extra={"example": "owner"})


def _record_cross_tenant_read(principal: Principal, tenant_id: Optional[str], platform_admin: bool) -> None:
    """A platform admin's read beyond their own tenant goes on the record."""
    from ....core.audit.reader import note_cross_tenant_read

    note_cross_tenant_read(principal.id, principal.tenant_id, tenant_id, platform_admin=platform_admin)


def _principals_named(rows: List[Dict]) -> List[Optional[str]]:
    """Every principal a page of rows names: who each ran for, and whose content an access row read."""
    return [pid for row in rows for pid in (row.get("principal_id"), row.get("subject_id"))]


def _event(row: Dict) -> AuditEvent:
    from ....core.observability.seat_logs import command_may_have_lines

    return AuditEvent(**{
        **row, "recorded_by": list(row.get("recorded_by") or []),
        "may_have_log_lines": command_may_have_lines(row.get("command_type"), row.get("status")),
    })


def _directory_tenants(tenant_id: Optional[str]) -> Optional[List[str]]:
    """The tenants whose directory a read covers: the one read, or every tenant (None) for an all-tenants read."""
    return [tenant_id] if tenant_id else None


@router.get(
    "/principals",
    response_model=PrincipalList,
    summary="Find people to filter the audit record by",
    description=(
        "People in the tenant whose display name or email contains q (any case), or whose principal id is q, most "
        "recently seen first; without q, the most recently seen. A tenant admin searches their tenant and a platform "
        "admin any tenant, or every tenant when none is selected. Anyone else gets only themselves."
    ),
    responses={
        200: {"description": "Matching people"},
        401: {"description": "Unauthorized"},
        403: {"description": "Foreign tenant"},
        503: {"description": "The principal directory could not be read"},
    },
)
async def list_audit_principals(
    q: Optional[str] = Query(None, description="Part of a name or email, or a principal id",
                             json_schema_extra={"example": "acme"}),
    limit: int = Query(20, ge=1, le=100, description="People to return"),
    scope: ManageAppScope = Depends(get_manage_app_scope),
    principal: Principal = Depends(get_authenticated_principal),
) -> PrincipalList:
    """Find people in the caller's scope by name, email or id."""
    from ....core.security.principal_directory import principal_label

    authorized = authorize_manage_app_scope(principal, scope)
    if not is_platform_admin(principal) and not is_tenant_admin(principal, authorized.tenant_id):
        name, email = principal_label(principal)
        me = PrincipalLabel(principal_id=principal.id, display_name=name or None, email=email or None,
                            last_seen_at=None)
        text = (q or "").strip().lower()
        matches = not text or text == principal.id.lower() or text in name.lower() or text in email.lower()
        return PrincipalList(principals=[me] if matches else [], count=1 if matches else 0,
                             tenant_id=authorized.tenant_id)
    try:
        found = await search_principals(_directory_tenants(authorized.tenant_id), q or "", limit=limit)
    except Exception as exc:
        logger.error("audit_principal_search_failed", tenant_id=authorized.tenant_id, error=str(exc), exc_info=True)
        raise HTTPException(status_code=503, detail="The principal directory could not be read")
    return PrincipalList(principals=found, count=len(found), tenant_id=authorized.tenant_id)


#: The task list's window when no ``since`` is given.
TASK_WINDOW = timedelta(hours=24)


@router.get(
    "/tasks",
    response_model=TaskList,
    summary="List recent tasks",
    description=(
        "Recent tasks from the audit record, newest first, one row each: the command that started it, how many "
        "commands ran and failed, who it ran for. A user sees their own tasks; a tenant admin the tenant's; a "
        "platform admin any tenant, or every tenant when none is selected. The window is the last 24 hours unless "
        "since is given; root_command_type keeps the tasks one command type started (core.agent_turn, a workflow, "
        "a schedule's command). Metadata only: no command data or result."
    ),
    responses={
        200: {"description": "Tasks in the window"},
        401: {"description": "Unauthorized"},
        403: {"description": "Foreign tenant, or another principal's tasks without an admin role"},
        503: {"description": "The audit record is not readable from this API process"},
    },
)
async def list_audit_tasks(
    principal_id: Optional[str] = Query(None, description="Only this principal's tasks"),
    conversation_id: Optional[str] = Query(None, description="Only this conversation's tasks"),
    root_command_type: Optional[str] = Query(
        None, description="Only tasks started by this command type (the task's root command)",
        json_schema_extra={"example": "core.agent_turn"}),
    since: Optional[datetime] = Query(None, description="Started at or after (ISO 8601); default 24 hours ago"),
    until: Optional[datetime] = Query(None, description="Started before (ISO 8601)"),
    limit: int = Query(100, ge=1, le=200, description="Tasks to return"),
    scope: ManageAppScope = Depends(get_manage_app_scope),
    principal: Principal = Depends(get_authenticated_principal),
) -> TaskList:
    """Recent tasks the caller may see, newest first."""
    import asyncio

    from ....core.audit.reader import AuditQuery, list_tasks

    tenant_id, principal_id, platform_admin = _read_scope(principal, scope, principal_id)
    since = since or datetime.now(timezone.utc) - TASK_WINDOW
    query = AuditQuery(tenant_id=tenant_id, principal_id=principal_id, conversation_id=conversation_id,
                       root_command_type=root_command_type, since=since, until=until, limit=limit)
    try:
        rows = await asyncio.to_thread(list_tasks, query, admin=platform_admin)
    except Exception as exc:
        logger.error("audit_task_list_failed", tenant_id=tenant_id, error=str(exc), exc_info=True)
        raise HTTPException(status_code=503, detail="The audit record could not be read")
    _record_cross_tenant_read(principal, tenant_id, platform_admin)
    names = await resolve_principals(_directory_tenants(tenant_id), [row.get("principal_id") for row in rows])
    tasks = [TaskRow(**{**row, "status": row.get("root_status") or "unknown"}) for row in rows]
    return TaskList(tasks=tasks, count=len(tasks), since=since, tenant_id=tenant_id, principals=names)


@router.get(
    "/tasks/{task_id}",
    response_model=TaskFlow,
    summary="Get one task's flow",
    description=(
        "One task's commands from the audit record, oldest first, with the graph of which command dispatched "
        "which and a summary. Same scopes as the task list (a user sees only their own commands of it). Metadata "
        "only: what a step acted on is named (tool, workflow, model, loop round), never its data or result."
    ),
    responses={
        200: {"description": "The task's flow"},
        401: {"description": "Unauthorized"},
        403: {"description": "Foreign tenant, or another principal's commands without an admin role"},
        404: {"description": "No commands of this task in the caller's scope"},
        503: {"description": "The audit record is not readable from this API process"},
    },
)
async def get_audit_task(
    task_id: str,
    scope: ManageAppScope = Depends(get_manage_app_scope),
    principal: Principal = Depends(get_authenticated_principal),
) -> TaskFlow:
    """One task's commands, flow graph and summary."""
    import asyncio

    from ....core.audit.reader import task_commands
    from ....core.audit.task_flow import flow_graph, flow_summary, merge_slices

    tenant_id, principal_id, platform_admin = _read_scope(principal, scope, None)
    try:
        rows, truncated = await asyncio.to_thread(
            task_commands, tenant_id, task_id, admin=platform_admin, principal_id=principal_id)
    except Exception as exc:
        logger.error("audit_task_read_failed", tenant_id=tenant_id, task_id=task_id, error=str(exc), exc_info=True)
        raise HTTPException(status_code=503, detail="The audit record could not be read")
    if not rows:
        raise HTTPException(status_code=404, detail="No commands of this task in your scope (yet: rows arrive "
                                                    "within 30 seconds)")
    _record_cross_tenant_read(principal, tenant_id, platform_admin)
    commands = merge_slices(rows)  # a resumable command's slices, as one command
    names = await resolve_principals(_directory_tenants(tenant_id), _principals_named(commands))
    return TaskFlow(task_id=task_id, tenant_id=tenant_id, commands=[_event(row) for row in commands],
                    execution_flow=TaskFlowGraph.model_validate(flow_graph(commands)), summary=flow_summary(commands),
                    truncated=truncated, principals=names)


@router.get(
    "/commands/{command_id}/content",
    response_model=CommandContent,
    summary="Read one command's inputs and result",
    description=(
        "One command's data and result: from its working state while it lasts (two times its timeout, at least "
        "five minutes), else from the activity record (kept while a case's diagnostics part recorded its scope). "
        "Content: the person the command ran for reads it; an admin of the organization reads another person's "
        "inside an open case covering them, or with a reason (5 to 500 characters), each read written to Audit "
        "first; under the organization's off setting nobody else does."
    ),
    responses={
        200: {"description": "The command's content (source none when it is no longer kept)"},
        401: {"description": "Unauthorized"},
        403: {"description": "A case or reason is needed (reason_needed), or admin data access is off "
                            "(admin_access_off)"},
        404: {"description": "No such command in the caller's scope"},
        503: {"description": "The record, the check or the Audit row is unavailable; nothing was read"},
    },
)
async def get_command_content(
    command_id: str,
    reason: Optional[str] = Query(None, description="An admin's reason to read another person's command, "
                                  "recorded in Audit"),
    scope: ManageAppScope = Depends(get_manage_app_scope),
    principal: Principal = Depends(get_authenticated_principal),
) -> CommandContent:
    """The command's inputs and result, after the access check."""
    import asyncio

    from ....core.activity.content import command_content
    from ....core.observability.seat_logs import command_owners
    from ....core.privacy.access import Item, ItemKind
    from ..shared.content_access import authorize_content_read

    tenant_id = authorize_manage_app_scope(principal, scope).tenant_id
    if not tenant_id:
        raise HTTPException(status_code=400, detail="Choose an organization to read its commands")
    try:
        owners = await asyncio.to_thread(command_owners, tenant_id, [command_id])
    except Exception as exc:
        logger.error("command_owner_unreadable", tenant_id=tenant_id, error=str(exc), exc_info=True)
        raise HTTPException(status_code=503, detail="The command's record could not be read")
    if command_id not in owners:
        raise HTTPException(status_code=404, detail="No such command in this organization")
    owner, project_id = owners[command_id]
    item = Item(ItemKind.COMMAND, command_id, owner, tenant_id, project_id)
    access = await authorize_content_read(principal, item, action="api.command_content_read", reason=reason)
    try:
        content = await asyncio.to_thread(command_content, tenant_id, project_id, command_id)
    except Exception as exc:
        logger.error("command_content_unreadable", tenant_id=tenant_id, command_id=command_id, error=str(exc),
                     error_type=type(exc).__name__, exc_info=True)
        raise HTTPException(status_code=503, detail="The command's content could not be read right now")
    return CommandContent(command_id=command_id, source=content["source"], data=content["data"],
                          result=content["result"], kept_until=content.get("kept_until"),
                          read_errors=content["read_errors"], access_basis=access.basis.value)
