"""
Motet - Schedule requests: what a caller may list and change

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-08

Description:
    The listing and the changes (suspend, resume, cancel, delete) a caller
    asks for, scoped to the caller's tenant, project and principal. The
    platform worker runs them for ``core.schedule_list`` and
    ``core.schedule_change``; the schedule tools send those commands to
    the platform worker (``motet.core.workers.platform_request``), so a
    seat never reads or writes a schedule itself.

Dependencies:
    - motet.core.orchestration.scheduling: the manager and models

Usage:
    from motet.core.orchestration.scheduling.requests import list_schedules_for, change_schedule_for, own_schedule
    listing = list_schedules_for(manager, tenant_id="acme", project_id="prod", principal_id="alice")
    mine = own_schedule(manager, "acme", "prod", "alice", sid)   # the ScheduleMetadata, or None
    answer = change_schedule_for(manager, schedule_id=sid, action="suspend",
                                 tenant_id="acme", project_id="prod", principal_id="alice")

Notes:
    - A change refuses a schedule of another tenant, project or principal
      (``PermissionError``) and an action its status does not allow
      (``ValueError``). Resume takes a paused schedule and one that ended
      failed; a failed one past a schedule cap is refused
      (``caps.ScheduleCapReached``, a ``ValueError``).
    - A request that names an ``owner_bundle`` (bundle code, stamped by the
      runtime) sees and changes only the schedules that bundle created
      (``created_by_bundle``, kept in the schedule's stored context).
    - ``own_schedule`` is the one rule for whose schedule it is when a
      person's accounts are at stake: its creator's (``created_by``), in
      the caller's tenant and project. A schedule with no creator is
      nobody's: no card is raised for it and nothing can approve it. The
      Lockbox's approval route and ``core.lockbox_ask`` (through a listing
      with ``own``) both decide it here.
"""

from __future__ import annotations

from typing import Any, Callable, Dict, Optional

from .models import ScheduleFilter, ScheduleMetadata, ScheduleStatus, schedule_target_digest
from motet.core.commands.distributed import ScheduleType

ACTIONS = ("suspend", "resume", "cancel", "delete")
#: The project of a schedule, or a request, that names none.
DEFAULT_PROJECT = "default"


def _iso(value: Any) -> Optional[str]:
    return value.isoformat() if value is not None else None


def _value(enum_or_text: Any) -> str:
    return str(getattr(enum_or_text, "value", enum_or_text))


def schedule_owner_bundle(schedule: ScheduleMetadata) -> Optional[str]:
    """The bundle whose code created ``schedule``, or None (a user, a tool, runtime code)."""
    context = (schedule.metadata or {}).get("distributed_context") or {}
    owner = ((context.get("metadata") or {}) if isinstance(context, dict) else {}).get("created_by_bundle")
    return str(owner) if owner else None


def _owned(schedule: ScheduleMetadata, owner_bundle: Optional[str]) -> bool:
    return not owner_bundle or schedule_owner_bundle(schedule) == owner_bundle


def is_own_schedule(schedule: Optional[ScheduleMetadata], tenant_id: Optional[str], project_id: Optional[str],
                    principal_id: Optional[str]) -> bool:
    """Whether ``schedule`` is ``principal_id``'s own: they made it for themselves, in ``tenant_id`` and
    ``project_id``.

    A schedule with no creator, one someone else made for the person
    (``made_by`` is not ``created_by``: its runs use none of the person's
    accounts), or a caller with no principal, is never anyone's own. A
    schedule or a request with no project is in the default one.
    """
    principal = (principal_id or "").strip()
    if schedule is None or not principal or not (schedule.created_by or "").strip():
        return False
    if schedule.made_by != schedule.created_by:
        return False
    return ((schedule.tenant_id or "") == (tenant_id or "") and schedule.created_by == principal
            and (schedule.project_id or DEFAULT_PROJECT) == (project_id or DEFAULT_PROJECT))


