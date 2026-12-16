"""
Motet - A schedule's accounts: what its runs need of its creator's Lockbox, and the runs that were refused

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-20

Description:
    Code in a schedule's runs uses none of a person's accounts until the
    schedule's creator approves that schedule for the account (a use
    record whose consumer is ``schedule:{id}``). This module says, once
    and on the server, what a schedule's row shows of that:

    - ``schedule_accounts``: each account the schedule's runs need, with
      whether it is approved, at which level, and ``stale`` when the
      approval names another target than the one the schedule runs now
      (``lockbox_uses.approval_changed``) or another definition of the
      organization's own service. An account is needed when the
      creator approved or switched off this schedule for it, when a run
      was refused it, or when the chat the schedule runs in lets the
      agent's own code use it (``lockbox_uses.workspace_use``, the rule a
      chat turn's workspace is granted by).
    - The refused runs: a fire whose code wanted an entry and read none
      for want of approval records it (``record_refused_run``), one row per
      schedule and entry, the latest run. The schedule's row offers the
      same approval as the thread's card for it; an approval or the
      schedule's deletion clears it. A fire the approval let ask for the
      entry records that in the same row (``record_fire_use``), so the row
      knows which use its runs ask through: the agent's own code or a
      skill.
    - The organization's narrowing of the service
      (``lockbox_services.narrowing_of``) is judged for the use the runs
      ask for the entry through: a skill's (the latest fire's ``consumer`` is
      a bundle) against "not for skills", any other as the agent's own
      code, as the Lockbox judges a schedule's use. A use it refuses is
      ``not_allowed`` with its ``reason``: no approval gives the runs the
      account, so the row offers none.

Dependencies:
    - motet.core.security.lockbox_uses: the use records and their rules (``schedule_use``: what a fire is given)
    - motet.core.security.lockbox_services: which entries a workspace's proxy can add (``proxy_parts``) and the
      organization's narrowing of each (``narrowing_of``)
    - motet.core.distributed.redis_manager: the portal-aware client for the organization's Valkey

Usage:
    from motet.core.orchestration.scheduling import accounts

    accounts.record_refused_run("acme", "s1", "github", target="9f2c", project_id="research",
                                principal_id="ada", task_id="t1")
    accounts.record_fire_use("acme", "s1", "google_workspace", "bundle:lockbox-google-skill", target="9f2c",
                              project_id="research", principal_id="ada")
    rows = accounts.schedule_accounts(schedule, {"github": "GitHub"}, code_allowed=True)
    # [{"entry": "github", "title": "GitHub", "reaches": "`gh` and `git` to github.com",
    #   "status": "refused", "approved": False, "access": "read", "stale": False,
    #   "refused_at": "2026-11-20T09:00:00+00:00", "reason": ""}]
    accounts.forget_refused_runs("acme", "s1", ["github"])

Notes:
    - ``status`` is one of ``allowed`` (what a fire is given now,
      ``lockbox_uses.schedule_use``: approved for what it runs now, at
      ``access``, the level in force, lowered to read when the organization
      holds the service to read), ``off`` (approved, switched off),
      ``changed`` (approved for another target, or for another definition
      of the organization's own service, ``reason``
      ``organization_changed_service``: nothing is in force and ``stale``
      is true),
      ``refused`` (a run of what it runs now was refused the account and
      it was never approved), ``waiting`` (the chat it runs in gives
      its code the account, and the schedule was never approved) and
      ``not_allowed`` (the organization's narrowing refuses the use its
      runs ask for the entry through, whatever the person approved;
      ``reason`` is a ``lockbox_services.REASON_*``, "" for any other
      status but ``changed`` for a definition). ``access`` is the level in
      force for ``allowed`` and ``read``, what an approval starts at, for
      any other.
    - Only entries the creator has connected in the schedule's project are
      shown (``connected``, read by the caller from the Lockbox): an
      approval of an entry they do not have gives the runs nothing.
    - A refused run is shown only for an entry a workspace's proxy can add
      that the creator has connected, and only when the row names what
      the schedule runs now, its creator and its project
      (``_a_run_of``). Only a worker seat may write a row (HSET, through
      the Valkey gateway); a bundle seat can neither read nor write one.
    - The refused runs live in the organization's Valkey, under
      ``{tenant}:refused_runs``: a hash with one field per schedule and
      entry and, as its value, ``at``, ``target``, ``project_id``,
      ``principal_id``, ``task_id``, ``consumer`` (the use that wanted
      it) and ``outcome`` (``refused``, or ``approved`` for a fire the
      approval let ask for it; a row with none is ``refused``). It is a screen's note, not
      consent: the worker that ran the fire writes it, and nothing reads
      it to decide whether a run may use an account.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional

import structlog

from motet.core.distributed.tenant_keys import normalize_tenant_id, tenant_key

from .models import ScheduleMetadata, schedule_target_digest

logger = structlog.get_logger(__name__)

REFUSED_RUNS_KEY = "refused_runs"
CLIENT_ID = "schedule_accounts"
_SEP = "\x1f"

STATUS_ALLOWED = "allowed"
STATUS_OFF = "off"
STATUS_CHANGED = "changed"
STATUS_REFUSED = "refused"
STATUS_WAITING = "waiting"
STATUS_NOT_ALLOWED = "not_allowed"

#: What a fire's row says happened: the schedule's approval let it ask for the entry, or it was refused it for want
#: of approval.
OUTCOME_APPROVED = "approved"
OUTCOME_REFUSED = "refused"


def _client(redis: Optional[Any]) -> Any:
    if redis is not None:
        return redis
    from motet.core.distributed.redis_manager import get_portal_redis_client

    return get_portal_redis_client(CLIENT_ID)


def _key(tenant_id: Optional[str]) -> str:
    tenant = normalize_tenant_id(tenant_id)
    if not tenant:
        raise ValueError("a schedule's refused runs need its tenant")
    return tenant_key(tenant, REFUSED_RUNS_KEY)


def _field(schedule_id: str, entry: str) -> str:
    schedule, name = (schedule_id or "").strip(), (entry or "").strip()
    if not schedule or not name or _SEP in schedule or _SEP in name:
        raise ValueError("a refused run names its schedule and entry")
    return f"{schedule}{_SEP}{name}"


def _record(tenant_id: Optional[str], schedule_id: str, entry: str, outcome: str, *, target: str,
            project_id: Optional[str], principal_id: Optional[str], consumer: str, task_id: str,
            at: Optional[datetime], redis: Optional[Any]) -> Dict[str, Any]:
    """Write the latest fire's row for one schedule and entry (HSET only, as a worker seat may)."""
    from motet.core.security.lockbox_uses import DEFAULT_PROJECT

    row = {"at": (at or datetime.now(timezone.utc)).isoformat(), "target": (target or "").strip(),
           "project_id": project_id or DEFAULT_PROJECT, "principal_id": principal_id or "", "task_id": task_id or "",
           "consumer": (consumer or "").strip(), "outcome": outcome}
    _client(redis).hset(_key(tenant_id), _field(schedule_id, entry), json.dumps(row, sort_keys=True))
    return row


