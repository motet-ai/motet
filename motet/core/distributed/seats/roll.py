"""
Motet - The seat roll: replace running seats on an older build without cutting their work

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-26

Description:
    A deploy re-bakes the seat hosts, and the seats that were running
    through it keep the build they started on (the host agent adopts
    them). Each host reports those seats as ``stale_seat_ids`` in its
    observation; ``roll_pass`` replaces them. A seat's running commands
    get ``BUSY_WAIT_S`` to finish before it is stopped; the pass never
    sits through that wait: it leaves the seat and the next one looks again.

    - **Workers: surge, then drain.** A new worker is ensured for the
      tenant first (``core.ensure_tenant_seat`` sent as ``system:seat-roll``:
      it starts on the host's build, a blank claimed for the tenant); once
      it is up, the old
      one leaves routing, and once it runs no command it drains
      (``drain_worker_seat``). The tenant
      never has fewer workers than before. When the replacement cannot
      start, the old worker keeps serving and the tenant is reported.
    - **Bundle seats: drain, then wake** (``drain_and_rewake_bundle_seat``)
      at a moment they run no command. Nothing stands in for them, so they
      stay in routing until then.
    - **Media seats: drain** (``drain_side_seat``) at such a moment; the
      next media command
      wakes them on the host's build. The **device broker seat** drains the
      same way; its devices wait on the relay.
    - **Workspace seats** hibernate (their volume is kept) once their tenant
      has no command in flight, and wake on the
      host's build at their next use; a fresh one (made for one call) is
      discarded instead. A stop ends the call a workspace runs at once. An **MCP server seat** is released when its
      tenant has no command in flight, and the next call's ensure starts
      it on the host's build.
    - **A seat of a role this build does not run** (its record names a
      role with no guest runtime) is discarded.
    - **Blanks** (no tenant) are terminated; the pool refills from the new golden.

    ``roll_status`` (``python -m motet.core.distributed.seats.roll status``)
    is every stale seat, the hosts still waiting for their goldens' recut,
    and what the hosts report but no record names, for the deploy's wait.

Dependencies:
    - motet.core.distributed.seats.registry: observations (``observed_roll_hosts``), records
    - motet.core.distributed.seats.tenant: ensure, drain and release helpers
    - motet.core.distributed.tenant_idle: ``tenant_activity`` (commands in flight)

Usage:
    from motet.core.distributed.seats.roll import roll_pass, roll_status

    report = roll_pass()          # the platform's ``imf.seats.roll`` job
    status = roll_status()        # {"observed", "seats", "waiting", "unknown"}

    python -m motet.core.distributed.seats.roll status    # prints ROLL_STATUS {json}

Notes:
    - One pass starts at most one replacement worker per tenant and takes
      every bundle, workspace, MCP server and blank seat on the list; the
      job runs again 15 seconds later.
    - A command still running when its seat's wait ends has the seat's own
      drain (``MOTET_FC_DRAIN_TIMEOUT``) left, then fails; in a workspace it
      is ended at once. An MCP server seat's wait has no end.
    - A worker that waits runs beside its replacement, so at most
      ``MAX_WAITING_WORKERS`` wait at once on the whole fleet; other busy
      ones serve on the older build until one is done or they are idle.
    - When a wait began is kept in the registry (``begin_roll_wait``), so a
      platform restart goes on with it.
    - A host whose observation is older than ``OBSERVATION_FRESH_SECONDS``
      says nothing: its seats are neither stale nor current until it answers.
    - A host's seats roll only once its goldens are cut from its new disks
      (its observation's ``stale_goldens`` is empty): a deploy re-bakes the
      disks first and recuts the goldens after, and the agent restarts in
      between. A host that does not report its goldens waits too.
"""

from __future__ import annotations

import json
import sys
import time
from typing import Any, Dict, List, Optional

import structlog

from motet.core.seat import roles

logger = structlog.get_logger(__name__)

STATUS_MARKER = "ROLL_STATUS"

#: How long the roll leaves a seat's running commands to finish before it stops the seat: the time limit of a model
#: call and of a tool call, the longest single steps a turn waits for.
BUSY_WAIT_S = 300.0
#: Workers waiting for their commands at once, on the whole fleet: each holds its memory beside its replacement's.
MAX_WAITING_WORKERS = 8


