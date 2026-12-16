"""
Motet - Cases: an admin's reason given once for a piece of work

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-25

Description:
    A case is how an admin reads members' private content for one piece of
    work (a departure, a support ticket, a legal request) without giving a
    reason at every read. It has a name, a reason (5 to 500 characters),
    who it covers (named people, or everyone in a project) and an end
    (7 days by default, at most 30, renewable). Its access part is a
    ``case_access`` grant held by the admin who opened it; the case's id is
    the grant's. While it is open the access check
    (``motet.core.privacy.access``) opens the covered people's items to its
    holder on the ``case`` basis, and each read's access row carries the
    case's id.

    A case may also carry a diagnostics part (``case_diagnostics``, ADR-0193
    decision 5), or have only that part: while it is open, every command in
    its scope (the case's project, or the whole organization for a case
    naming people) is recorded in the activity record with its data and
    result sealed (``motet.core.activity``). It reads nothing, so it is
    allowed under ``off``. Its end is its own: 24 hours by default, at most
    7 days, renewable by its holder; any admin ends it. Each change
    re-projects ``{tenant}:tenant:diagnostics``, the one value the runtime
    reads (``project_diagnostics``).

    Opening, renewing and closing each write an Audit row first
    (``case.opened``, ``case.renewed``, ``case.closed``; for the
    diagnostics part ``case.diagnostics_opened``, ``_renewed``, ``_ended``:
    the admin, the part's id as ``grant_id``, the case's name, reason, scope
    and end in ``detail``); a row that cannot be written stops the change.
    An organization whose ``admin_data_access`` is ``off`` opens and renews
    no access part, and its open cases give no access.

Dependencies:
    - motet.core.privacy.grants: the grant record
    - motet.core.audit.events: the case rows (``record_api_action``, strict)
    - motet.core.tenancy.admin_data_access: the setting

Usage:
    from motet.core.privacy.cases import open_case, close_case

    case = open_case(tenant_id="acme", holder_id=admin_id, name="Departure: Ada", reason="HR ticket 88",
                     people=["ada"], setting=AdminDataAccess.WITH_REASON)
    close_case("acme", case.grant_id, actor_id=admin_id)

Notes:
    - The holder renews a case; the holder or any admin of the
      organization closes it (closing only takes access away).
    - A case covering a project covers every person's items in it; one
      naming people covers their items in every project of the
      organization.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Dict, List, Optional, Sequence, Tuple

import structlog

from motet.core.privacy.access import REASON_MAX_CHARS, REASON_MIN_CHARS
from motet.core.privacy.grants import Grant, GrantKind, get_grant_record
from motet.core.tenancy.admin_data_access import AdminDataAccess

logger = structlog.get_logger(__name__)

CASE_DEFAULT_DAYS = 7
CASE_MAX_DAYS = 30
CASE_NAME_MAX_CHARS = 120
#: How long an ended case stays in the list.
CASE_LIST_ENDED_DAYS = 30

CASE_OPENED = "case.opened"
CASE_RENEWED = "case.renewed"
CASE_CLOSED = "case.closed"
CASE_DIAGNOSTICS_OPENED = "case.diagnostics_opened"
CASE_DIAGNOSTICS_RENEWED = "case.diagnostics_renewed"
CASE_DIAGNOSTICS_ENDED = "case.diagnostics_ended"
DIAGNOSTICS_DEFAULT_HOURS = 24
DIAGNOSTICS_MAX_HOURS = 7 * 24


class CaseErrorCode(str, Enum):
    """Why a case change was refused."""

    INVALID = "invalid"
    NOT_FOUND = "not_found"
    NOT_OPEN = "not_open"
    NOT_HOLDER = "not_holder"
    ADMIN_ACCESS_OFF = "admin_access_off"


class CaseError(Exception):
    """A case change that is not allowed; ``code`` is the public reason."""

    def __init__(self, code: CaseErrorCode, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _words(text: Optional[str]) -> str:
    return " ".join((text or "").split())


def _end(now: datetime, days: int) -> datetime:
    if not 1 <= days <= CASE_MAX_DAYS:
        raise CaseError(CaseErrorCode.INVALID, f"A case lasts 1 to {CASE_MAX_DAYS} days")
    return now + timedelta(days=days)


def _refuse_when_off(setting: AdminDataAccess) -> None:
    if setting is AdminDataAccess.OFF:
        raise CaseError(CaseErrorCode.ADMIN_ACCESS_OFF,
                        "This organization's admin data access is off: no case can be opened or renewed")


def case_scope(case: Grant) -> str:
    """Who a case covers, in words: ``people: a, b`` or ``project: p``; a diagnostics part, where it records."""
    if case.kind is GrantKind.CASE_DIAGNOSTICS:
        return f"diagnostics: project {case.project_id}" if case.project_id else "diagnostics: organization"
    return f"people: {', '.join(case.people)}" if case.people else f"project: {case.project_id}"


def _diagnostics_end(now: datetime, hours: int) -> datetime:
    if not 1 <= hours <= DIAGNOSTICS_MAX_HOURS:
        raise CaseError(CaseErrorCode.INVALID, f"A diagnostics part lasts 1 to {DIAGNOSTICS_MAX_HOURS} hours")
    return now + timedelta(hours=hours)


@dataclass(frozen=True)
class CaseParts:
    """A case's parts: its access grant and its latest diagnostics grant (either may be missing)."""

    case_id: str
    access: Optional[Grant]
    diagnostics: Optional[Grant]

    @property
    def main(self) -> Grant:
        part = self.access or self.diagnostics
        assert part is not None
        return part