def record_refused_run(tenant_id: Optional[str], schedule_id: str, entry: str, *, target: str,
                       project_id: Optional[str], principal_id: Optional[str], task_id: str = "",
                       consumer: str = "", at: Optional[datetime] = None,
                       redis: Optional[Any] = None) -> Dict[str, Any]:
    """Record that a run of ``schedule_id`` (of ``target``) wanted ``entry`` for ``consumer`` and read none for
    want of approval.

    Keeps the latest run per schedule and entry. Raises when Valkey cannot
    be reached; the caller logs it, and the run goes on refused either way.
    """
    row = _record(tenant_id, schedule_id, entry, OUTCOME_REFUSED, target=target, project_id=project_id,
                  principal_id=principal_id, consumer=consumer, task_id=task_id, at=at, redis=redis)
    logger.info("schedule_refused_run_recorded", tenant_id=tenant_id, schedule_id=schedule_id, entry=entry,
                target=row["target"], principal_id=principal_id, task_id=task_id, consumer=row["consumer"])
    return row


def record_fire_use(tenant_id: Optional[str], schedule_id: str, entry: str, consumer: str, *, target: str,
                     project_id: Optional[str], principal_id: Optional[str], task_id: str = "",
                     at: Optional[datetime] = None, redis: Optional[Any] = None) -> Dict[str, Any]:
    """Record that a run of ``schedule_id`` its approval let ask for ``entry`` did so for ``consumer`` (the agent's
    own code's use, or a skill's bundle), so the schedule's row judges the organization's narrowing for that use.

    Replaces the row's earlier run. Raises when Valkey cannot be reached;
    the caller logs it, and the run goes on.
    """
    return _record(tenant_id, schedule_id, entry, OUTCOME_APPROVED, target=target, project_id=project_id,
                   principal_id=principal_id, consumer=consumer, task_id=task_id, at=at, redis=redis)


