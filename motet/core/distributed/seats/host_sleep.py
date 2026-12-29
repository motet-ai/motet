"""
Motet - Sleep the tenants whose seats a seat host is about to stop holding

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-28

Description:
    A seat host's agent keeps the seats that run through its restart, but
    not a seat built on other slot addresses than the agent's own: it ends
    that seat. A deploy that changes the addresses names those seats here
    first. ``sleep_seats`` puts every tenant that owns one to sleep the way
    a move does (``tenant_idle.sleep_tenant``: each seat released on its
    usual path, hibernated where its role keeps memory, the tenant's own
    Valkey last) and discards the blanks among them, so the restart finds
    nothing of theirs running. Each tenant wakes at its next command.

Dependencies:
    - motet.core.distributed.seats.registry: the seats' records
    - motet.core.distributed.tenant_idle: ``sleep_tenant``
    - motet.core.distributed.seats.tenant: ``discard_worker_seat`` for a blank

Usage:
    from motet.core.distributed.seats.host_sleep import sleep_seats

    report = sleep_seats(["core_ab12cd34", "valkey_acme"], reason="seat host restart")
    # {"tenants": {"acme": {"errors": {}}}, "blanks": {}, "unknown": [], "errors": {}}

    python -m motet.core.distributed.seats.host_sleep core_ab12cd34 valkey_acme   # prints HOST_SLEEP {json}

Notes:
    - A whole tenant sleeps, not only the named seats: its seats call each
      other and its Valkey, and a tenant sleeps as one.
    - Nothing keeps a slept tenant from waking before the host's agent
      restarts; the caller looks at the host again and restarts only when
      no such seat runs.
    - A seat id no record names is reported as ``unknown`` and left alone.
    - ``errors`` maps every seat that still runs, or tenant that could not
      be slept, to why; empty means every named seat's tenant sleeps.
    - A tenant whose plan keeps its Valkey awake is slept too and named in
      ``wake_after``; ``--wake`` (``wake_tenants``) starts those Valkeys
      again once the host's agent is back.
"""

from __future__ import annotations

import json
import sys
from typing import Any, Dict, Iterable, List, Optional

import structlog

logger = structlog.get_logger(__name__)

STATUS_MARKER = "HOST_SLEEP"


def sleep_seats(seat_ids: Iterable[str], *, reason: str = "seat host restart", registry: Any = None) -> Dict[str, Any]:
    """Sleep every tenant that owns one of ``seat_ids`` and discard the blanks among them; what happened to each."""
    from motet.core.distributed.seats.registry import get_seat_registry
    from motet.core.distributed.seats.tenant import discard_worker_seat
    from motet.core.distributed.tenant_idle import sleep_tenant

    reg = registry or get_seat_registry()
    tenants: Dict[str, List[str]] = {}
    blanks: List[str] = []
    report: Dict[str, Any] = {"tenants": {}, "blanks": {}, "unknown": [], "errors": {}, "wake_after": []}
    for seat_id in sorted({str(s) for s in seat_ids if s}):
        record = reg.get(seat_id)
        if record is None:
            report["unknown"].append(seat_id)
        elif record.tenant_id:
            tenants.setdefault(record.tenant_id, []).append(seat_id)
        else:
            blanks.append(seat_id)
    for seat_id in blanks:
        try:
            answer = discard_worker_seat(seat_id)
            ok, why = bool(answer.get("success")), str(answer.get("error") or "stop failed")
        except Exception as exc:
            logger.error("host_sleep_blank_failed", seat_id=seat_id, error=str(exc), exc_info=True)
            ok, why = False, str(exc)
        report["blanks"][seat_id] = "discarded" if ok else why
        if not ok:
            report["errors"][seat_id] = why
    for tenant_id, named in sorted(tenants.items()):
        try:
            # A Valkey its plan keeps awake sleeps too: the restart would end it. The caller wakes it after.
            slept = sleep_tenant(tenant_id, reason=reason, past_keep_awake=True)
            errors = dict(slept.get("errors") or {})
            if slept.get("kept_awake"):
                report["wake_after"].append(tenant_id)
        except Exception as exc:
            logger.error("host_sleep_tenant_failed", tenant_id=tenant_id, seats=named, error=str(exc), exc_info=True)
            errors = {seat_id: f"tenant {tenant_id} was not slept: {exc}" for seat_id in named}
        report["tenants"][tenant_id] = {"seats": named, "errors": errors}
        report["errors"].update(errors)
    logger.info("host_sleep", reason=reason, tenants=sorted(tenants), blanks=blanks, unknown=report["unknown"],
                errors=len(report["errors"]))
    return report


def wake_tenants(tenant_ids: Iterable[str], *, cause: str = "seat host restarted") -> Dict[str, Any]:
    """Wake the Valkey of each of ``tenant_ids`` (those ``sleep_seats`` named in ``wake_after``); what happened to each."""
    from motet.core.distributed.tenant_valkey_sleep import wake, wake_cause

    report: Dict[str, Any] = {"woken": {}, "errors": {}}
    for tenant_id in sorted({str(t) for t in tenant_ids if t}):
        try:
            with wake_cause(cause):
                woken = wake(tenant_id)
            report["woken"][tenant_id] = {"seat_id": woken.get("seat_id"), "host_id": woken.get("host_id"),
                                          "seconds": woken.get("seconds")}
        except Exception as exc:
            logger.error("host_sleep_wake_failed", tenant_id=tenant_id, error=str(exc), exc_info=True)
            report["errors"][tenant_id] = str(exc)
    logger.info("host_sleep_woke", cause=cause, woken=sorted(report["woken"]), errors=len(report["errors"]))
    return report


def main(argv: Optional[List[str]] = None) -> int:
    """Seat ids as arguments: print ``HOST_SLEEP {json}`` (``sleep_seats``); exit 1 when a seat still runs.

    ``--wake <tenant> ...`` wakes those tenants' Valkeys instead (``wake_tenants``); exit 1 when one did not wake.
    """
    args = list(sys.argv[1:] if argv is None else argv)
    usage = ("usage: python -m motet.core.distributed.seats.host_sleep <seat_id> [<seat_id> ...]\n"
             "       python -m motet.core.distributed.seats.host_sleep --wake <tenant_id> [<tenant_id> ...]")
    waking = bool(args) and args[0] == "--wake"
    names = args[1:] if waking else args
    if not names or any(a.startswith("-") for a in names):
        print(usage, file=sys.stderr)
        return 2
    report = wake_tenants(names) if waking else sleep_seats(names)
    print(f"{STATUS_MARKER} " + json.dumps(report, default=str))
    return 1 if report["errors"] else 0


__all__ = ["STATUS_MARKER", "sleep_seats", "wake_tenants"]


if __name__ == "__main__":
    sys.exit(main())