def _split_reported(reg: Any, by_host: Dict[str, Dict[str, Any]]) -> tuple:
    """The running records the hosts' stale ids name, sorted, and the ids no record names.

    A tenant Valkey is left out: it follows its valkey-bundle pin, not the
    build, so a host names one only when the pin moved, and that upgrade
    (its clients drained, Valkey restarted) is not a Motet deploy's roll.
    """
    from motet.core.distributed.seats.registry import STATE_RUNNING

    records, unknown = [], []
    for host in by_host.values():
        for seat_id in host["stale_seat_ids"]:
            record = reg.get(seat_id)
            if record is None:
                unknown.append(seat_id)
            elif record.state == STATE_RUNNING and record.role != roles.VALKEY.name:
                records.append(record)
    return sorted(records, key=lambda r: (r.tenant_id or "", r.role, r.seat_id)), sorted(unknown)


def _waiting(by_host: Dict[str, Dict[str, Any]]) -> Dict[str, str]:
    """Hosts whose stale seats wait for their goldens' recut, and why."""
    return {host_id: host["waiting"] for host_id, host in sorted(by_host.items()) if host["waiting"]}


def _rollable(reg: Any, by_host: Dict[str, Dict[str, Any]]) -> List[Any]:
    """The stale running records on hosts whose goldens are recut."""
    return _split_reported(reg, {h: v for h, v in by_host.items() if not v["waiting"]})[0]


def roll_status(*, registry: Any = None, now: Optional[float] = None) -> Dict[str, Any]:
    """What the roll still has to do, from one read of the hosts' observations.

    ``observed`` is False while no host has a fresh observation; ``seats``
    are the running records still on an older build; ``waiting`` names the
    hosts whose seats wait for their goldens' recut, and why; ``unknown``
    are ids a host reports that no record names (the reconcile stops them).
    """
    from motet.core.distributed.seats.registry import get_seat_registry

    reg = registry or get_seat_registry()
    by_host = reg.observed_roll_hosts(now=now)
    if by_host is None:
        return {"observed": False, "seats": [], "waiting": {}, "unknown": []}
    records, unknown = _split_reported(reg, by_host)
    return {"observed": True, "unknown": unknown, "waiting": _waiting(by_host),
            "seats": [{"seat_id": r.seat_id, "tenant_id": r.tenant_id, "role": r.role, "host_id": r.host_id}
                      for r in records]}


def _quiet(tenant_id: str, registry: Any) -> bool:
    from motet.core.distributed.tenant_idle import tenant_activity

    try:
        return int(tenant_activity(tenant_id, registry=registry).get("active_commands") or 0) == 0
    except Exception as exc:
        logger.warning("seat_roll_activity_unreadable", tenant_id=tenant_id, error=str(exc))
        return False


def ensure_replacement_worker(tenant_id: str, worker_id: str) -> Dict[str, Any]:
    """Start worker ``worker_id`` for the tenant on the host's build: ``core.ensure_tenant_seat`` sent as the platform.

    A command, not the seat function: the start restores a blank (the
    tenant's snapshot is the older build), and the command claims it for
    the tenant. The ensure's answer; raises with the command's error.
    """
    from motet.core.commands.builtin.tenancy import ensure_tenant_seat
    from motet.core.commands.command_data_classes import EnsureTenantSeatData
    from motet.core.distributed.tenant_keys import PLATFORM_TENANT_ID
    from motet.core.security.system_principals import SYSTEM_PRINCIPAL_SEAT_ROLL
    from motet.core.workers.platform_request import ask_platform

    return ask_platform(
        ensure_tenant_seat,
        EnsureTenantSeatData(tenant_id=tenant_id, worker_id=worker_id, requested_by=SYSTEM_PRINCIPAL_SEAT_ROLL),
        tenant_id=PLATFORM_TENANT_ID, project_id=None, principal_id=SYSTEM_PRINCIPAL_SEAT_ROLL,
        conversation_id=f"seat-roll-{tenant_id}", timeout_seconds=300,
    )


def _outcome(record: Any, ok_action: str, ok: bool, error: str = "", **detail: Any) -> Dict[str, Any]:
    """One seat's line in a roll pass: ``ok_action`` when it worked, else ``kept`` with its error."""
    return {"seat_id": record.seat_id, "role": record.role, "action": ok_action if ok else "kept", **detail,
            **({} if ok else {"error": error or "failed"})}


def _wait(record: Any, reason: str) -> Dict[str, Any]:
    """One seat's line in a roll pass that leaves it for a later one."""
    return {"seat_id": record.seat_id, "role": record.role, "action": "waiting", "reason": reason}