def _record(action: str, case: Grant, *, actor_id: str) -> None:
    """The case's Audit row; raises when it cannot be written, so the change does not happen."""
    from motet.core.audit.events import record_api_action

    end = case.ended_at or case.ends_at
    record_api_action({
        "command_id": str(uuid.uuid4()),
        "command_type": action,
        "tenant_id": case.tenant_id,
        "project_id": case.project_id or "",
        "principal_id": actor_id,
        "created_at": datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
        "grant_id": case.grant_id,
        "detail": f"{case.name}: {case.reason} ({case_scope(case)}; until {end.date().isoformat() if end else '-'})",
    }, strict=True)
    logger.info("case_recorded", action=action, tenant_id=case.tenant_id, case_id=case.grant_id, actor_id=actor_id)


def open_case(*, tenant_id: str, holder_id: str, name: str, reason: str, setting: AdminDataAccess,
              people: Sequence[str] = (), project_id: Optional[str] = None, days: int = CASE_DEFAULT_DAYS,
              access: bool = True, diagnostics_hours: Optional[int] = None,
              now: Optional[datetime] = None) -> Grant:
    """Open a case held by ``holder_id`` with an access part, a diagnostics part or both; its Audit rows first.

    Returns its main part (the access grant, or the diagnostics grant of a diagnostics-only case), whose id is
    the case's. Raises ``CaseError``.
    """
    if not access and diagnostics_hours is None:
        raise CaseError(CaseErrorCode.INVALID, "A case has an access part, a diagnostics part or both")
    if access:
        _refuse_when_off(setting)
    title, why = _words(name), _words(reason)
    if not 1 <= len(title) <= CASE_NAME_MAX_CHARS:
        raise CaseError(CaseErrorCode.INVALID, f"A case needs a name of 1 to {CASE_NAME_MAX_CHARS} characters")
    if not REASON_MIN_CHARS <= len(why) <= REASON_MAX_CHARS:
        raise CaseError(CaseErrorCode.INVALID,
                        f"A case needs a reason of {REASON_MIN_CHARS} to {REASON_MAX_CHARS} characters")
    covered = tuple(dict.fromkeys(p.strip() for p in people if p and p.strip()))
    if bool(covered) == bool(project_id):
        raise CaseError(CaseErrorCode.INVALID, "A case covers named people or one project, not both or neither")
    moment = now or datetime.now(timezone.utc)
    case_id = str(uuid.uuid4())
    case: Optional[Grant] = None
    if access:
        case = Grant(grant_id=case_id, tenant_id=tenant_id, kind=GrantKind.CASE_ACCESS, holder_id=holder_id,
                     granted_by=holder_id, starts_at=moment, ends_at=_end(moment, days), case_id=case_id,
                     name=title, reason=why, project_id=None if covered else project_id, people=covered)
        _record(CASE_OPENED, case, actor_id=holder_id)
        get_grant_record().create(case)
    if diagnostics_hours is not None:
        part = _diagnostics_part(case_id, tenant_id=tenant_id, holder_id=holder_id, name=title, reason=why,
                                 project_id=None if covered else project_id, hours=diagnostics_hours, now=moment,
                                 grant_id=None if access else case_id)
        case = case or part
    assert case is not None
    return case


