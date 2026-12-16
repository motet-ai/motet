"""
Motet - Schedules an App Bundle Declares, Reconciled per Install

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-30

Description:
    An ``app`` bundle's ``schedules/<name>.yaml`` (``motet_sdk.schedule_files``,
    kept in the version's catalog as ``schedules``) become schedules of each
    organization that installs it. ``reconcile`` makes an organization's
    schedules owned by the bundle match the version it runs, by declared
    name: it creates new ones, recreates changed ones and cancels removed
    ones; an empty list (an uninstall) cancels them all.

    Each is created through ``core.schedule`` as the organization, owned by
    the bundle (``owner_bundle``, so ``created_by_bundle``), in the project
    the install names (``InstallRecord.schedules_project``, ``default`` when
    empty), running as its ``run_as`` principal or the bundle's namespace,
    and carrying its declared name and a fingerprint of what decides it in
    its context (``declared_schedule``, ``declared_fingerprint``). A schedule
    whose fingerprint is unchanged is left as it is, paused or not. They do
    not count toward the person's and the organization's schedule caps
    (``scheduling.caps``), and are held to the same cadence (at most once a
    minute).

    The organization's admin may change the timing (``cron`` or
    ``interval_seconds``, and ``timezone``) and pause one; both are kept on
    the install (``InstallRecord.schedule_overrides``), so an upgrade keeps
    them. ``enabled: false`` in the file installs it paused.

Dependencies:
    - motet.core.commands.builtin.schedule: core.schedule, run in this process (the platform worker)
    - motet.core.orchestration.scheduling: the organization's schedules, their owner, suspend and delete

Usage:
    from motet.core.bundles.declared_schedules import reconcile

    report = reconcile("acme", "sales-app", catalog["schedules"], project_id="default", overrides={})
    report   # {"created": [...], "updated": [...], "cancelled": [...], "kept": [...], "failed": {...}}

Notes:
    - A target or data the organization cannot run fails that schedule
      only; the report names it, and the install goes on.
    - A platform shared install's declared schedules are not created in
      the organizations that follow it.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Dict, List, Optional

import structlog

logger = structlog.get_logger(__name__)

DECLARED_NAME_KEY = "declared_schedule"
FINGERPRINT_KEY = "declared_fingerprint"
TIMING_KEYS = ("cron", "interval_seconds", "timezone")
DEFAULT_PROJECT = "default"


def effective(schedule: Dict[str, Any], override: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """A declared schedule with the organization's timing override: a cron or an interval replaces both."""
    out = dict(schedule)
    found = dict(override or {})
    if found.get("cron") or found.get("interval_seconds"):
        out["cron"], out["interval_seconds"] = found.get("cron"), found.get("interval_seconds")
        out["timezone"] = None
    if "timezone" in found and out.get("cron"):
        out["timezone"] = found.get("timezone") or None
    if "paused" in found:
        out["enabled"] = not bool(found["paused"])
    return out


def fingerprint(schedule: Dict[str, Any], project_id: str) -> str:
    """What decides a declared schedule's row: everything but its description and whether it is paused."""
    keys = ("target", "data", "cron", "interval_seconds", "timezone", "until", "max_runs", "run_as")
    blob = json.dumps({**{k: schedule.get(k) for k in keys}, "project": project_id}, sort_keys=True, default=str)
    return hashlib.sha256(blob.encode()).hexdigest()[:32]


def _context(schedule: Any) -> Dict[str, Any]:
    context = (schedule.metadata or {}).get("distributed_context") or {}
    return dict((context.get("metadata") or {}) if isinstance(context, dict) else {})


def declared_rows(tenant_id: str, bundle_id: str) -> Dict[str, Any]:
    """The organization's live schedules the bundle declared, by declared name."""
    from motet.core.orchestration.scheduling.manager import ScheduledCommandManager
    from motet.core.orchestration.scheduling.models import ScheduleFilter, ScheduleStatus
    from motet.core.orchestration.scheduling.requests import schedule_owner_bundle

    live = (ScheduleStatus.ACTIVE, ScheduleStatus.PAUSED)
    out: Dict[str, Any] = {}
    for schedule in ScheduledCommandManager().list_schedules(ScheduleFilter(tenant_id=tenant_id, limit=None)):
        name = _context(schedule).get(DECLARED_NAME_KEY)
        if name and schedule_owner_bundle(schedule) == bundle_id and schedule.status in live:
            out[str(name)] = schedule
    return out


