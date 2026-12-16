"""
Motet - Admin Persona Built-In Tools

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-29

Description:
    Read-only admin tools used by the Motet Admin Persona.
    These tools provide cross-cutting operational visibility across workers,
    tasks, schedules, deployments, costs, vault metadata, conversations, and MCP status.
    Task and worker history comes from the command audit record
    (``motet.core.audit.reader``, read with the platform worker's ingest
    login): metadata only, never a command's data, result or events.
    All tools are registered with the `motet_admin.` prefix so `core.motet_admin`
    can be scoped to them via ToolFilter(prefix="motet_admin.").

    A platform admin chats in ``operator``, the staff's organization, on
    that organization's seat, which holds none of the fleet's state. Every
    tool but the conversation summary is a platform read: on the seat it
    asks the platform with ``core.admin_read``, and the platform runs the
    read (``PLATFORM_READS``) once it has checked the caller's signed grant.
    The conversation summary reads the caller's own conversations where it
    runs.

Dependencies:
    - motet.core.security.platform_roles: the platform-admin check on the seat
    - motet.core.workers.platform_request: ``ask_platform`` for each platform read
    - motet.core.audit.reader / task_flow: task lists, a task's commands, its flow graph and summary
    - motet.core.tools.registry: runtime stack and tool execution context (caller identity)

Usage:
    from motet.core.tools.builtin.admin_tools import register
    register(tool_registry)  # registers every motet_admin.* tool

Notes:
    - Every tool is refused on the seat unless the caller's roles hold
      ``motet-admin`` and its tenant is ``operator``, whichever agent offered
      the tool; the platform checks again on the grant, never on the roles
      the seat wrote.
    - The schedule and cost reads act on the caller's tenant, or the tenant
      the admin names. The task reads act on the caller's tenant; a worker's
      recent commands cover every tenant the worker served.
    - The task reads need ``MOTET_AUDIT_DATABASE_URL`` (the platform worker's
      ingest login, whose role reads every tenant), so the query's tenant
      filter is their scope.
"""

from __future__ import annotations

import functools
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple, cast

import structlog
from pydantic import BaseModel, Field

from ..protocol import err, ok
from ..registry import ToolRegistry, get_runtime_stack, get_tool_execution_context
from motet.core.distributed.tenant_keys import normalize_tenant_id

logger = structlog.get_logger(__name__)


def _runtime_context() -> Dict[str, Any]:
    stack = get_runtime_stack()
    principal = getattr(stack, "_principal", None) if stack else None
    from ...workers.invoker_context import resolve_current_identity
    from ...workers.invoker_context import IdentityContext
    from ...security.system_principals import (
        SYSTEM_PRINCIPAL_MCP_MANAGER,
        SYSTEM_TENANT_ID,
        SYSTEM_PROJECT_ID,
    )
    identity = resolve_current_identity(
        system_defaults=IdentityContext(
            principal_id=SYSTEM_PRINCIPAL_MCP_MANAGER,
            tenant_id=SYSTEM_TENANT_ID,
            project_id=SYSTEM_PROJECT_ID,
        ),
    )
    roles = list(getattr(principal, "roles", []) or [])
    ctx = get_tool_execution_context()
    for role in ctx.get("principal_roles") or []:
        if isinstance(role, str) and role:
            roles.append(role)
    role_hint = ctx.get("role")
    if isinstance(role_hint, str) and role_hint:
        roles.append(role_hint)
    return {
        "project_id": identity.project_id,
        "tenant_id": identity.tenant_id,
        "principal_id": identity.principal_id,
        "roles": sorted(set([r for r in roles if isinstance(r, str) and r])),
    }


def _admin_caller() -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """``(caller, None)`` for a platform admin (``motet-admin`` in ``operator``), else ``(None, why not)``."""
    from ...security.platform_roles import is_platform_admin_roles

    try:
        ctx = _runtime_context()
    except Exception as exc:
        logger.warning("admin_tool_caller_identity_failed", error=str(exc), error_type=type(exc).__name__)
        return None, f"admin tools need a caller identity: {exc}"
    if not is_platform_admin_roles(ctx["roles"], ctx["tenant_id"]):
        return None, "admin tools need the platform role ('motet-admin' in the 'operator' organization)"
    return ctx, None


def _platform_only(func: Callable[[Dict[str, Any]], Dict[str, Any]]) -> Callable[[Dict[str, Any]], Dict[str, Any]]:
    """``func`` run where the tool runs, refused unless the caller is a platform admin."""

    @functools.wraps(func)
    def guarded(params: Dict[str, Any]) -> Dict[str, Any]:
        _ctx, refusal = _admin_caller()
        return err(refusal) if refusal else func(params)

    return guarded