def _diagnostics_part(case_id: str, *, tenant_id: str, holder_id: str, name: str, reason: str,
                      project_id: Optional[str], hours: int, now: datetime, grant_id: Optional[str] = None) -> Grant:
    """A new diagnostics part of ``case_id``: its Audit row, the grant, then the projection."""
    part = Grant(grant_id=grant_id or str(uuid.uuid4()), tenant_id=tenant_id, kind=GrantKind.CASE_DIAGNOSTICS,
                 holder_id=holder_id, granted_by=holder_id, starts_at=now, ends_at=_diagnostics_end(now, hours),
                 case_id=case_id, name=name, reason=reason, project_id=project_id)
    _record(CASE_DIAGNOSTICS_OPENED, part, actor_id=holder_id)
    get_grant_record().create(part)
    project_diagnostics(tenant_id)
    return part


def case_parts(tenant_id: str, case_id: str) -> CaseParts:
    """A case's access part and its latest diagnostics part. Raises ``CaseError`` when there is no such case."""
    grants = get_grant_record().by_case(tenant_id, case_id)
    access = next((g for g in grants if g.kind is GrantKind.CASE_ACCESS and g.grant_id == case_id), None)
    diagnostics = [g for g in grants if g.kind is GrantKind.CASE_DIAGNOSTICS]
    if access is None and not diagnostics:
        raise CaseError(CaseErrorCode.NOT_FOUND, "Case not found")
    return CaseParts(case_id=case_id, access=access, diagnostics=diagnostics[-1] if diagnostics else None)


def renew_diagnostics(tenant_id: str, case_id: str, *, actor_id: str, hours: int = DIAGNOSTICS_DEFAULT_HOURS,
                      now: Optional[datetime] = None) -> CaseParts:
    """Move an open diagnostics part's end to ``hours`` from now, or add one to an open case; the holder only.

    Allowed under ``off``: recording more reads nothing. Raises ``CaseError``.
    """
    parts = case_parts(tenant_id, case_id)
    if parts.main.holder_id != actor_id:
        raise CaseError(CaseErrorCode.NOT_HOLDER, "Only the admin who opened a case renews it")
    moment = now or datetime.now(timezone.utc)
    current = parts.diagnostics
    if current is not None and current.active(moment):
        renewed = replace(current, ends_at=_diagnostics_end(moment, hours))
        _record(CASE_DIAGNOSTICS_RENEWED, renewed, actor_id=actor_id)
        if not get_grant_record().set_end(tenant_id, current.grant_id, renewed.ends_at or moment):
            raise CaseError(CaseErrorCode.NOT_OPEN, "The diagnostics part is not open")
        project_diagnostics(tenant_id)
        return replace(parts, diagnostics=renewed)
    if parts.access is None or not parts.access.active(moment):
        raise CaseError(CaseErrorCode.NOT_OPEN, "The case is not open")
    access = parts.access
    part = _diagnostics_part(case_id, tenant_id=tenant_id, holder_id=actor_id, name=access.name,
                             reason=access.reason, project_id=access.project_id, hours=hours, now=moment)
    return replace(parts, diagnostics=part)


