"""
Motet - Seat log content: who reads the lines a command's code wrote

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-26

Description:
    A seat log line from code Motet does not write (a bundle's output, an
    MCP server's stdout and stderr, a workspace command's output: sources
    ``bundle``, ``mcp``, ``workspace``) is content: it belongs to the
    person whose command produced it, whoever produced it. The other
    sources (``runtime``, ``host``, ``egress``, ``platform``) are Motet's
    own metadata lines, readable by the organization's admins.

    ``screen_lines`` decides, for one read, which content lines the reader
    sees through the one access check (``motet.core.privacy.access``): a
    line of the reader's own command; another person's inside an open case
    that covers them, or with a reason when the read names that one
    command; under ``off``, nobody else's. A content line with no command
    (a bundle's startup, a background thread) has no owner and is read
    only inside a case scoped to a project. The lines held back are
    counted; each person whose lines were read writes one access row.

    Content lines are stored sealed under the tenant's key (the seat seals
    them, ``motet.core.seat.log_seal``); ``open_lines`` opens the ones a
    read shows, after its access rows are written. A line that does not
    open reads ``UNREADABLE_LINE``.

Dependencies:
    - motet.core.privacy.access: the check, its items and rows
    - motet.core.privacy.grants: Grant, GrantKind
    - motet.core.seat.log_seal: opening sealed content lines

Usage:
    from motet.core.observability.log_content import screen_lines

    shown = screen_lines(lines, reader=reader, tenant_id="acme", owners=owners, setting=setting,
                         grants=grants, reason=None, single_command=None)
    shown.lines, shown.withheld, shown.reads  # reads: (Access, Item) pairs to record

Notes:
    - ``owners`` maps a command id to its (principal, project), from the
      audit record and, for a command newer than its ingest, the command's
      working metadata (``motet.core.observability.seat_logs.command_owners``).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from motet.core.privacy.access import (
    Access, AccessBasis, AccessRefused, Item, ItemKind, Reader, RefusalWhy, content_access,
)
from motet.core.privacy.grants import Grant, GrantKind
from motet.core.tenancy.admin_data_access import AdminDataAccess

#: Sources whose lines are content: output of code Motet does not write.
CONTENT_SOURCES = frozenset({"bundle", "mcp", "workspace"})
#: The item id of an ownerless content line's access row.
OWNERLESS_ITEM = "seat_log_unattributed"
#: What a sealed line that does not open reads.
UNREADABLE_LINE = "[this line could not be opened]"


@dataclass
class ScreenedLines:
    """What one read shows: the lines, how many content lines were held back and why, the reads to record."""

    lines: List[Dict[str, Any]] = field(default_factory=list)
    withheld: int = 0
    #: Why the first line was held back (``reason_needed``, ``admin_access_off``, ``not_yours``), when any was.
    withheld_why: Optional[str] = None
    reads: List[Tuple[Access, Item]] = field(default_factory=list)


def _project_case(grants: Sequence[Grant], reader: Reader, tenant_id: str, now: datetime) -> Optional[Grant]:
    for grant in grants:
        if (grant.kind is GrantKind.CASE_ACCESS and grant.holder_id == reader.principal_id
                and grant.tenant_id == tenant_id and grant.project_id and not grant.people and grant.active(now)):
            return grant
    return None


def screen_lines(lines: Sequence[Dict[str, Any]], *, reader: Reader, tenant_id: str,
                 owners: Mapping[str, Tuple[str, str]], setting: AdminDataAccess, grants: Sequence[Grant] = (),
                 reason: Optional[str] = None, single_command: Optional[str] = None,
                 now: Optional[datetime] = None) -> ScreenedLines:
    """The lines ``reader`` sees of ``lines``; see the module description for the rule."""
    moment = now or datetime.now(timezone.utc)
    out = ScreenedLines()
    decided: Dict[Tuple[str, str, str], Optional[Access]] = {}
    recorded: Dict[Tuple[str, str], Item] = {}

    def withhold(why: RefusalWhy) -> None:
        out.withheld += 1
        out.withheld_why = out.withheld_why or why.value

    for line in lines:
        if str(line.get("source") or "") not in CONTENT_SOURCES:
            out.lines.append(line)
            continue
        command_id = str(line.get("command_id") or "")
        owner, project = owners.get(command_id, ("", "")) if command_id else ("", "")
        if not owner:
            case = _project_case(grants, reader, tenant_id, moment) if reader.admin else None
            if case is None or setting is AdminDataAccess.OFF:
                withhold(RefusalWhy.REASON_NEEDED if reader.admin and setting is not AdminDataAccess.OFF
                         else RefusalWhy.ADMIN_ACCESS_OFF if reader.admin else RefusalWhy.NOT_YOURS)
                continue
            key = ("", OWNERLESS_ITEM)
            if key not in recorded:
                item = Item(ItemKind.COMMAND, OWNERLESS_ITEM, "", tenant_id, str(case.project_id))
                recorded[key] = item
                out.reads.append((Access(AccessBasis.CASE, grant_id=case.grant_id, reason=case.reason), item))
            out.lines.append(line)
            continue
        # A reason opens only the one command the read names; a case opens everything of the people it covers.
        use_reason = reason if single_command and command_id == single_command else None
        decision_key = (owner, project, command_id if use_reason else "")
        if decision_key not in decided:
            item = Item(ItemKind.COMMAND, command_id, owner, tenant_id, project)
            try:
                decided[decision_key] = content_access(reader, item, setting=setting, grants=grants,
                                                       reason=use_reason, now=moment)
            except AccessRefused as refused:
                decided[decision_key] = None
                out.withheld_why = out.withheld_why or refused.why.value
        access = decided[decision_key]
        if access is None:
            out.withheld += 1
            continue
        if access.recorded and (owner, decision_key[2]) not in recorded:
            item = Item(ItemKind.COMMAND, command_id, owner, tenant_id, project)
            recorded[(owner, decision_key[2])] = item
            out.reads.append((access, item))
        out.lines.append(line)
    return out


def open_lines(lines: Sequence[Dict[str, Any]], *, tenant_id: str) -> List[Dict[str, Any]]:
    """``lines`` with each sealed line's text opened (call after the read's access rows are written)."""
    import structlog

    from motet.core.seat.log_seal import KeyCache, open_entry

    cache = KeyCache()
    out: List[Dict[str, Any]] = []
    failed = 0
    for line in lines:
        if not isinstance(line.get("sealed"), dict):
            out.append(line)
            continue
        opened = {k: v for k, v in line.items() if k != "sealed"}
        try:
            opened["line"] = open_entry(line, tenant_id=tenant_id, cache=cache)
        except Exception as exc:  # the line says it could not be opened; the read goes on
            failed += 1
            opened["line"] = UNREADABLE_LINE
            if failed == 1:
                structlog.get_logger(__name__).warning("seat_log_line_unreadable", tenant_id=tenant_id,
                                                       error=str(exc), error_type=type(exc).__name__)
        out.append(opened)
    return out


__all__ = ["CONTENT_SOURCES", "OWNERLESS_ITEM", "ScreenedLines", "UNREADABLE_LINE", "open_lines", "screen_lines"]
