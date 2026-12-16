"""
Motet - The hold a workspace's proxy took, kept for a kept-awake workspace's renewal

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-23

Description:
    A workspace's egress proxy adds a person's credential to its code's
    requests (``workspace_entries``). Each command reads the credential
    then and sends it with the request, with a sign-in's ``expires_at``,
    and the proxy refuses a held value past that time
    (``credential_expired``) until the next command brings a fresh one.

    The worker does not renew a held value. The platform does, and only
    for a workspace its person keeps awake
    (``seats.keep_awake_renewal``). This module is the worker's part of
    that: it tells the tenant's Valkey which hold the seat took, so the
    platform knows what to read again once the worker has gone.

    - ``expect`` notes a hold just built (``HeldEntries`` from
      ``held_entries`` or ``skill_entries``) whose values include a
      sign-in's ``expires_at``: its origin (``HoldOrigin``, who and what to
      read, never a value) and the earliest expiry, for a few minutes, in
      this process's memory.
    - ``delivered``, after a kept workspace's link exchange that brought
      ``intercepts``: when the seat answered that hold as the one in force,
      it keeps it with the workspace (``seats.keep_awake.note_hold``): its
      id, origin and earliest expiry for a hold that was expected, or none
      for one with nothing to renew, which clears what was kept.

Dependencies:
    - motet.core.distributed.seats.keep_awake: ``note_hold``, the hold a seat took, in the tenant's Valkey
    - motet.core.workers.concurrency_primitives: WorkerLock over the expected holds

Usage:
    from motet.core.execution import workspace_refresh

    workspace_refresh.expect(held)                    # workspace_entries, for each hold it builds
    workspace_refresh.delivered(link, header, answer)  # workspace_seat_client, after a link exchange
    workspace_refresh.earliest_expiry(rows)            # the earliest expiry among credentials sent with a value

Notes:
    - Nothing here reads a credential, holds a user grant or sends a
      request: no value, leaf key or account name is logged or kept.
    - An expected hold that is never answered (its request failed) is
      forgotten after ``PENDING_FOR_S``; at most ``_PENDING_KEPT`` are
      kept.
    - ``REFRESH_AHEAD_S`` is when a renewal is due: that long before the
      earliest held sign-in expires, inside the Lockbox's refresh margin.
"""

from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, Optional, Tuple

import structlog

from motet.core.workers.concurrency_primitives import WorkerLock

logger = structlog.get_logger(__name__)

#: Renew this long before the earliest held sign-in expires: inside the Lockbox's 300 s refresh margin
#: (``oauth_manager.TOKEN_REFRESH_MARGIN_SECONDS``), so the read renews it.
REFRESH_AHEAD_S = 240.0
#: A hold built and never answered (its request failed) is forgotten after this long.
PENDING_FOR_S = 600.0
_PENDING_KEPT = 1024

_lock = WorkerLock()
_pending: Dict[str, Tuple[float, Any, float]] = {}  # hold id -> (built at, origin, earliest expiry)


def _epoch(value: Any) -> Optional[float]:
    """An ``expires_at`` (ISO, UTC when it names no zone) as epoch seconds; None for none or one that does not
    parse."""
    if not value:
        return None
    try:
        when = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return when.timestamp()


def earliest_expiry(credentials: Iterable[Dict[str, Any]]) -> Optional[float]:
    """The earliest ``expires_at`` among credentials sent with a value; None when none expires (a token)."""
    found = [_epoch(row.get("expires_at")) for row in credentials if isinstance(row, dict) and row.get("value")]
    times = [when for when in found if when is not None]
    return min(times) if times else None


def expect(held: Any) -> None:
    """Note a hold just built (``HeldEntries``) that a renewal may keep fresh: one with a sign-in among its values."""
    intercepts = held.intercepts or {}
    hold_id = str(intercepts.get("hold") or "")
    expires = earliest_expiry(intercepts.get("credentials") or [])
    if not hold_id or held.origin is None or expires is None:
        return
    now = time.time()
    with _lock:
        _pending[hold_id] = (now, held.origin, expires)
        for stale in [key for key, (at, _o, _e) in _pending.items() if now - at > PENDING_FOR_S]:
            _pending.pop(stale, None)
        while len(_pending) > _PENDING_KEPT:
            _pending.pop(next(iter(_pending)))


def delivered(link: Dict[str, Any], header: Dict[str, Any], answer: Dict[str, Any]) -> None:
    """After a link exchange of a kept workspace: keep the hold the seat took with the workspace.

    A request that brings a hold the seat answered as the one in force is
    kept in the tenant's Valkey (``keep_awake.note_hold``): with its origin
    and expiry when it was expected, else as none (it replaced the one kept
    there). A refresh's own exchange, a request with no hold and one the
    seat did not take change nothing.
    """
    intercepts = header.get("intercepts")
    if not isinstance(intercepts, dict) or intercepts.get("refresh"):
        return
    hold_id = str(intercepts.get("hold") or "")
    with _lock:
        expected = _pending.pop(hold_id, None) if hold_id else None
    taken = bool(hold_id) and answer.get("type") == "result" and answer.get("hold") == hold_id
    if not (taken and link.get("tenant_id") and link.get("seat_id")):
        return
    from motet.core.distributed.seats.keep_awake import note_hold

    _made_at, origin, expires = expected if expected is not None else (0.0, None, None)
    note_hold(str(link["tenant_id"]), str(link["seat_id"]), hold_id, origin, expires_at=expires)


def _reset() -> None:
    """Forget every expected hold (tests)."""
    with _lock:
        _pending.clear()


__all__ = ["PENDING_FOR_S", "REFRESH_AHEAD_S", "delivered", "earliest_expiry", "expect"]