def end_diagnostics(tenant_id: str, case_id: str, *, actor_id: str, now: Optional[datetime] = None) -> CaseParts:
    """End a case's open diagnostics part now; any admin of the organization may. Raises ``CaseError``."""
    parts = case_parts(tenant_id, case_id)
    moment = now or datetime.now(timezone.utc)
    current = parts.diagnostics
    if current is None or not current.active(moment):
        raise CaseError(CaseErrorCode.NOT_OPEN, "The diagnostics part is not open")
    ended = replace(current, ended_at=moment)
    _record(CASE_DIAGNOSTICS_ENDED, ended, actor_id=actor_id)
    get_grant_record().end(tenant_id, current.grant_id, moment)
    project_diagnostics(tenant_id)
    return replace(parts, diagnostics=ended)


def get_case(tenant_id: str, case_id: str) -> Grant:
    """A case's access part. Raises ``CaseError`` when the case has none."""
    case = get_grant_record().get(tenant_id, case_id)
    if case is None or case.kind is not GrantKind.CASE_ACCESS:
        raise CaseError(CaseErrorCode.NOT_FOUND, "Case not found")
    return case


def renew_case(tenant_id: str, case_id: str, *, actor_id: str, setting: AdminDataAccess,
               days: int = CASE_DEFAULT_DAYS, now: Optional[datetime] = None) -> Grant:
    """Move an open case's end to ``days`` from now; only its holder may. Raises ``CaseError``."""
    _refuse_when_off(setting)
    case = get_case(tenant_id, case_id)
    if case.holder_id != actor_id:
        raise CaseError(CaseErrorCode.NOT_HOLDER, "Only the admin who opened a case renews it")
    moment = now or datetime.now(timezone.utc)
    if not case.active(moment):
        raise CaseError(CaseErrorCode.NOT_OPEN, "The case is not open")
    renewed = replace(case, ends_at=_end(moment, days))
    _record(CASE_RENEWED, renewed, actor_id=actor_id)
    if not get_grant_record().set_end(tenant_id, case_id, renewed.ends_at or moment):
        raise CaseError(CaseErrorCode.NOT_OPEN, "The case is not open")
    return renewed


def close_case(tenant_id: str, case_id: str, *, actor_id: str, now: Optional[datetime] = None) -> Grant:
    """End an open case now, both its parts; returns its main part. Raises ``CaseError``."""
    parts = case_parts(tenant_id, case_id)
    moment = now or datetime.now(timezone.utc)
    access = parts.access
    open_access = access is not None and access.active(moment)
    open_diagnostics = parts.diagnostics is not None and parts.diagnostics.active(moment)
    if not open_access and not open_diagnostics:
        raise CaseError(CaseErrorCode.NOT_OPEN, "The case is not open")
    if open_diagnostics:
        parts = end_diagnostics(tenant_id, case_id, actor_id=actor_id, now=moment)
    if access is None or not open_access:
        return parts.main
    closed = replace(access, ended_at=moment)
    _record(CASE_CLOSED, closed, actor_id=actor_id)
    if not get_grant_record().end(tenant_id, case_id, moment):
        raise CaseError(CaseErrorCode.NOT_OPEN, "The case is not open")
    return closed