def _still_waits(tenant_id: str, record: Any, registry: Any) -> bool:
    """Whether the seat's running commands have time left; the wait starts here when it has not begun."""
    now = time.time()
    waited = now - registry.begin_roll_wait(record, now)
    if waited < BUSY_WAIT_S:
        return True
    logger.warning("seat_roll_wait_ended_busy", tenant_id=tenant_id, seat_id=record.seat_id, role=record.role,
                   waited_seconds=round(waited), note="stopped with commands still running")
    return False


def _replace_worker(tenant_id: str, record: Any, registry: Any, *, waiting: bool) -> Dict[str, Any]:
    """One more worker on the host's build, then the old one out of routing, and drained once it runs no command.

    ``waiting``: an earlier pass started the replacement and left the old
    worker to finish its commands.
    """
    from motet.core.distributed.seats.tenant import drain_worker_seat, leave_routing_for_roll, mint_tenant_seat_id

    detail: Dict[str, Any] = {}
    if not waiting:
        try:
            detail["replacement"] = ensure_replacement_worker(tenant_id, mint_tenant_seat_id())["worker_id"]
        except Exception as exc:
            logger.error("seat_roll_surge_failed", tenant_id=tenant_id, old_seat=record.seat_id, error=str(exc),
                         exc_info=True)
            return _outcome(record, "replaced", False, f"the replacement could not start: {exc!r}")
        # Before it leaves routing: a pass that stops here is not followed by a second replacement.
        registry.begin_roll_wait(record, time.time())
    running = leave_routing_for_roll(tenant_id, record.seat_id)
    if running and _still_waits(tenant_id, record, registry):
        return {**_wait(record, f"commands in flight: {running}"), **detail}
    drained = drain_worker_seat(tenant_id, record.seat_id)
    return _outcome(record, "replaced", drained["success"], drained["error"], drain=drained, **detail)


def _roll_workers(tenant_id: str, workers: List[Any], registry: Any, room: int) -> List[Dict[str, Any]]:
    """The workers already leaving, each looked at again; then one more replaced (a busy one while the fleet has ``room``)."""
    from motet.core.distributed.seats.tenant import seat_commands

    leaving = registry.roll_waits(workers)
    fresh = [r for r in workers if r.seat_id not in leaving]
    # One replacement started per pass: the tenant keeps its capacity while each is replaced.
    turn = [(r, True) for r in workers if r.seat_id in leaving] + [(r, False) for r in fresh[:1]]
    done: List[Dict[str, Any]] = []
    for record, waiting in turn:
        try:
            if not waiting and room <= 0 and seat_commands(tenant_id, record.seat_id):
                done.append(_wait(record, f"{MAX_WAITING_WORKERS} workers are already finishing their commands"))
                continue
            done.append(_replace_worker(tenant_id, record, registry, waiting=waiting))
        except Exception as exc:
            logger.error("seat_roll_seat_failed", tenant_id=tenant_id, seat_id=record.seat_id, role=record.role,
                         error=str(exc), exc_info=True)
            done.append(_outcome(record, "replaced", False, str(exc)))
    return done


def _discard_unknown_role(tenant_id: str, record: Any) -> Dict[str, Any]:
    """A running seat whose role this build has no guest runtime for: stopped for good, its record retired."""
    from motet.core.distributed.seats.lifecycle import get_lifecycle_service

    logger.warning("seat_roll_unknown_role_discarded", tenant_id=tenant_id, seat_id=record.seat_id, role=record.role)
    answer = get_lifecycle_service()._backend.stop_seat(record.seat_id, tenant_id=tenant_id)
    return _outcome(record, "retired", bool(answer.get("success")), str(answer.get("error") or "stop failed"))