def own_schedule(manager: Any, tenant_id: Optional[str], project_id: Optional[str], principal_id: Optional[str],
                 schedule_id: str) -> Optional[ScheduleMetadata]:
    """The caller's own schedule ``schedule_id`` (``is_own_schedule``), or None: missing, someone else's, or
    nobody's. None never says which."""
    if not tenant_id or not (schedule_id or "").strip():
        return None
    found = manager.get_schedule(schedule_id, tenant_id=tenant_id)
    return found if is_own_schedule(found, tenant_id, project_id, principal_id) else None


def schedule_summary(schedule: ScheduleMetadata, *, include_metadata: bool = True) -> Dict[str, Any]:
    """A schedule as a listing shows it."""
    summary: Dict[str, Any] = {
        "schedule_id": schedule.schedule_id,
        "command_id": schedule.command_id,
        "command_type": schedule.command_type,
        "name": schedule.name,
        "schedule_type": _value(schedule.schedule_type),
        "status": _value(schedule.status),
        "created_at": _iso(schedule.created_at),
        "next_execution_at": _iso(schedule.next_execution_at),
        "last_execution_at": _iso(schedule.last_execution_at),
        "execution_count": schedule.execution_count,
        "max_executions": schedule.max_executions,
        "recurring_until": _iso(schedule.recurring_until),
        "created_by": schedule.created_by or None,
        "made_by": schedule.made_by or None,
        "created_by_bundle": schedule_owner_bundle(schedule),
        # The digest of what it runs, which a person's approval of the schedule names.
        "target": schedule_target_digest(schedule),
    }
    if include_metadata:
        summary.update({
            "cron_expression": schedule.cron_expression,
            "timezone": schedule.timezone,
            "interval_seconds": schedule.interval_seconds,
            "scheduled_at": _iso(schedule.scheduled_at),
            "timeout_seconds": schedule.timeout_seconds,
            "priority": schedule.priority,
            "max_retries": schedule.max_retries,
            "target_worker_id": schedule.target_worker_id,
            "preferred_worker_ids": schedule.preferred_worker_ids,
            "worker_affinity": schedule.worker_affinity,
            "avoid_worker_ids": schedule.avoid_worker_ids,
            "consecutive_failures": schedule.consecutive_failures,
            "last_error": schedule.last_error,
        })
    return summary


def list_schedules_for(
    manager: Any, *, tenant_id: str, project_id: Optional[str], principal_id: Optional[str],
    status: Optional[str] = None, schedule_type: Optional[str] = None, limit: int = 50, offset: int = 0,
    include_metadata: bool = True, schedule_id: Optional[str] = None, owner_bundle: Optional[str] = None,
    own: bool = False,
) -> Dict[str, Any]:
    """The caller's schedules (its tenant and project; its own when it names a principal; its bundle's when it names one).

    With ``schedule_id`` and ``own``, that schedule only when it is the
    caller's own by ``own_schedule``'s rule: one with no creator is not.
    """
    if not tenant_id:
        raise PermissionError("a schedule listing needs the caller's tenant")
    if schedule_id:
        if own:
            found = own_schedule(manager, tenant_id, project_id, principal_id, schedule_id)
            visible = found is not None and _owned(found, owner_bundle)
        else:
            found = manager.get_schedule(schedule_id, tenant_id=tenant_id)
            visible = (found is not None and (not project_id or not found.project_id or found.project_id == project_id)
                       and (not principal_id or not found.created_by or found.created_by == principal_id)
                       and _owned(found, owner_bundle))
        schedules = [schedule_summary(found, include_metadata=include_metadata)] if visible and found else []
        return {"total": len(schedules), "schedules": schedules, "limit": 1, "offset": 0,
                "filters": {"schedule_id": schedule_id, "tenant_id": tenant_id, "project_id": project_id}}
    filters = ScheduleFilter(tenant_id=tenant_id, project_id=project_id or None, created_by=principal_id or None,
                             limit=limit, offset=offset)
    if status:
        try:
            filters.status = ScheduleStatus(status.lower())
        except ValueError as exc:
            raise ValueError(f"invalid status: {status}. Must be one of: "
                             f"{', '.join(s.value for s in ScheduleStatus)}") from exc
    if schedule_type:
        try:
            filters.schedule_type = ScheduleType(schedule_type.lower())
        except ValueError as exc:
            raise ValueError(f"invalid schedule_type: {schedule_type}. Must be one of: "
                             f"{', '.join(t.value for t in ScheduleType)}") from exc
    schedules = [schedule_summary(s, include_metadata=include_metadata) for s in manager.list_schedules(filters)
                 if _owned(s, owner_bundle)]
    return {
        "total": len(schedules),
        "schedules": schedules,
        "limit": limit,
        "offset": offset,
        "filters": {"status": status, "schedule_type": schedule_type, "tenant_id": tenant_id, "project_id": project_id},
    }


