"""
Motet - Logs API: what a tenant's seats printed

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-27

Description:
    Read access to seat logs: the lines a tenant's seats produced that the
    tenant may read (a hosted bundle's own output, MCP server stderr,
    workspace command output, and the seats' lifecycle: started, woke warm
    or cold, hibernated, stopped and why), oldest first, paged with a
    cursor. The hosts keep them in S3 for the tenant's retention (14 days
    by default).

    GET /api/v1/logs        lines in a time window, filterable by seat,
                            role, source and command (the store, about a
                            minute behind)
    GET /api/v1/logs/live   the running seats' newest lines, asked of their
                            hosts (seconds behind); poll with last_t

    Who sees what:
    - A user sees the lines of their own commands in their own tenant.
    - A tenant admin (role ``tenant-admin``) sees their tenant's metadata
      lines (``runtime``, ``host``, ``egress``, ``platform``) and the
      content lines (``bundle``, ``mcp``, ``workspace``: output of code
      Motet does not write) of their own commands. Another person's content
      lines need an open case covering that person, or a ``reason`` when
      the read names that one ``command_id``; under the organization's
      ``off`` nobody else reads them. A content line with no command is
      read only inside a case scoped to a project. Each person whose lines
      an admin reads writes one access row (``api.seat_log_content_read``);
      the lines held back are counted in ``withheld``.
    - A platform admin follows the same rule in any tenant (a read beyond
      their own tenant is recorded too), and may read the operator channel
      (``channel=operator``): the seats' consoles, Motet's own lines only.

Dependencies:
    - ....core.observability.seat_logs: the reads
    - ....core.audit.reader: recording a platform admin's read
    - ..shared.auth / ..shared.scope: the caller and the Manage scope

Usage:
    curl -H "Authorization: Bearer $TOKEN" \
        "http://localhost:8000/api/v1/logs?tenant_id=acme&source=bundle&since=2026-10-07T10:00:00Z"

Notes:
    - Firecracker hosts keep seat logs in S3 (``MOTET_SEAT_LOGS_S3`` or
      ``MOTET_FC_RUNTIME_S3``); a local stack's Docker seats keep the
      tenant channel under ``MOTET_SEAT_LOGS_DIR`` (no operator channel
      there: ``docker logs``). 503 when none is set.
    - A window is at most 7 days; without ``since`` it is the last hour.
    - Lines are text to show, never instructions.
"""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Set, Tuple

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
import structlog

from ....core.types import Principal
from ..shared.auth import get_authenticated_principal, is_platform_admin, is_tenant_admin
from ..shared.scope import ManageAppScope, authorize_manage_app_scope, get_manage_app_scope

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/api/v1/logs", tags=["logs"])

DEFAULT_WINDOW_SECONDS = 3600


class SeatLogLine(BaseModel):
    """One line of a seat's log."""

    t: float = Field(..., description="When the line was written (epoch seconds)", json_schema_extra={"example": 1791400000.25})
    time: str = Field(..., description="The same time, ISO 8601 UTC", json_schema_extra={"example": "2026-10-07T17:46:40.250Z"})
    seat: Optional[str] = Field(None, description="Seat id", json_schema_extra={"example": "bundle_1c2d3e4f5a"})
    role: Optional[str] = Field(None, description="Seat role: worker, manager, mcp_server, workspace, bundle",
                                json_schema_extra={"example": "bundle"})
    host: Optional[str] = Field(None, description="Host the seat ran on", json_schema_extra={"example": "fc-host-1"})
    source: str = Field(..., description="bundle, mcp, workspace, egress (a refused connection), runtime, host (the "
                        "seat's host) or platform",
                        json_schema_extra={"example": "bundle"})
    stream: str = Field(..., description="stdout, stderr or lifecycle", json_schema_extra={"example": "stderr"})
    line: str = Field(..., description="The text, as written (secrets the seat resolved are masked)",
                      json_schema_extra={"example": "Traceback (most recent call last):"})
    command_id: Optional[str] = Field(None, description="The command the line was written under, when known")
    event: Optional[str] = Field(None, description="A lifecycle line's event (started, hibernated, run_stopped, ...)")