def list_cases(tenant_id: str, *, include_ended: bool = True, subject_id: Optional[str] = None,
               project_id: Optional[str] = None, now: Optional[datetime] = None) -> List[Grant]:
    """The organization's cases, newest first: open ones, and with ``include_ended`` those ended in 30 days.

    ``subject_id`` keeps the open cases that cover that person (in
    ``project_id``, when a project case is to count).
    """
    moment = now or datetime.now(timezone.utc)
    since = moment - timedelta(days=CASE_LIST_ENDED_DAYS) if include_ended and not subject_id else moment
    cases = get_grant_record().list_kind(tenant_id, GrantKind.CASE_ACCESS, ended_since=since)
    if subject_id:
        cases = [c for c in cases if c.active(moment) and (
            subject_id in c.people or (not c.people and (project_id is None or c.project_id == project_id)))]
    return cases


def list_case_parts(tenant_id: str, *, include_ended: bool = True,
                    now: Optional[datetime] = None) -> List[CaseParts]:
    """Every case of the organization with its parts, newest first (open, then ended in 30 days)."""
    moment = now or datetime.now(timezone.utc)
    since = moment - timedelta(days=CASE_LIST_ENDED_DAYS) if include_ended else moment
    record = get_grant_record()
    access = record.list_kind(tenant_id, GrantKind.CASE_ACCESS, ended_since=since)
    diagnostics = record.list_kind(tenant_id, GrantKind.CASE_DIAGNOSTICS, ended_since=since)
    latest: dict = {}
    for part in sorted(diagnostics, key=lambda g: g.starts_at):
        latest[part.case_id or part.grant_id] = part
    out = [CaseParts(case_id=g.grant_id, access=g, diagnostics=latest.pop(g.grant_id, None)) for g in access]
    out += [CaseParts(case_id=case_id, access=None, diagnostics=part) for case_id, part in latest.items()]
    return sorted(out, key=lambda c: c.main.starts_at, reverse=True)


def project_diagnostics(tenant_id: str, *, now: Optional[datetime] = None) -> Dict[str, str]:
    """Write ``{tenant}:tenant:diagnostics`` from the open diagnostics parts: the latest end per scope.

    Fields ``tenant`` (the organization) and ``project:<id>``, each ``<grant_id>|<end epoch>``; the key expires
    with the last end, and goes when none is open.
    """
    from motet.core.activity.record import projection_key
    from motet.core.distributed.redis_manager import get_sync_redis_client

    moment = now or datetime.now(timezone.utc)
    fields: Dict[str, Tuple[str, float]] = {}
    for part in get_grant_record().list_kind(tenant_id, GrantKind.CASE_DIAGNOSTICS, ended_since=moment):
        if not part.active(moment) or part.ends_at is None:
            continue
        name = f"project:{part.project_id}" if part.project_id else "tenant"
        end = part.ends_at.timestamp()
        if name not in fields or end > fields[name][1]:
            fields[name] = (part.grant_id, end)
    key = projection_key(tenant_id)
    client = get_sync_redis_client("privacy")
    pipe = client.pipeline(transaction=True)
    pipe.delete(key)
    if fields:
        pipe.hset(key, mapping={name: f"{grant_id}|{end}" for name, (grant_id, end) in fields.items()})
        pipe.expireat(key, int(max(end for _g, end in fields.values())) + 1)
    pipe.execute()
    logger.info("diagnostics_projected", tenant_id=tenant_id, scopes=sorted(fields))
    return {name: grant_id for name, (grant_id, _end) in fields.items()}


__all__ = [
    "CASE_CLOSED", "CASE_DEFAULT_DAYS", "CASE_MAX_DAYS", "CASE_OPENED", "CASE_RENEWED", "CaseError",
    "CaseErrorCode", "CASE_DIAGNOSTICS_ENDED", "CASE_DIAGNOSTICS_OPENED", "CASE_DIAGNOSTICS_RENEWED", "CaseParts",
    "DIAGNOSTICS_DEFAULT_HOURS", "DIAGNOSTICS_MAX_HOURS", "case_parts", "case_scope", "close_case", "end_diagnostics",
    "get_case", "list_case_parts", "list_cases", "open_case", "project_diagnostics", "renew_case",
    "renew_diagnostics",
]