def change_schedule_for(
    manager: Any, *, schedule_id: str, action: str, tenant_id: str, project_id: Optional[str],
    principal_id: Optional[str], owner_bundle: Optional[str] = None,
) -> Dict[str, Any]:
    """Suspend, resume, cancel or delete one of the caller's schedules."""
    if action not in ACTIONS:
        raise ValueError(
            f"Unsupported action: {action}. Available actions: {', '.join(ACTIONS)}. Schedule attributes "
            "cannot be modified after creation; delete the schedule and create a new one."
        )
    schedule = manager.get_schedule(schedule_id, tenant_id=tenant_id)
    if schedule is None:
        raise LookupError(f"Schedule not found: {schedule_id}")
    if project_id and schedule.project_id and schedule.project_id != project_id:
        raise PermissionError(f"Schedule {schedule_id} belongs to a different project.")
    if principal_id and schedule.created_by and schedule.created_by != principal_id:
        raise PermissionError(
            f"Schedule {schedule_id} was created by a different user. You can only manage schedules you created."
        )
    if not _owned(schedule, owner_bundle):
        raise PermissionError(f"Schedule {schedule_id} was not created by bundle {owner_bundle!r}; a bundle manages only its own")
    status = schedule.status
    if action == "suspend" and status != ScheduleStatus.ACTIVE:
        raise ValueError("Schedule is already paused" if status == ScheduleStatus.PAUSED
                         else f"Cannot suspend schedule - current status is {_value(status)} (must be active)")
    if action == "resume" and status not in (ScheduleStatus.PAUSED, ScheduleStatus.FAILED):
        raise ValueError("Schedule is already active" if status == ScheduleStatus.ACTIVE
                         else f"Cannot resume schedule - current status is {_value(status)} (must be paused or failed)")
    if action == "resume" and status == ScheduleStatus.FAILED and schedule.is_expired():
        raise ValueError("Cannot resume schedule - it is past its end (recurring_until or max_executions)")
    change: Callable[..., bool] = {
        "suspend": manager.suspend_schedule, "resume": manager.resume_schedule,
        "cancel": manager.cancel_schedule, "delete": manager.delete_schedule,
    }[action]
    if not change(schedule_id, tenant_id=tenant_id):
        raise RuntimeError(f"Failed to {action} schedule: {schedule_id}")
    done = {"suspend": "suspended (paused)", "resume": "resumed", "cancel": "cancelled", "delete": "deleted"}[action]
    answer: Dict[str, Any] = {
        "schedule_id": schedule_id,
        "action": action,
        "status": "success",
        "message": f"Schedule {schedule_id} {done} successfully",
    }
    if action != "delete":
        updated = manager.get_schedule(schedule_id, tenant_id=tenant_id)
        if updated is not None:
            answer.update({
                "current_status": _value(updated.status),
                "name": updated.name,
                "execution_count": updated.execution_count,
                "max_executions": updated.max_executions,
                "recurring_until": _iso(updated.recurring_until),
            })
    return answer


__all__ = ["ACTIONS", "DEFAULT_PROJECT", "change_schedule_for", "is_own_schedule", "list_schedules_for",
           "own_schedule", "schedule_owner_bundle", "schedule_summary"]