def _roll_tenant(tenant_id: str, records: List[Any], registry: Any, room: int) -> List[Dict[str, Any]]:
    from motet.core.distributed.seats.tenant import (
        drain_and_rewake_bundle_seat,
        ON_DEMAND_ROLES,
        drain_side_seat,
        release_mcp_server_seat,
        release_workspace_seat,
        seat_commands,
    )

    done: List[Dict[str, Any]] = []
    for record in records:
        try:
            if (record.role == roles.BUNDLE.name or record.role in ON_DEMAND_ROLES) \
                    and seat_commands(tenant_id, record.seat_id) and _still_waits(tenant_id, record, registry):
                done.append(_wait(record, "commands in flight"))
            elif record.role == roles.WORKSPACE.name and not _quiet(tenant_id, registry) \
                    and _still_waits(tenant_id, record, registry):
                # Which command uses the workspace is not known here, so any of the tenant's holds it.
                done.append(_wait(record, "commands in flight"))
            elif record.role == roles.BUNDLE.name:
                outcome = drain_and_rewake_bundle_seat(tenant_id, record.seat_id)
                done.append(_outcome(record, "replaced", outcome["success"], outcome["error"], drain=outcome))
            elif record.role in ON_DEMAND_ROLES:
                outcome = drain_side_seat(ON_DEMAND_ROLES[record.role], tenant_id, record.seat_id)
                done.append(_outcome(record, "released", outcome["success"], outcome["error"], drain=outcome))
            elif record.role == roles.WORKSPACE.name:
                outcome = release_workspace_seat(seat_id=record.seat_id, tenant_id=tenant_id, keep_memory=True)
                done.append(_outcome(record, "released", outcome["success"], str(outcome.get("error") or "")))
            elif record.role == roles.MCP_SERVER.name:
                # Released when no command of the tenant is in flight; the next call's ensure
                # starts it on this build.
                if _quiet(tenant_id, registry):
                    outcome = release_mcp_server_seat(seat_id=record.seat_id, tenant_id=tenant_id, keep_memory=False,
                                                      generation=record.generation)
                    done.append(_outcome(record, "released", outcome["success"], str(outcome.get("error") or "")))
                else:
                    done.append(_wait(record, "commands in flight"))
            elif record.role not in roles.ROLES:
                done.append(_discard_unknown_role(tenant_id, record))
        except Exception as exc:
            logger.error("seat_roll_seat_failed", tenant_id=tenant_id, seat_id=record.seat_id, role=record.role,
                         error=str(exc), exc_info=True)
            done.append(_outcome(record, "replaced", False, str(exc)))
    workers = [r for r in records if r.role == roles.WORKER.name]
    return done + _roll_workers(tenant_id, workers, registry, room)


def _discard_blank(record: Any) -> Dict[str, Any]:
    """A blank on an older build: terminated, its row and record with it (the pool refills on the host's build)."""
    from motet.core.distributed.seats.tenant import discard_worker_seat

    answer = discard_worker_seat(record.seat_id)
    return _outcome(record, "retired", bool(answer.get("success")), str(answer.get("error") or "stop failed"))


def roll_pass(*, registry: Any = None, now: Optional[float] = None) -> Dict[str, Any]:
    """One pass of the roll over every host's stale seats; what it did, by tenant."""
    from motet.core.distributed.seats.registry import get_seat_registry

    reg = registry or get_seat_registry()
    started = time.monotonic()
    by_host = reg.observed_roll_hosts(now=now) or {}
    waiting = _waiting(by_host)
    if waiting:
        logger.info("seat_roll_hosts_waiting", waiting=waiting)
    seats = _rollable(reg, by_host)
    if not seats:
        return {"stale": 0, "tenants": {}, "waiting": waiting}
    by_tenant: Dict[str, List[Any]] = {}
    for record in seats:
        by_tenant.setdefault(record.tenant_id or "", []).append(record)
    report: Dict[str, Any] = {"stale": len(seats), "tenants": {}, "waiting": waiting}
    waiting_workers = len(reg.roll_waits([r for r in seats if r.role == roles.WORKER.name]))
    for tenant_id, records in sorted(by_tenant.items()):
        if not tenant_id:
            report["tenants"]["(blank)"] = [_discard_blank(r) for r in records]
            continue
        done = _roll_tenant(tenant_id, records, reg, MAX_WAITING_WORKERS - waiting_workers)
        waiting_workers += sum(1 for d in done if d["action"] == "waiting" and "replacement" in d)
        report["tenants"][tenant_id] = done
    report["seconds"] = round(time.monotonic() - started, 2)
    logger.info("seat_roll_pass", stale=report["stale"], tenants=sorted(report["tenants"]), seconds=report["seconds"],
                kept=[d["seat_id"] for ds in report["tenants"].values() for d in ds if d.get("action") in ("kept", "waiting")])
    return report


def main(argv: Optional[List[str]] = None) -> int:
    """``status``: print ``ROLL_STATUS {json}`` (``roll_status``) for the deploy's wait."""
    args = list(sys.argv[1:] if argv is None else argv)
    if args != ["status"]:
        print("usage: python -m motet.core.distributed.seats.roll status", file=sys.stderr)
        return 2
    print(f"{STATUS_MARKER} " + json.dumps(roll_status()))
    return 0


__all__ = ["BUSY_WAIT_S", "MAX_WAITING_WORKERS", "STATUS_MARKER", "ensure_replacement_worker", "roll_pass", "roll_status"]


if __name__ == "__main__":
    sys.exit(main())