def _create(tenant_id: str, bundle_id: str, namespace: str, schedule: Dict[str, Any], project_id: str) -> str:
    """Create one declared schedule through core.schedule; its schedule id. Raises with the reason it refused."""
    from motet.core.commands.builtin.schedule import ScheduleCommand
    from motet.core.commands.command_data_classes import ScheduleData
    from motet.core.commands.response_models import parse_command_envelope

    data = ScheduleData(
        target_command_type=schedule["target"], target_command_data=dict(schedule.get("data") or {}),
        schedule_type="recurring", name=f"{bundle_id}: {schedule['name']}",
        cron_expression=schedule.get("cron"), interval_seconds=schedule.get("interval_seconds"),
        timezone=schedule.get("timezone") if schedule.get("cron") else None,
        max_executions=schedule.get("max_runs"), recurring_until=schedule.get("until"),
        owner_bundle=bundle_id,
        schedule_context={DECLARED_NAME_KEY: schedule["name"], FINGERPRINT_KEY: fingerprint(schedule, project_id)},
    )
    principal = str(schedule.get("run_as") or namespace or bundle_id)
    command = ScheduleCommand(task_id=f"declared-schedule:{tenant_id}:{bundle_id}:{schedule['name']}",
                              tenant_id=tenant_id, principal_id=principal, project_id=project_id, data=data)
    command.counts_toward_caps = False  # one per name per install: never held to the schedule caps
    # core.schedule's work, in this process: deploy runs on the platform worker, which schedules for any organization.
    envelope = parse_command_envelope(command._do_execute({}))
    if envelope.status != "success":
        error = envelope.error
        raise RuntimeError(str(getattr(error, "message", None) or error or "core.schedule failed"))
    return str((envelope.data or {}).get("schedule_id") or "")


def reconcile(tenant_id: str, bundle_id: str, schedules: List[Dict[str, Any]], *, namespace: str = "",
              project_id: str = "", overrides: Optional[Dict[str, Dict[str, Any]]] = None) -> Dict[str, Any]:
    """Make the organization's schedules the bundle declared match ``schedules`` (empty: cancel them all)."""
    from motet.core.orchestration.scheduling.manager import ScheduledCommandManager

    manager = ScheduledCommandManager()
    project = project_id or DEFAULT_PROJECT
    existing = declared_rows(tenant_id, bundle_id)
    wanted = {s["name"]: effective(s, (overrides or {}).get(s["name"])) for s in schedules}
    report: Dict[str, Any] = {"created": [], "updated": [], "cancelled": [], "kept": [], "failed": {}}
    for name, row in existing.items():
        if name not in wanted:
            manager.delete_schedule(row.schedule_id, tenant_id=tenant_id)
            report["cancelled"].append(name)
    for name, schedule in wanted.items():
        row = existing.get(name)
        if row is not None and _context(row).get(FINGERPRINT_KEY) == fingerprint(schedule, project):
            paused = str(getattr(row.status, "value", row.status)) == "paused"
            if paused and schedule["enabled"]:
                manager.resume_schedule(row.schedule_id, tenant_id=tenant_id)
            elif not paused and not schedule["enabled"]:
                manager.suspend_schedule(row.schedule_id, tenant_id=tenant_id)
            report["kept"].append(name)
            continue
        try:
            schedule_id = _create(tenant_id, bundle_id, namespace, schedule, project)
        except Exception as e:
            logger.error("declared_schedule_create_failed", tenant_id=tenant_id, bundle_id=bundle_id, schedule=name,
                         error=str(e), error_type=type(e).__name__)
            report["failed"][name] = str(e)
            continue
        if row is not None:
            manager.delete_schedule(row.schedule_id, tenant_id=tenant_id)
        if not schedule["enabled"]:
            manager.suspend_schedule(schedule_id, tenant_id=tenant_id)
        report["updated" if row is not None else "created"].append(name)
    logger.info("declared_schedules_reconciled", tenant_id=tenant_id, bundle_id=bundle_id,
                **{k: v for k, v in report.items() if k != "failed"}, failed=sorted(report["failed"]))
    return report


__all__ = ["DECLARED_NAME_KEY", "FINGERPRINT_KEY", "TIMING_KEYS", "declared_rows", "effective", "fingerprint",
           "reconcile"]