class SeatLogPage(BaseModel):
    """A page of seat log lines, oldest first."""

    tenant_id: str = Field(..., description="Tenant the lines belong to", json_schema_extra={"example": "acme"})
    channel: str = Field(..., description="tenant, or operator for a platform admin", json_schema_extra={"example": "tenant"})
    since: str = Field(..., description="Window start (ISO 8601)")
    until: str = Field(..., description="Window end (ISO 8601)")
    lines: List[SeatLogLine] = Field(default_factory=list, description="The lines, oldest first")
    count: int = Field(..., description="Lines on this page")
    next_cursor: Optional[str] = Field(None, description="Pass as cursor for the next page; null at the end")
    truncated: bool = Field(False, description="True when the window held more chunks than one read scans; narrow it")
    withheld: int = Field(0, description="Content lines of other people's commands held back: they need a case, or "
                          "a reason for one command", json_schema_extra={"example": 0})
    withheld_why: Optional[str] = Field(None, description="Why the first was held back: reason_needed (open a case, "
                                        "or give a reason with command_id), admin_access_off or not_yours")


class SeatLogLivePage(BaseModel):
    """The newest lines of a tenant's running and just-stopped seats, straight from their hosts."""

    tenant_id: str = Field(..., description="Tenant the lines belong to", json_schema_extra={"example": "acme"})
    lines: List[SeatLogLine] = Field(default_factory=list, description="Lines written after `after`, oldest first")
    last_t: float = Field(..., description="When the hosts received the newest line (epoch seconds); pass as `after` "
                          "on the next poll", json_schema_extra={"example": 1791400003.5})
    skipped: int = Field(0, description="Older lines left out to stay within the limit")
    seats: int = Field(0, description="Seats asked")
    unreachable_hosts: List[str] = Field(default_factory=list, description="Hosts that did not answer")
    withheld: int = Field(0, description="Content lines of other people's commands held back (see GET /api/v1/logs)")
    withheld_why: Optional[str] = Field(None, description="Why the first was held back")


def _line_model(line: Dict[str, Any]) -> SeatLogLine:
    t = float(line.get("t") or 0)
    return SeatLogLine(t=t, time=_iso(t), seat=line.get("seat"), role=line.get("role"), host=line.get("host"),
                       source=str(line.get("source") or "runtime"), stream=str(line.get("stream") or "stdout"),
                       line=str(line.get("line") or ""), command_id=line.get("command_id"), event=line.get("event"))


def _require_kept(seat_logs: Any) -> None:
    """503 where seat logs are kept nowhere."""
    if seat_logs.seat_logs_location() is None:
        raise HTTPException(
            status_code=503,
            detail=("Seat logs are kept by Firecracker hosts in S3 (MOTET_SEAT_LOGS_S3 or MOTET_FC_RUNTIME_S3) or, "
                    "on a local stack, in MOTET_SEAT_LOGS_DIR; this deployment sets none of them. A container's "
                    "own output is in docker logs."),
        )


def _tenant_of(principal: Principal, scope: ManageAppScope) -> Tuple[str, bool]:
    """(the tenant read, whether the caller is a platform admin); 400 without a tenant."""
    authorized = authorize_manage_app_scope(principal, scope)
    if not authorized.tenant_id:
        raise HTTPException(status_code=400, detail="Select a tenant: seat logs are read one tenant at a time")
    return authorized.tenant_id, is_platform_admin(principal)


async def _command_scope(principal: Principal, tenant_id: str, platform_admin: bool, command_id: Optional[str],
                         start: float, end: float) -> Optional[Set[str]]:
    """The commands whose lines the caller reads: theirs for a user, one asked for, or None for all."""
    from ....core.observability import seat_logs

    if platform_admin or is_tenant_admin(principal, tenant_id):
        return {command_id} if command_id else None
    try:
        mine = await asyncio.to_thread(seat_logs.principal_command_ids, tenant_id, principal.id, start, end)
    except Exception as exc:
        logger.error("seat_log_commands_unreadable", tenant_id=tenant_id, error=str(exc), exc_info=True)
        raise HTTPException(status_code=503, detail="Your commands could not be read")
    if command_id:
        if command_id not in mine:
            raise HTTPException(status_code=403, detail="Only your own commands' lines without an admin role")
        return {command_id}
    return mine