def latest_fire(tenant_id: Optional[str], schedule_id: str, entry: str, *,
                redis: Optional[Any] = None) -> Optional[Dict[str, Any]]:
    """The latest fire's row of ``schedule_id`` for ``entry``, approved or refused, or None. An unreadable row is None."""
    from motet.core.utils.redis_decode import redis_text

    raw = _client(redis).hget(_key(tenant_id), _field(schedule_id, entry))
    if raw is None:
        return None
    try:
        found = json.loads(redis_text(raw))
    except (TypeError, ValueError):
        return None
    return found if isinstance(found, dict) else None


def refused(fire: Optional[Mapping[str, Any]]) -> Optional[Mapping[str, Any]]:
    """A fire's row (``latest_fire``) when the fire was refused the entry, else None. A row that names no outcome
    is a refused run's."""
    if fire is None or str(fire.get("outcome") or OUTCOME_REFUSED) != OUTCOME_REFUSED:
        return None
    return fire


def forget_refused_runs(tenant_id: Optional[str], schedule_id: str, entries: Optional[Iterable[str]] = None, *,
                        redis: Optional[Any] = None) -> int:
    """Delete a schedule's refused runs: for ``entries``, or every entry when None. Returns how many went."""
    from motet.core.utils.redis_decode import redis_text

    client = _client(redis)
    key = _key(tenant_id)
    if entries is not None:
        fields = [_field(schedule_id, entry) for entry in entries]
    else:
        prefix = _field(schedule_id, "x")[:-1]
        fields = [redis_text(name) for name in (client.hkeys(key) or []) if redis_text(name).startswith(prefix)]
    return int(client.hdel(key, *fields)) if fields else 0


def schedule_conversation_id(schedule: ScheduleMetadata) -> str:
    """The chat the schedule was made in and runs in; "" for one made outside a chat."""
    context = (schedule.metadata or {}).get("distributed_context")
    return str(context.get("conversation_id") or "") if isinstance(context, dict) else ""


def _a_run_of(fire: Mapping[str, Any], *, target: str, person: str, project: str) -> bool:
    """Whether a refused-run row is a run of what the schedule runs now, as its creator, in its project: anything
    else (a run of an earlier target, a row naming another person or project) shows nothing."""
    return (str(fire.get("target") or "") == target and str(fire.get("principal_id") or "") == person
            and str(fire.get("project_id") or "") == project)


def _organization_refusal(tenant: str, entry: str, schedule_id: str, consumer: str, *,
                          redis: Optional[Any]) -> "tuple[str, str]":
    """(why the organization refuses the use a schedule's runs ask for ``entry`` through, a ``REASON_*`` or "";
    the highest level it lets a use have, ``read`` or "" for no cap).

    ``consumer`` is the latest fire's (a skill's bundle, or the agent's own
    code); with none it is judged as the agent's own code, as the Lockbox
    judges a schedule's use. A projection not there yet is
    ``REASON_NOT_PROJECTED``: a narrowing is never assumed away.
    """
    from motet.core.security import lockbox_uses as uses
    from motet.core.security.lockbox_services import REASON_NOT_PROJECTED, NarrowingUnknown, narrowing_of

    try:
        narrowing = narrowing_of(tenant, entry, redis=redis)
    except NarrowingUnknown:
        return REASON_NOT_PROJECTED, ""
    if uses.consumer_bundle(consumer):
        return narrowing.refusal(consumer, skills=True), narrowing.level_cap
    return narrowing.refusal(uses.schedule_consumer(schedule_id), skills=False), narrowing.level_cap