def _platform_read(name: str) -> Callable[[Dict[str, Any]], Dict[str, Any]]:
    """The tool ``name`` as a request to the platform (``core.admin_read``), refused here first unless the caller is a platform admin."""

    def ask(params: Dict[str, Any]) -> Dict[str, Any]:
        ctx, refusal = _admin_caller()
        if ctx is None:
            return err(refusal or "admin tools need a caller identity")
        try:
            from ...commands.builtin.admin_read import admin_read
            from ...commands.command_data_classes import AdminReadData
            from ...workers.platform_request import ask_platform

            answer = ask_platform(
                admin_read, AdminReadData(tool=name, params=dict(params or {})),
                tenant_id=ctx["tenant_id"], project_id=ctx["project_id"], principal_id=ctx["principal_id"],
            )
        except Exception as exc:
            logger.warning("admin_tool_platform_read_failed", tool=name, error=str(exc), error_type=type(exc).__name__)
            return err(f"the platform did not answer {name}: {exc}")
        result = answer.get("answer") if isinstance(answer, dict) else None
        return result if isinstance(result, dict) else err(f"the platform's answer to {name} was not a tool result")

    ask.__name__ = f"ask_platform_{name.rsplit('.', 1)[-1]}"
    return ask


def _audit_url() -> str:
    """The platform worker's audit record login (``MOTET_AUDIT_DATABASE_URL``); the task reads need it."""
    from ...audit.ingest import audit_database_url

    url = audit_database_url()
    if not url:
        raise RuntimeError("the audit record is not readable on this worker (no MOTET_AUDIT_DATABASE_URL)")
    return url