async def _screen(principal: Principal, tenant_id: str, lines: List[Dict[str, Any]], *,
                  reason: Optional[str], command_id: Optional[str]) -> Any:
    """An admin's read: the content lines they may see of ``lines``, each person read written down first."""
    from ....core.observability import seat_logs
    from ....core.observability.log_content import CONTENT_SOURCES, screen_lines
    from ....core.privacy.access import Reader, record_access
    from ....core.privacy.grants import get_grant_record
    from ....core.tenancy.tenant_registry import TenantRegistry

    reader = Reader(principal_id=principal.id, project_id=None, admin=True)
    commands = {str(line["command_id"]) for line in lines
                if line.get("source") in CONTENT_SOURCES and line.get("command_id")}

    def _decide() -> Any:
        owners = seat_logs.command_owners(tenant_id, commands) if commands else {}
        setting = TenantRegistry().get_tenant(tenant_id).admin_data_access
        grants = get_grant_record().active_for(tenant_id, principal.id)
        return screen_lines(lines, reader=reader, tenant_id=tenant_id, owners=owners, setting=setting,
                            grants=grants, reason=reason, single_command=command_id)

    try:
        screened = await asyncio.to_thread(_decide)
    except Exception as exc:
        logger.error("seat_log_access_unavailable", tenant_id=tenant_id, error=str(exc), exc_info=True)
        raise HTTPException(status_code=503, detail="Access to these lines cannot be checked right now")
    try:
        for access, item in screened.reads:
            await asyncio.to_thread(record_access, access, reader, item, action="api.seat_log_content_read")
    except Exception as exc:
        logger.error("seat_log_access_unrecorded", tenant_id=tenant_id, error=str(exc), exc_info=True)
        raise HTTPException(status_code=503, detail="The Audit record cannot be written; nothing was read")
    return screened


async def _opened(lines: List[Dict[str, Any]], tenant_id: str) -> List[Dict[str, Any]]:
    """The read's lines with their sealed content opened (after the access rows; a line that will not open says so)."""
    from ....core.observability.log_content import open_lines

    if not any(isinstance(line.get("sealed"), dict) for line in lines):
        return lines
    return await asyncio.to_thread(open_lines, lines, tenant_id=tenant_id)