def _service_changed(tenant: str, entry: str, found: Mapping[str, Any], *, redis: Optional[Any]) -> str:
    """``REASON_SERVICE_CHANGED`` when the approval was given at another definition of the organization's own service
    than its definition now (or one that is gone): it holds for no fire. "" for a platform service."""
    from motet.core.security.lockbox_services import (
        REASON_SERVICE_CHANGED, changed_since, current_stamp, is_organization_id,
    )

    if not is_organization_id(entry):
        return ""
    return REASON_SERVICE_CHANGED if changed_since(found, current_stamp(entry, tenant, redis=redis)) else ""


def schedule_accounts(schedule: ScheduleMetadata, connected: Mapping[str, str], *, code_allowed: bool,
                      redis: Optional[Any] = None) -> List[Dict[str, Any]]:
    """The accounts a schedule's row shows, for its creator: one row per account its runs need (see the Notes).

    ``connected`` is ``{entry: title}`` for each entry the creator has
    connected in the schedule's project; ``code_allowed`` is the project's
    setting that lets members give the agent's own code their accounts.
    A schedule with no creator shows none. Raises when Valkey cannot be
    read: an approval is never shown as standing on a guess.
    """
    from motet.core.execution.workspace_entries import reaches
    from motet.core.security import lockbox_uses as uses
    from motet.core.security.lockbox_services import proxy_parts

    person = (schedule.created_by or "").strip()
    tenant = schedule.tenant_id or ""
    if not person or not tenant:
        return []
    project = schedule.project_id or uses.DEFAULT_PROJECT
    target = schedule_target_digest(schedule)
    consumer = uses.schedule_consumer(schedule.schedule_id)
    conversation = schedule_conversation_id(schedule)
    rows: List[Dict[str, Any]] = []
    for entry, part in sorted(proxy_parts(tenant).items()):
        if entry not in connected:
            continue
        found = uses.record(tenant, entry, project, person, consumer, redis=redis)
        latest = latest_fire(tenant, schedule.schedule_id, entry, redis=redis)
        if latest is not None and not _a_run_of(latest, target=target, person=person, project=project):
            latest = None
        refused_fire = refused(latest)
        level: Optional[str] = None
        changed_reason = ""
        if found is not None and found.get("allowed") is True:
            # What a fire would be given (``schedule_use``): approved for what it runs now, at the definition of
            # the organization's own service the person allowed. Anything else is not in force.
            level = uses.schedule_use(tenant, entry, project, person, schedule.schedule_id, target, redis=redis)
            if uses.approval_changed(found, target):
                stale = True
            else:
                changed_reason = _service_changed(tenant, entry, found, redis=redis)
                stale = bool(changed_reason)
            on = found.get("on") is True
            status = STATUS_CHANGED if stale else STATUS_ALLOWED if on and level else STATUS_OFF
        elif refused_fire is not None:
            status, stale = STATUS_REFUSED, False
        elif code_allowed and conversation and uses.workspace_use(tenant, entry, project, person,
                                                                  conversation_id=conversation, redis=redis):
            status, stale = STATUS_WAITING, False
        else:
            continue
        # The organization's narrowing comes first: no approval of the person's widens it.
        reason, cap = _organization_refusal(tenant, entry, schedule.schedule_id,
                                            str((latest or {}).get("consumer") or ""), redis=redis)
        if reason:
            status, stale = STATUS_NOT_ALLOWED, False
        elif changed_reason:
            reason = changed_reason
        if status == STATUS_ALLOWED and level and cap:
            # Held to read by the organization: whatever the person approved, its runs read only.
            level = uses.lower_level(level, cap)
        rows.append({
            "entry": entry, "title": connected[entry] or entry, "reaches": reaches(part), "status": status,
            "approved": status == STATUS_ALLOWED,
            "access": level if status == STATUS_ALLOWED and level else uses.ACCESS_READ,
            "stale": stale,
            "refused_at": refused_fire.get("at") if refused_fire is not None and status != STATUS_ALLOWED else None,
            "reason": reason,
        })
    return rows


__all__ = ["OUTCOME_APPROVED", "OUTCOME_REFUSED", "REFUSED_RUNS_KEY", "STATUS_ALLOWED", "STATUS_CHANGED",
           "STATUS_NOT_ALLOWED", "STATUS_OFF", "STATUS_REFUSED", "STATUS_WAITING", "forget_refused_runs",
           "latest_fire", "record_fire_use", "record_refused_run", "refused", "schedule_accounts",
           "schedule_conversation_id"]