def _jsonable(value: Any) -> Any:
    """``value`` with every datetime as ISO 8601 text, so a tool result carries audit rows as JSON."""
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {key: _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    return value


def _recent_tasks(tenant_id: str, *, hours: int, started_by: Optional[str], limit: int) -> List[Dict[str, Any]]:
    """The tenant's tasks in the last ``hours`` from the audit record, newest first (``reader.list_tasks`` rows)."""
    from ...audit.reader import AuditQuery, list_tasks

    query = AuditQuery(tenant_id=tenant_id, root_command_type=started_by or None, limit=limit,
                       since=datetime.now(timezone.utc) - timedelta(hours=hours))
    return list_tasks(query, admin=False, url=_audit_url(), switch_role=False)


def _task_commands(tenant_id: str, task_id: str) -> Tuple[List[Dict[str, Any]], bool]:
    """One task's commands from the audit record, oldest first, a resumable command's slices merged; and whether the read was capped."""
    from ...audit.reader import task_commands
    from ...audit.task_flow import merge_slices

    rows, truncated = task_commands(tenant_id, task_id, admin=False, url=_audit_url(), switch_role=False)
    return merge_slices(rows), truncated


class AdminWorkerSummaryParams(BaseModel):
    """How many workers to include."""

    limit: int = Field(default=50, ge=1, le=500, description="Maximum workers to return (1-500, default 50).")


def run_get_worker_summary(params: Dict[str, Any]) -> Dict[str, Any]:
    try:
        parsed = AdminWorkerSummaryParams(**(params or {}))
        from ...distributed.seats.lifecycle import get_lifecycle_service
        from ...distributed.worker_readiness import get_readiness_service

        readiness = get_readiness_service()
        lifecycle = get_lifecycle_service()
        all_workers = readiness.get_all_workers()

        workers: List[Dict[str, Any]] = []
        unhealthy_ids: List[str] = []
        for wid, info in list(all_workers.items())[: parsed.limit]:
            metrics = lifecycle.get_worker_health_metrics(wid)
            healthy = metrics.is_healthy() if metrics else True
            if not healthy:
                unhealthy_ids.append(wid)
            workers.append(
                {
                    "worker_id": wid,
                    "state": getattr(getattr(info, "state", None), "value", str(getattr(info, "state", "unknown"))),
                    "serves": list(getattr(info, "serves", []) or []),
                    "active_commands": int(getattr(info, "active_commands", 0) or 0),
                    "max_concurrency": int(getattr(info, "max_concurrency", 0) or 0),
                    "tool_count": int(getattr(info, "tool_count", 0) or 0),
                    "mcp_tool_count": int(getattr(info, "mcp_tool_count", 0) or 0),
                    "healthy": healthy,
                    "last_heartbeat": getattr(info, "last_heartbeat", 0),
                }
            )

        return ok({"total_workers": len(all_workers), "unhealthy_workers": unhealthy_ids, "workers": workers})
    except Exception as exc:
        logger.warning("admin_tool_get_worker_summary_failed", error=str(exc), error_type=type(exc).__name__)
        return err(f"failed to get worker summary: {exc}")


class AdminWorkerDetailParams(BaseModel):
    """The worker to inspect."""

    worker_id: str = Field(..., description="Worker ID, as the worker summary lists it.")
    task_limit: int = Field(default=20, ge=1, le=200, description="Maximum recent commands to include (1-200, default 20).")


#: The fields of an audit row a worker's recent commands keep.
_WORKER_COMMAND_FIELDS = ("command_id", "command_type", "task_id", "tenant_id", "status", "created_at", "duration_ms",
                          "tool_name", "workflow_id", "model_name", "error_class")


def _worker_commands(worker_id: str, *, limit: int) -> List[Dict[str, Any]]:
    """The worker's commands of the last day from the audit record, newest first, every tenant's (metadata only)."""
    from ...audit.reader import AuditQuery, list_events

    query = AuditQuery(worker_id=worker_id, limit=limit, since=datetime.now(timezone.utc) - timedelta(days=1))
    rows, _cursor = list_events(query, admin=True, url=_audit_url(), switch_role=False)
    return [_jsonable({key: row.get(key) for key in _WORKER_COMMAND_FIELDS}) for row in rows]


def run_get_worker_detail(params: Dict[str, Any]) -> Dict[str, Any]:
    try:
        parsed = AdminWorkerDetailParams(**(params or {}))
        from ...distributed.seats.lifecycle import get_lifecycle_service
        from ...distributed.worker_readiness import get_readiness_service

        readiness = get_readiness_service()
        lifecycle = get_lifecycle_service()
        info = readiness.get_worker_info(parsed.worker_id)
        if not info:
            return err(f"worker not found: {parsed.worker_id}")

        metrics = lifecycle.get_worker_health_metrics(parsed.worker_id)
        rows = _worker_commands(parsed.worker_id, limit=parsed.task_limit)
        return ok(
            {
                "worker_id": parsed.worker_id,
                "state": getattr(getattr(info, "state", None), "value", str(getattr(info, "state", "unknown"))),
                "serves": list(getattr(info, "serves", []) or []),
                "implements": list(getattr(info, "implements", []) or []),
                "active_commands": int(getattr(info, "active_commands", 0) or 0),
                "max_concurrency": int(getattr(info, "max_concurrency", 0) or 0),
                "tool_count": int(getattr(info, "tool_count", 0) or 0),
                "mcp_tool_count": int(getattr(info, "mcp_tool_count", 0) or 0),
                "tools": list(getattr(info, "tools", []) or []),
                "health": {
                    "healthy": metrics.is_healthy() if metrics else True,
                    "cpu_usage_percent": getattr(metrics, "cpu_usage_percent", 0.0) if metrics else 0.0,
                    "memory_usage_mb": getattr(metrics, "memory_usage_mb", 0.0) if metrics else 0.0,
                },
                "recent_commands": rows,
            }
        )
    except Exception as exc:
        logger.warning("admin_tool_get_worker_detail_failed", error=str(exc), error_type=type(exc).__name__)
        return err(f"failed to get worker detail: {exc}")


class AdminTaskHistoryParams(BaseModel):
    """Filters for recent task history."""

    limit: int = Field(default=50, ge=1, le=200, description="Maximum tasks to return, newest first (1-200, default 50).")
    hours: int = Field(default=24, ge=1, le=720, description="How far back to look, in hours (1-720, default 24).")
    status: Optional[str] = Field(
        default=None,
        description=(
            "Only tasks whose starting command is in this status: dispatched, started, suspended, completed, "
            "failed or cancelled."
        ),
    )
    started_by: Optional[str] = Field(
        default=None,
        description="Only tasks started by this command type, e.g. 'core.agent_turn' or 'core.workflow_execution'.",
    )


def _task_row(row: Dict[str, Any]) -> Dict[str, Any]:
    """One task list row as a tool returns it: the audit record's task row, its status the starting command's."""
    return cast(Dict[str, Any], _jsonable({**row, "status": row.get("root_status") or "unknown"}))


def _task_history(parsed: AdminTaskHistoryParams, *, task_id_contains: str = "") -> Dict[str, Any]:
    """The caller's tenant's recent tasks matching ``parsed`` (and a task id fragment), as a tool result."""
    from ...audit.reader import MAX_LIMIT

    ctx = _runtime_context()
    post_filtered = bool(parsed.status or task_id_contains)
    rows = _recent_tasks(ctx["tenant_id"], hours=parsed.hours, started_by=parsed.started_by,
                         limit=MAX_LIMIT if post_filtered else parsed.limit)
    if parsed.status:
        rows = [row for row in rows if (row.get("root_status") or "") == parsed.status.strip().lower()]
    if task_id_contains:
        rows = [row for row in rows if task_id_contains in str(row.get("task_id") or "").lower()]
    tasks = [_task_row(row) for row in rows[: parsed.limit]]
    return ok({"tenant_id": ctx["tenant_id"], "hours": parsed.hours, "total_tasks": len(tasks), "tasks": tasks})


def run_get_task_history(params: Dict[str, Any]) -> Dict[str, Any]:
    try:
        return _task_history(AdminTaskHistoryParams(**(params or {})))
    except Exception as exc:
        logger.warning("admin_tool_get_task_history_failed", error=str(exc), error_type=type(exc).__name__)
        return err(f"failed to get task history: {exc}")


class AdminSearchTasksParams(AdminTaskHistoryParams):
    """Task history filters plus a task ID fragment."""

    task_id_contains: str = Field(
        ..., min_length=1, description="Case-insensitive part of the task ID, e.g. its first 8 characters."
    )


def run_search_tasks(params: Dict[str, Any]) -> Dict[str, Any]:
    try:
        parsed = AdminSearchTasksParams(**(params or {}))
        return _task_history(parsed, task_id_contains=parsed.task_id_contains.strip().lower())
    except Exception as exc:
        logger.warning("admin_tool_search_tasks_failed", error=str(exc), error_type=type(exc).__name__)
        return err(f"failed to search tasks: {exc}")


class AdminTaskDetailParams(BaseModel):
    """The task to inspect."""

    task_id: str = Field(..., description="Task ID to read, as task history, a log line or a trace names it.")
    command_limit: int = Field(
        default=200, ge=1, le=2000,
        description="Maximum commands to return, oldest first (1-2000, default 200); the summary covers them all.",
    )


def _task_read(params: Dict[str, Any], *, graph: bool) -> Dict[str, Any]:
    """One task of the caller's tenant from the audit record: its summary and commands, and with ``graph`` its flow graph."""
    from ...audit.task_flow import flow_graph, flow_summary

    parsed = AdminTaskDetailParams(**(params or {}))
    ctx = _runtime_context()
    commands, capped = _task_commands(ctx["tenant_id"], parsed.task_id)
    if not commands:
        return err(f"no commands of task {parsed.task_id} in {ctx['tenant_id']} on the audit record "
                   "(rows arrive within 30 seconds)")
    shown = commands[: parsed.command_limit]
    answer: Dict[str, Any] = {
        "task_id": parsed.task_id, "tenant_id": ctx["tenant_id"], "summary": flow_summary(commands),
        "commands": shown, "truncated": capped or len(shown) < len(commands),
    }
    if graph:
        answer["execution_flow"] = flow_graph(shown)
    return ok(_jsonable(answer))


def run_get_task_detail(params: Dict[str, Any]) -> Dict[str, Any]:
    try:
        return _task_read(params, graph=False)
    except Exception as exc:
        logger.warning("admin_tool_get_task_detail_failed", error=str(exc), error_type=type(exc).__name__)
        return err(f"failed to get task detail: {exc}")


class AdminTaskFlowParams(AdminTaskDetailParams):
    """The task whose flow to read."""


def run_get_task_flow(params: Dict[str, Any]) -> Dict[str, Any]:
    try:
        return _task_read(params, graph=True)
    except Exception as exc:
        logger.warning("admin_tool_get_task_flow_failed", error=str(exc), error_type=type(exc).__name__)
        return err(f"failed to get task flow: {exc}")


class AdminScheduleSummaryParams(BaseModel):
    """Filters for the schedule summary."""

    status: Optional[str] = Field(
        default=None, description="Only schedules with this status: active, paused, completed, cancelled, failed, expired."
    )
    limit: int = Field(default=100, ge=1, le=500, description="Maximum schedules to return (at most 200 are read).")
    tenant_id: Optional[str] = Field(
        default=None,
        description="The organization whose schedules to list, in every project. Omit for your own organization and project.",
    )


def run_get_schedule_summary(params: Dict[str, Any]) -> Dict[str, Any]:
    try:
        parsed = AdminScheduleSummaryParams(**(params or {}))
        ctx = _runtime_context()
        from ...orchestration.scheduling.manager import ScheduledCommandManager
        from ...orchestration.scheduling.requests import list_schedules_for

        # Runs on the platform worker, which holds the schedules: every user's, not one principal's.
        named = normalize_tenant_id(parsed.tenant_id)
        listing = list_schedules_for(
            ScheduledCommandManager(), tenant_id=named or ctx["tenant_id"],
            project_id=None if named else ctx["project_id"], principal_id=None,
            status=parsed.status, limit=min(parsed.limit, 200),
        )
        keep = ("schedule_id", "name", "command_type", "status", "schedule_type", "next_execution_at",
                "last_execution_at", "execution_count", "max_executions", "recurring_until", "last_error")
        rows = [{key: row.get(key) for key in keep} for row in listing.get("schedules") or []]
        failures = sum(1 for row in rows if row.get("last_error"))
        return ok({"total_schedules": len(rows), "recent_failures": failures, "schedules": rows})
    except Exception as exc:
        logger.warning("admin_tool_get_schedule_summary_failed", error=str(exc), error_type=type(exc).__name__)
        return err(f"failed to get schedule summary: {exc}")


class AdminDeploySummaryParams(BaseModel):
    """How many bundles to include."""

    limit: int = Field(default=100, ge=1, le=500, description="Maximum bundles to return (1-500, default 100).")


def run_get_deploy_summary(params: Dict[str, Any]) -> Dict[str, Any]:
    try:
        parsed = AdminDeploySummaryParams(**(params or {}))
        from ...distributed.redis_manager import get_sync_redis_client
        from motet.core.bundles.bundle_catalog import _list_all_catalogs
        from motet.core.bundles.bundle_registry_ops import _get_bundle_history

        redis_client = get_sync_redis_client("admin_tools")
        catalogs = _list_all_catalogs(redis_client)
        bundles = []
        for bundle_id, cat in sorted(catalogs.items())[: parsed.limit]:
            history = _get_bundle_history(redis_client, bundle_id)
            latest = history[-1] if history else {}
            bundles.append(
                {
                    "bundle_id": bundle_id,
                    "bundle_version": cat.get("bundle_version"),
                    "commands": len(cat.get("commands", []) or []),
                    "tools": len(cat.get("tools", []) or []),
                    "workflows": len(cat.get("workflows", []) or []),
                    "agents": len(cat.get("agents", []) or []),
                    "mcp_servers": len(cat.get("mcp_servers", []) or []),
                    "last_event": latest.get("event"),
                    "last_event_at": latest.get("at"),
                }
            )
        return ok({"total_bundles": len(bundles), "bundles": bundles})
    except Exception as exc:
        logger.warning("admin_tool_get_deploy_summary_failed", error=str(exc), error_type=type(exc).__name__)
        return err(f"failed to get deploy summary: {exc}")


class AdminDeployHistoryParams(BaseModel):
    """The bundle whose deploy history to read."""

    bundle_id: str = Field(..., description="Bundle ID (its manifest name), as the deploy summary lists it.")
    limit: int = Field(default=50, ge=1, le=500, description="Maximum history entries to return, newest first (default 50).")


def run_get_deploy_history(params: Dict[str, Any]) -> Dict[str, Any]:
    try:
        parsed = AdminDeployHistoryParams(**(params or {}))
        from ...distributed.redis_manager import get_sync_redis_client
        from motet.core.bundles.bundle_catalog import _get_worker_state
        from motet.core.bundles.bundle_registry_ops import _get_bundle_history

        redis_client = get_sync_redis_client("admin_tools")
        history = _get_bundle_history(redis_client, parsed.bundle_id)
        worker_state = _get_worker_state(redis_client, parsed.bundle_id)
        return ok({"bundle_id": parsed.bundle_id, "history": list(reversed(history))[: parsed.limit], "worker_state": worker_state})
    except Exception as exc:
        logger.warning("admin_tool_get_deploy_history_failed", error=str(exc), error_type=type(exc).__name__)
        return err(f"failed to get deploy history: {exc}")


class AdminCostSummaryParams(BaseModel):
    """The day to summarize."""

    date: Optional[str] = Field(default=None, description="Day to summarize as YYYY-MM-DD (UTC). Omit for today.")
    include_by_principal: bool = Field(default=True, description="Break the totals down by user (default true).")
    tenant_id: Optional[str] = Field(default=None, description="The organization to summarize. Omit for your own.")


def run_get_cost_summary(params: Dict[str, Any]) -> Dict[str, Any]:
    try:
        parsed = AdminCostSummaryParams(**(params or {}))
        ctx = _runtime_context()
        from motet.core.cost import get_cost_tracking_service

        # Runs on the platform worker, which holds the cost record.
        tenant = normalize_tenant_id(parsed.tenant_id) or ctx["tenant_id"]
        service = get_cost_tracking_service()
        answer: Dict[str, Any] = {"tenant_id": tenant, "daily_summary": service.get_daily_summary(tenant, date_key=parsed.date)}
        if parsed.include_by_principal:
            answer["by_principal"] = service.get_daily_summary_by_principal(tenant, date_key=parsed.date)
        return ok(answer)
    except Exception as exc:
        logger.warning("admin_tool_get_cost_summary_failed", error=str(exc), error_type=type(exc).__name__)
        return err(f"failed to get cost summary: {exc}")


class AdminConversationCostParams(BaseModel):
    conversation_id: str = Field(..., description="Conversation ID to read cost totals for")
    tenant_id: Optional[str] = Field(
        default=None,
        description="Tenant whose cost totals to read (default: caller tenant)",
    )
    include_children: bool = Field(
        default=False,
        description=(
            "Also sum totals for isolated child conversation_ids "
            "(workflow conversation_scope children and spawn children)"
        ),
    )


def run_get_conversation_cost(params: Dict[str, Any]) -> Dict[str, Any]:
    try:
        parsed = AdminConversationCostParams(**(params or {}))
        ctx = _runtime_context()
        from motet.core.cost import get_cost_tracking_service

        # Runs on the platform worker, which holds the cost record.
        tenant = normalize_tenant_id(parsed.tenant_id) or ctx["tenant_id"]
        return ok(get_cost_tracking_service().get_conversation_cost_summary(
            tenant, parsed.conversation_id, include_children=bool(parsed.include_children),
        ))
    except Exception as exc:
        logger.warning("admin_tool_get_conversation_cost_failed", error=str(exc), error_type=type(exc).__name__)
        return err(f"failed to get conversation cost: {exc}")


class AdminVaultSummaryParams(BaseModel):
    """Filters for the credential metadata listing."""

    limit: int = Field(default=100, ge=1, le=1000, description="Maximum credentials to return (1-1000, default 100).")
    credential_type: Optional[str] = Field(
        default=None,
        description=(
            "Only this type: api_key, bearer_token, oauth_token, database_password, ssh_key, "
            "certificate, service_account_key, custom."
        ),
    )
    include_all: bool = Field(
        default=False,
        description="List every user's credentials in the tenant, not only yours.",
    )


def run_get_vault_summary(params: Dict[str, Any]) -> Dict[str, Any]:
    try:
        parsed = AdminVaultSummaryParams(**(params or {}))
        ctx = _runtime_context()
        import os

        if os.getenv("MOTET_VAULT_RESOLVE_URL", "").strip():
            # A worker that reads single credentials through the API holds no
            # vault key: there is nothing to summarize here, and building the
            # service would only fail oddly.
            return err("vault summary is not available on a worker without the platform vault key")
        from ...security.vault_service import CredentialType, DistributedVaultService

        vault = DistributedVaultService()
        cred_type = None
        if parsed.credential_type:
            try:
                cred_type = CredentialType(parsed.credential_type)
            except ValueError:
                return err(f"invalid credential_type: {parsed.credential_type}")

        include_all = bool(parsed.include_all)
        rows = vault.list_credentials(
            principal_id=ctx["principal_id"],
            tenant_id=ctx["tenant_id"],
            project_id=ctx["project_id"],
            credential_type=cred_type,
            include_all=include_all,
        )
        out = []
        for row in rows[: parsed.limit]:
            item = row.model_dump(mode="json")
            item.pop("encrypted_data", None)
            out.append(item)
        return ok({"total_credentials": len(out), "include_all": include_all, "credentials": out})
    except Exception as exc:
        logger.warning("admin_tool_get_vault_summary_failed", error=str(exc), error_type=type(exc).__name__)
        return err(f"failed to get vault summary: {exc}")


class AdminConversationSummaryParams(BaseModel):
    """How many conversations to include."""

    limit: int = Field(default=50, ge=1, le=500, description="Maximum conversations to return, newest first (default 50).")
    include_children: bool = Field(
        default=False,
        description=(
            "Attach child_conversation_ids (workflow conversation_scope "
            "children indexed under each conversation) for cycle observability"
        ),
    )


def run_get_conversation_summary(params: Dict[str, Any]) -> Dict[str, Any]:
    try:
        parsed = AdminConversationSummaryParams(**(params or {}))
        ctx = _runtime_context()
        from ...conversations.registry import list_conversations_sync

        convs = list_conversations_sync(
            project_id=ctx["project_id"],
            tenant_id=ctx["tenant_id"],
            principal_id=ctx["principal_id"],
            limit=parsed.limit,
        )
        if parsed.include_children:
            from ...conversations.lineage import list_child_conversations_sync

            convs = [dict(c) for c in convs]
            for conv in convs:
                cid = str(conv.get("id") or "").strip()
                if not cid:
                    continue
                children = list_child_conversations_sync(
                    tenant_id=ctx["tenant_id"], conversation_id=cid
                )
                if children:
                    conv["child_conversation_ids"] = children
        return ok({"total_conversations": len(convs), "conversations": convs})
    except Exception as exc:
        logger.warning("admin_tool_get_conversation_summary_failed", error=str(exc), error_type=type(exc).__name__)
        return err(f"failed to get conversation summary: {exc}")


class AdminBundleCatalogParams(BaseModel):
    """The bundle whose catalog to read."""

    bundle_id: str = Field(..., description="Bundle ID (its manifest name), as the deploy summary lists it.")


def run_get_bundle_catalog(params: Dict[str, Any]) -> Dict[str, Any]:
    try:
        parsed = AdminBundleCatalogParams(**(params or {}))
        from ...distributed.redis_manager import get_sync_redis_client
        from motet.core.bundles.bundle_catalog import _get_catalog

        redis_client = get_sync_redis_client("admin_tools")
        catalog = _get_catalog(redis_client, parsed.bundle_id)
        if not catalog:
            return err(f"bundle catalog not found: {parsed.bundle_id}")
        return ok(catalog)
    except Exception as exc:
        logger.warning("admin_tool_get_bundle_catalog_failed", error=str(exc), error_type=type(exc).__name__)
        return err(f"failed to get bundle catalog: {exc}")


class AdminMcpStatusParams(BaseModel):
    """How much MCP detail to include."""

    include_workers: bool = Field(default=True, description="Include the per-worker rows, not only the totals (default true).")


def run_get_mcp_status(params: Dict[str, Any]) -> Dict[str, Any]:
    try:
        parsed = AdminMcpStatusParams(**(params or {}))
        from ...distributed.worker_readiness import get_readiness_service

        readiness = get_readiness_service()
        all_workers = readiness.get_all_workers()
        workers = []
        total_mcp_tools = 0
        for wid, info in all_workers.items():
            tools = list(getattr(info, "tools", []) or [])
            mcp_tools = [t for t in tools if isinstance(t, str) and t.startswith("mcp.")]
            total_mcp_tools += len(mcp_tools)
            workers.append(
                {
                    "worker_id": wid,
                    "mcp_tool_count": len(mcp_tools),
                    "mcp_tools_preview": mcp_tools[:20],
                    "warmup_completed": bool(getattr(info, "warmup_completed", False)),
                    "last_heartbeat": getattr(info, "last_heartbeat", 0),
                }
            )
        payload: Dict[str, Any] = {"workers_total": len(all_workers), "total_mcp_tools": total_mcp_tools}
        if parsed.include_workers:
            payload["workers"] = workers
        return ok(payload)
    except Exception as exc:
        logger.warning("admin_tool_get_mcp_status_failed", error=str(exc), error_type=type(exc).__name__)
        return err(f"failed to get mcp status: {exc}")



@dataclass(frozen=True)
class _AdminTool:
    """One ``motet_admin.*`` tool: its read, its parameters and how it is offered."""

    name: str
    read: Callable[[Dict[str, Any]], Dict[str, Any]]
    schema: type
    description: str
    timeout_seconds: float
    max_calls: int
    activity: str  # the tool's row in a client's activity rail
    cost_class: str = "low"
    # A platform read runs on the platform worker (``core.admin_read``); otherwise where the tool runs.
    platform: bool = True


ADMIN_TOOLS: Tuple[_AdminTool, ...] = (
    _AdminTool(
        "motet_admin.get_worker_summary", run_get_worker_summary, AdminWorkerSummaryParams,
        (
            'List workers with health, state, the components each serves and load (active vs max commands). '
            "Use when triaging slow or failing work across the fleet (start here); for one worker's recent "
            'tasks use motet_admin.get_worker_detail instead. Returns total_workers, the unhealthy worker IDs '
            'and one row per worker.'
        ),
        timeout_seconds=5.0, max_calls=3, activity="Listing workers",
    ),
    _AdminTool(
        "motet_admin.get_worker_detail", run_get_worker_detail, AdminWorkerDetailParams,
        (
            "Read one worker's state, served and implemented components, health and its commands of the last "
            'day from the audit record (any organization). Use after motet_admin.get_worker_summary flags a '
            "worker; do not use it to scan the fleet. Returns the worker's registration, health and its recent "
            'commands: type, task, status, timing and what each acted on, never data or results.'
        ),
        timeout_seconds=8.0, max_calls=3, activity="Reading a worker's state",
    ),
    _AdminTool(
        "motet_admin.get_task_history", run_get_task_history, AdminTaskHistoryParams,
        (
            "List your organization's recent tasks from the audit record, newest first: what started each, its "
            'status, how many commands ran and failed, who it ran for. Filter by window, status or the starting '
            'command type. Use to see what ran recently or which tasks failed; to match a task ID fragment use '
            'motet_admin.search_tasks, and for one task use motet_admin.get_task_detail. Returns total_tasks and '
            'one row per task; metadata only.'
        ),
        timeout_seconds=6.0, max_calls=4, activity="Listing recent tasks",
    ),
    _AdminTool(
        "motet_admin.search_tasks", run_search_tasks, AdminSearchTasksParams,
        (
            "Find your organization's recent tasks whose ID contains a fragment, with the same window, status and "
            'starting-command filters as motet_admin.get_task_history. Use when you have part of a task ID (from a '
            'log or the user); without one, motet_admin.get_task_history is enough. Returns total_tasks and the '
            'matching rows; only the window is searched (the newest 200 tasks in it).'
        ),
        timeout_seconds=6.0, max_calls=4, activity="Searching tasks",
    ),
    _AdminTool(
        "motet_admin.get_task_detail", run_get_task_detail, AdminTaskDetailParams,
        (
            "Read one task of your organization from the audit record: a summary (wall time, counts by status, "
            'worker and command type, slowest step) and its commands oldest first, each with status, worker, '
            'timing, error class and what it acted on (tool, workflow, model, agent loop round). Use when a task '
            'failed or stalled; for which command dispatched which use motet_admin.get_task_flow. Never returns '
            'command data, results or events.'
        ),
        timeout_seconds=10.0, max_calls=3, activity="Reading a task's record",
    ),
    _AdminTool(
        "motet_admin.get_task_flow", run_get_task_flow, AdminTaskFlowParams,
        (
            "Read one task's flow from the audit record: everything motet_admin.get_task_detail returns plus the "
            'graph of which command dispatched which (nodes and parent-to-child edges). Use to follow how a task '
            'fanned out once you know its ID; to browse tasks use motet_admin.get_task_history. Returns the '
            'summary, the commands and execution_flow; metadata only, never data or results.'
        ),
        timeout_seconds=10.0, max_calls=3, activity="Reading a task's flow",
    ),
    _AdminTool(
        "motet_admin.get_schedule_summary", run_get_schedule_summary, AdminScheduleSummaryParams,
        (
            'Summarize every schedule in your organization and project, or in a named organization (all '
            'users): status, next and last run, run count and last error. Use when checking whether schedules '
            'are firing or failing; to pause or delete one, use core.manage_schedule instead. Returns '
            'total_schedules, recent_failures and one row per schedule.'
        ),
        timeout_seconds=6.0, max_calls=3, activity="Summarizing schedules",
    ),
    _AdminTool(
        "motet_admin.get_deploy_summary", run_get_deploy_summary, AdminDeploySummaryParams,
        (
            'List deployed bundles with version, counts of commands/tools/workflows/agents/MCP servers and '
            'the latest registry event (install, uninstall, withdrawn) and its time. Use for an overview of '
            "what is deployed; do not use it for one bundle's details (motet_admin.get_bundle_catalog lists "
            'its names, motet_admin.get_deploy_history its deploys). Returns total_bundles and one row per '
            'bundle.'
        ),
        timeout_seconds=6.0, max_calls=3, activity="Listing deployed bundles",
    ),
    _AdminTool(
        "motet_admin.get_deploy_history", run_get_deploy_history, AdminDeployHistoryParams,
        (
            "Read one bundle's deploy history (newest first) and which workers have it loaded. Use when a "
            'deploy failed or a bundle is missing on some workers; do not use it for an overview of all '
            'bundles (motet_admin.get_deploy_summary). Returns the history entries and the per-worker state.'
        ),
        timeout_seconds=8.0, max_calls=3, activity="Reading a bundle's deploy history",
    ),
    _AdminTool(
        "motet_admin.get_cost_summary", run_get_cost_summary, AdminCostSummaryParams,
        (
            "Read one day's model cost and token usage for your organization or a named one, optionally by "
            "user. Use for daily spend questions; for one conversation's cost use "
            "motet_admin.get_conversation_cost instead. Returns the day's totals and, when asked, per-user "
            'rows.'
        ),
        timeout_seconds=5.0, max_calls=3, activity="Checking daily cost",
    ),
    _AdminTool(
        "motet_admin.get_conversation_cost", run_get_conversation_cost, AdminConversationCostParams,
        (
            'Read exact running cost totals for one conversation_id (optional include_children for isolated '
            'child conversation ids). Use when asked what a conversation cost; for a whole day use '
            'motet_admin.get_cost_summary instead. Returns the cost and token totals.'
        ),
        timeout_seconds=8.0, max_calls=5, activity="Checking a conversation's cost",
    ),
    _AdminTool(
        "motet_admin.get_vault_summary", run_get_vault_summary, AdminVaultSummaryParams,
        (
            'List vault credential metadata visible to you: name, type, owner and dates, never secret values. '
            'Use to check which credentials exist or are expiring; do not use it to read a secret. Returns '
            'total_credentials and one row per credential. Not available on workers without the platform '
            'vault key.'
        ),
        timeout_seconds=8.0, max_calls=3, activity="Listing stored credentials",
    ),
    _AdminTool(
        "motet_admin.get_conversation_summary", run_get_conversation_summary, AdminConversationSummaryParams,
        (
            'List your recent conversations in this tenant and project, newest first. Use to find a '
            'conversation_id for cost or task lookups; it shows only your own conversations, not other '
            "users'. Returns total_conversations and one row per conversation."
        ),
        timeout_seconds=5.0, max_calls=3, activity="Listing recent conversations", platform=False,
    ),
    _AdminTool(
        "motet_admin.get_bundle_catalog", run_get_bundle_catalog, AdminBundleCatalogParams,
        (
            "Read one deployed bundle's catalog: the names of its commands, tools, workflows, agents, MCP "
            'servers and model profiles. Use to see what a bundle provides; do not use it for deploy status '
            '(motet_admin.get_deploy_history). Returns the catalog, or an error when the bundle is not '
            'deployed.'
        ),
        timeout_seconds=5.0, max_calls=3, activity="Reading a bundle's catalog",
    ),
    _AdminTool(
        "motet_admin.get_mcp_status", run_get_mcp_status, AdminMcpStatusParams,
        (
            'Snapshot MCP tool availability across workers: total MCP tools and, per worker, the tool count, '
            'a preview of names and whether warmup finished. Use when MCP tools are missing or calls fail on '
            'some workers; to find an MCP tool for a task use core.tools_search instead. Returns the totals '
            'and per-worker rows.'
        ),
        timeout_seconds=6.0, max_calls=3, activity="Checking MCP tools across workers",
    ),
)

#: The admin reads the platform runs for ``core.admin_read``: tool name to its read.
PLATFORM_READS: Dict[str, Callable[[Dict[str, Any]], Dict[str, Any]]] = {t.name: t.read for t in ADMIN_TOOLS if t.platform}


def register(registry: ToolRegistry) -> None:
    for tool in ADMIN_TOOLS:
        registry.register(
            name=tool.name, description=tool.description,
            func=_platform_read(tool.name) if tool.platform else _platform_only(tool.read),
            tool_schema=tool.schema, category="motet_admin", default_timeout_seconds=tool.timeout_seconds,
            suggested_max_calls=tool.max_calls, cost_class=tool.cost_class,
            presentation={"activity": tool.activity},
        )


__all__ = ["ADMIN_TOOLS", "PLATFORM_READS", "register"]