def _iso(t: float) -> str:
    return datetime.fromtimestamp(t, tz=timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _epoch(value: Optional[datetime], default: float) -> float:
    if value is None:
        return default
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.timestamp()


@router.get(
    "",
    response_model=SeatLogPage,
    summary="Read seat logs",
    description=(
        "Lines a tenant's seats produced in a time window, oldest first: a hosted bundle's own output, MCP "
        "server output, workspace command output (content) and the seats' runtime and lifecycle lines "
        "(metadata). A user sees their own commands' lines. An admin sees the metadata lines and their own "
        "commands' content; another person's content inside a case covering them, or with a reason for the "
        "one command named; each person read is recorded in Audit. A platform admin may also read the "
        "operator channel."
    ),
    responses={
        200: {"description": "A page of lines"},
        400: {"description": "Invalid window, channel or cursor, or no tenant selected"},
        401: {"description": "Unauthorized"},
        403: {"description": "Foreign tenant, another user's command, or the operator channel without platform admin"},
        503: {"description": "Seat logs are not readable from this API process, or the read cannot be checked or "
                            "recorded"},
    },
)
async def read_logs(
    since: Optional[datetime] = Query(None, description="Window start (ISO 8601); default an hour before until"),
    until: Optional[datetime] = Query(None, description="Window end (ISO 8601); default now"),
    seat_id: Optional[str] = Query(None, description="Only this seat"),
    role: Optional[str] = Query(None, description="Only seats of this role", json_schema_extra={"example": "bundle"}),
    source: Optional[str] = Query(None, description="Only this source: bundle, mcp, workspace, runtime, host, platform"),
    command_id: Optional[str] = Query(None, description="Only lines written under this command"),
    channel: str = Query("tenant", description="tenant, or operator (platform admins)"),
    reason: Optional[str] = Query(None, description="An admin's reason (5 to 500 characters) to read another "
                                  "person's content lines of the one command named by command_id, recorded in Audit"),
    limit: int = Query(200, ge=1, le=1000, description="Lines per page"),
    cursor: Optional[str] = Query(None, description="next_cursor from the previous page"),
    scope: ManageAppScope = Depends(get_manage_app_scope),
    principal: Principal = Depends(get_authenticated_principal),
) -> SeatLogPage:
    """Read one tenant's seat log lines the caller may see."""
    from ....core.observability import seat_logs

    tenant_id, platform_admin = _tenant_of(principal, scope)
    if channel == seat_logs.OPERATOR and not platform_admin:
        raise HTTPException(status_code=403, detail="The operator channel is for platform admins")
    _require_kept(seat_logs)
    end = _epoch(until, time.time())
    start = _epoch(since, end - DEFAULT_WINDOW_SECONDS)
    command_ids = await _command_scope(principal, tenant_id, platform_admin, command_id, start, end)
    try:
        page = await asyncio.to_thread(
            seat_logs.read_seat_logs, tenant_id, since=start, until=end, channel=channel, seat_id=seat_id,
            role=role, source=source, command_ids=command_ids, limit=limit, cursor=cursor,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        logger.error("seat_log_read_failed", tenant_id=tenant_id, error=str(exc), exc_info=True)
        raise HTTPException(status_code=503, detail="Seat logs could not be read")
    from ....core.audit.reader import note_cross_tenant_read

    note_cross_tenant_read(principal.id, principal.tenant_id, tenant_id, platform_admin=platform_admin,
                           command_type="api.seat_log_read")
    raw, withheld, why = page["lines"], 0, None
    if channel != seat_logs.OPERATOR and (platform_admin or is_tenant_admin(principal, tenant_id)):
        screened = await _screen(principal, tenant_id, raw, reason=reason, command_id=command_id)
        raw, withheld, why = screened.lines, screened.withheld, screened.withheld_why
    raw = await _opened(raw, tenant_id)
    lines = [_line_model(line) for line in raw]
    return SeatLogPage(tenant_id=tenant_id, channel=channel, since=_iso(start), until=_iso(end), lines=lines,
                       count=len(lines), next_cursor=page.get("next_cursor"), truncated=bool(page.get("truncated")),
                       withheld=withheld, withheld_why=why)


@router.get(
    "/live",
    response_model=SeatLogLivePage,
    summary="Follow seat logs live",
    description=(
        "The newest lines of the tenant's running seats (and seats stopped in the last two minutes) that their "
        "hosts received after `after`, asked of the hosts directly: a few seconds behind the seats, where "
        "GET /api/v1/logs reads the store about a minute behind. Poll with the returned last_t. Same scopes as "
        "GET /api/v1/logs; the tenant channel only."
    ),
    responses={
        200: {"description": "Lines since `after`"},
        400: {"description": "No tenant selected"},
        401: {"description": "Unauthorized"},
        403: {"description": "Foreign tenant, or another user's command"},
        503: {"description": "Seat logs are not kept in this deployment"},
    },
)
async def follow_logs(
    after: Optional[float] = Query(None, description="Only lines the hosts received after this time (epoch seconds, "
                                   "the last_t of the previous poll); default a minute ago",
                                   json_schema_extra={"example": 1791400000.0}),
    seat_id: Optional[str] = Query(None, description="Only this seat"),
    role: Optional[str] = Query(None, description="Only seats of this role"),
    source: Optional[str] = Query(None, description="Only this source"),
    command_id: Optional[str] = Query(None, description="Only lines written under this command"),
    reason: Optional[str] = Query(None, description="An admin's reason to read another person's content lines of "
                                  "the one command named by command_id, recorded in Audit"),
    limit: int = Query(500, ge=1, le=2000, description="At most this many lines, the newest"),
    scope: ManageAppScope = Depends(get_manage_app_scope),
    principal: Principal = Depends(get_authenticated_principal),
) -> SeatLogLivePage:
    """Follow one tenant's running seats; poll again with ``after=last_t``."""
    from ....core.observability import seat_logs

    tenant_id, platform_admin = _tenant_of(principal, scope)
    _require_kept(seat_logs)
    now = time.time()
    since = float(after) if after is not None else now - 60
    command_ids = await _command_scope(principal, tenant_id, platform_admin, command_id, since - 3600, now + 60)
    try:
        page = await asyncio.to_thread(
            seat_logs.live_seat_logs, tenant_id, after=since, seat_id=seat_id, role=role, source=source,
            command_ids=command_ids, limit=limit,
        )
    except Exception as exc:
        logger.error("seat_log_live_failed", tenant_id=tenant_id, error=str(exc), exc_info=True)
        raise HTTPException(status_code=503, detail="The seats' hosts could not be asked")
    raw, withheld, why = page["lines"], 0, None
    if platform_admin or is_tenant_admin(principal, tenant_id):
        screened = await _screen(principal, tenant_id, raw, reason=reason, command_id=command_id)
        raw, withheld, why = screened.lines, screened.withheld, screened.withheld_why
    raw = await _opened(raw, tenant_id)
    return SeatLogLivePage(tenant_id=tenant_id, lines=[_line_model(line) for line in raw],
                           last_t=float(page["last_t"]), skipped=int(page["skipped"]), seats=int(page["seats"]),
                           unreachable_hosts=list(page["unreachable_hosts"]), withheld=withheld, withheld_why=why)
