"""
Motet - Tenant idle policy: release a quiet tenant's seats

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-28

Description:
    The policy that drives seats to zero. ``ensure_tenant_seat`` and
    ``release_tenant_seats`` are the mechanism; this module is what calls
    the release side on a schedule.

    Idle is a **tenant-level** state, not a per-role one: a tenant is quiet
    when none of its worker seats has a command in flight (``active_commands``
    on the roster). The sweep records when it first saw the tenant quiet and
    counts the quiet from then, or from the last time a command started or
    finished on one of its workers when that came later
    (``last_command_at`` on the readiness row; a command that runs between
    two sweeps still counts), and, once that has lasted the tenant's idle TTL (``TenantDomainRecord
    .idle_ttl_seconds``; 0 = platform default, negative = never), releases
    the workers and then its MCP server seats as one operation under the
    tenant's seat lock. An MCP server seat never goes while a worker could
    still call it: their release starts once every leaving worker seat has
    drained (its hibernating guest retired its roster row) or stopped, so
    their quiesce and memory-file writes overlap the worker's write, and
    they are kept when a worker failed to leave. A tenant that Compose
    workers serve (``static`` in its activity) is skipped: they are not
    seats, keep it warm and may call its MCP servers. An MCP server seat
    also goes on its own idle timeout, and does not hold a tenant awake.
    The report's ``timings`` give each step's seconds.

    The release is one rule on every substrate: a seat whose host can
    hibernate and whose role keeps memory is hibernated, any other is
    stopped when it keeps a named volume (a workspace) and discarded
    otherwise. On Firecracker that hibernates one worker (refreshing
    ``tenant-{id}``) and discards the rest; on Docker every worker and side
    seat is discarded and a workspace stopped. The sweep asks for capabilities, never for a backend type.

    ``release_seat`` is the operator's release of one seat, on the same
    paths and under the same tenant seat lock: its role's usual outcome
    (``hibernated``, ``stopped``, ``discarded``), the tenant's own Valkey
    put to sleep (``sleep_tenant_valkey``), and its role's refusals
    (``SeatReleaseRefused``: a worker a stop would cut off, a Valkey
    something keeps up). ``release_tenant``
    with ``include_valkey`` releases to zero and then puts the Valkey to
    sleep the same way.

    The sweep also renews seat leases. A lease is minted only by a start,
    so a tenant with a running seat whose lease is dead (lapsed, or past its
    hard cap) is released at once, busy or not, and one whose lease nears
    the cap (``lease_renew_margin_seconds``) is released when quiet. This
    applies whatever the tenant's TTL, "never" included; its next command
    wakes it with fresh leases.

Dependencies:
    - motet.core.distributed.seats.tenant: seat lock, roster helpers, release
    - motet.core.distributed.seats.registry: the idle marker and lease renewal due
    - motet.core.tenancy.tenant_domains: the TTL (the stored record for a tenant whose Valkey sleeps) and a
      Valkey's keep-awake plan
    - motet.core.distributed.seats.keep_awake: ending a keep-awake that finished or reached its end time
    - motet.core.distributed.tenant_valkey_sleep: ``sleep_now`` and ``sweeping`` for one seat's release
    - motet.core.security.lockbox: the state of a person's entry (its revision, never its value), for an
      MCP server seat whose token was replaced

Usage:
    from motet.core.distributed.tenant_idle import release_seat, release_tenant, sweep_idle_tenants
    report = sweep_idle_tenants()   # the lifecycle worker runs this every minute
    release_seat("core_a1b2c3d4", reason="operator (admin-user)")       # one seat
    release_tenant("acme", reason="bench", wait_seconds=60, include_valkey=True, valkey_wait_seconds=60)

Notes:
    - A tenant whose ensure lock is held (a wake in progress) is skipped this
      round, never released underneath the wake.
    - ``release_and_run`` releases every seat of a tenant (kept-awake
      workspaces too, its Valkey left up) and runs a piece of work under the
      same seat lock, so no seat starts between the two: ``move_tenant``
      re-homes the tenant there, and an emergency key rotation writes its
      rows there with ``all_released``, which refuses the work
      (``SeatsNotReleased``) when a seat did not release, and
      ``workspace_memory=False``: its workspaces are stopped rather than
      hibernated, and every memory file a hibernated workspace of the
      tenant holds is dropped, so no managed process resumes from memory
      after the work (a process started with ``restart: on_wake`` starts
      again; any other is ``lost``).
    - ``sleep_tenant`` is that release with the tenant's own Valkey put to
      sleep under the same lock, and nothing else: every seat of the
      tenant is off its host, each on its usual path, until its next
      command wakes it (a seat host about to restart its agent on other
      seat addresses asks for it, ``seats.host_sleep``).
    - A tenant with a live hold (``SeatRegistry.hold_tenant``: work no
      roster counts, such as a publish listing a version in a seat) is
      busy: not released while held, by the sweep or a quiet-only lease
      renewal. A hold lapses at its TTL.
    - A tenant with nothing running is not "idle"; its marker is cleared.
      With Valkey sleep on, its own Valkey is put to sleep then
      (``tenant_valkey_sleep.maybe_sleep``) when nothing has used it for
      the sleep grace, unless its domain's ``valkey_keep_awake`` is set,
      whatever its idle TTL ("never" included: a never-release tenant is
      not released by idleness while something of it runs, but its Valkey
      sleeps once nothing does); a tenant whose Valkey sleeps is skipped. The whole sweep runs inside
      ``sweeping()``: it never wakes a tenant's Valkey.
      Its worker seats the roster does not list (``unlisted_tenant_seats``:
      the seat registry records them running for it and the host runs them)
      count as running, and their rows' commands as in flight, so the sweep
      releases them (the release terminates them).
    - Workspaces past their life are discarded (``retire_idle_workspaces``,
      through ``discard_workspace_seat``): a kept one hibernated longer
      than ``MOTET_WORKSPACE_RETIRE_TTL_S``, and a fresh one (made for one
      call) older than ``FRESH_WORKSPACE_GRACE_S`` whatever its state, so a
      worker that died mid-call leaves nothing behind for long. A
      workspace of a deleted conversation (its tombstone in
      ``workspace_tombstones``) is discarded on every pass whatever its
      state, so a delete's discard that failed is retried. A tenant's
      release discards its running fresh workspaces instead of keeping them.
      ``workspace_retires_at`` is that rule as a time, which the workspace
      lists show. The same pass drops usage reports
      (``workspace_usage``) of workspaces with no record left.
    - A person's own workspace (``own_workspaces``) has no seat TTL: it is
      deleted, record and attachments, once it has gone its owner's
      ``retire_after_days`` unused (its last call or its owner's last use,
      ``retire_own_workspaces``), and the same pass discards a seat whose
      own record is gone, so an owner's delete whose discard failed is
      retried. Attachments of deleted conversations are dropped there too.
    - A workspace hibernated with its memory (Firecracker, managed processes
      running at the release) loses the memory file after
      ``MOTET_WORKSPACE_MEMORY_TTL_S`` (default 24 hours) and keeps its
      volume (``drop_memory_files``): it is ``stopped`` and wakes from the
      golden, as a workspace with no process does. A hibernated tenant Valkey does the same
      after ``MOTET_VALKEY_MEMORY_TTL_S`` (default seven days) and then
      reloads its AOF on wake.
    - A tenant Valkey is never released with the tenant's seats: it only
      sleeps, through ``maybe_sleep`` above.
    - A workspace a person keeps awake (``seats.keep_awake``; the
      platform's mark, ``SeatRegistry.kept_awake_until``) is not the
      tenant running (``tenant_activity``'s ``kept_awake``, left out of
      ``workspaces``): the release releases the workers, side seats and MCP
      server seats as before and leaves it running (``workspaces.kept_awake``
      in the report), and its Valkey then sleeps as for a tenant with
      nothing running. The pass ends a keep-awake whose workspace's last
      call reported no program running (``keep_awake.sweep``, while the
      Valkey is awake), and one that reached its end time, with its Audit
      row and the chat's end-of-job line (``keep_awake.end_lapsed``, from
      the platform's marks alone while the Valkey sleeps). A
      workspace whose keep-awake ended is released once the tenant has
      been quiet for its TTL, as any other. A move releases a kept-awake
      workspace too.
    - The listing of domains leaves out a tenant whose Valkey sleeps. After
      the tenants, the pass reads the workspace seat records once (the
      same read ages them, ``retire_idle_workspaces``) and handles each
      tenant it left out that has a running workspace and whose Valkey
      seat's record says it sleeps (``_sweep_asleep_tenant``), from the
      platform alone: its lapsed keep-awakes end, and a running workspace
      no one keeps awake is released once the tenant has been quiet for
      its TTL (``lapsed_workspaces_released``), the TTL from the domain's
      stored record (``TenantDomainRegistry.stored_domains``), read only
      when there is such a workspace. A sleeping tenant with nothing
      running costs no read of its own.
    - An MCP server seat hibernated longer than
      ``MOTET_MCP_SERVER_SNAPSHOT_TTL_S`` (default seven days, 0 keeps it)
      is discarded (``retire_idle_mcp_server_seats``): its snapshot goes
      from its host and the bucket and its record is retired. Its state is
      memory only, and an instance per conversation is not called again
      once the conversation is left; a call that does come starts a seat
      from the golden.
    - An MCP server seat whose person replaced their token is discarded
      with its snapshot (``sweep_stream_link_seats``, verdict
      ``replaced``). The seat's record keeps the revision of the entry its
      server was started with; the pass reads the entry's row for each
      such seat that nothing else discards (``Lockbox.state``: the
      state and the revision, never the value) and compares. Each seat
      is read for once every ``MOTET_MCP_SERVER_ENTRY_CHECK_INTERVAL_S``
      (default two hours, 0 reads every pass), from the time kept on its
      record, and at most ``ENTRY_CHECKS_PER_PASS`` seats a pass; a seat
      not read for yet, or left unread through a long sleep, is due at
      once. A row that cannot be read keeps the seat and is read again
      next pass. A sign-in is not compared.
    - ``timings``: workspaces, bundles, workers (their whole release),
      ``mcp_servers``, total. The hibernated worker's host-side steps
      (quiesce, the wait for the memory-write gate, the write) are under
      ``workers.hibernate_timings`` when the host reports them.
    - The wake side of the policy is the API: a product command for a tenant
      with no ready seat kicks ``core.ensure_tenant_seat`` and waits
      (``motet.interfaces.api.v1.commands``).
"""

from __future__ import annotations

import time
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

import structlog

from motet.core.workers.concurrency_primitives import worker_sleep
from motet.core.workers.sync_portal import portal_run_many
from motet.core.utils.env import env_int
from motet.core.distributed.seats.tenant import (
    ReleaseProgress,
    _READY_STATES,
    _TenantSeatLock,
    _assignment_of,
    _is_ghost_seat,
    _running_seat_ids,
    _state_value,
    discard_mcp_server_seat,
    discard_workspace_seat,
    drop_memory_file,
    holds_memory_file,
    is_fresh_workspace,
    own_workspace_id,
    static_tenant_workers,
    unlisted_tenant_seats,
    release_side_seats,
    release_tenant_seats,
    release_workspace_seat,
)
from motet.core.distributed.tenant_keys import normalize_tenant_id
from motet.core.distributed.seats.backends import (
    OUTCOME_BUSY, OUTCOME_DISCARDED, OUTCOME_STOPPED, Capability,
)
from motet.core.distributed.seats.roles import (
    MCP_SERVER_ROLE, SIDE_RELEASE_ROLES, VALKEY_SEAT_ROLE, WORKSPACE_ROLE, valkey_seat_id,
)

logger = structlog.get_logger(__name__)

# Tenant ids the sweep never touches: the operator pool is not a product
# domain and has no seats to release.
_NEVER_SWEPT = frozenset({"platform"})


def tenant_activity(tenant_id: str, *, running: Any = None, registry: Any = None,
                    now: Optional[float] = None) -> Dict[str, Any]:
    """What is running for a tenant and whether any of it is busy.

    ``running`` is the backend's ``running_seat_ids()`` (None when it cannot
    tell), passed in so one sweep asks the host once.

    ``workspaces`` is its running workspaces but those a person keeps
    awake (``kept_awake``, by the platform's keep-awake marks): a kept-awake
    workspace is not the tenant running, so it keeps neither the workers
    nor the tenant's Valkey up.

    ``unlisted`` is the tenant's running worker seats the roster does not
    list for it (``unlisted_tenant_seats``); a row they still have counts
    its commands in flight. A worker leaving routing (``terminating``) is no
    seat to route to, and what it still runs counts, whether or not the host
    can say what it runs. ``static`` is the Compose workers routed to it
    (``static_tenant_workers``): not seats, so nothing releases them.
    """
    from motet.core.distributed.worker_readiness import WorkerState, get_readiness_service

    seats: List[str] = []
    leaving: Set[str] = set()
    active = 0
    last_command_at = 0.0
    workers = get_readiness_service().get_tenant_workers(tenant_id)
    for info in workers.values():
        state = _state_value(info)
        if _assignment_of(info) != tenant_id or (state not in _READY_STATES and state != WorkerState.TERMINATING.value):
            continue
        if _is_ghost_seat(info, running=running):
            continue
        if state == WorkerState.TERMINATING.value:
            leaving.add(str(info.worker_id))
        else:
            seats.append(str(info.worker_id))
        active += max(0, int(getattr(info, "active_commands", 0) or 0))
        last_command_at = max(last_command_at, _float_or_zero(getattr(info, "last_command_at", 0)))
    unlisted = unlisted_tenant_seats(tenant_id, seats, running=running)
    static = static_tenant_workers(workers, tenant_id, running=running)
    for seat_id in (s for s in unlisted if s not in leaving):
        active += max(0, int(getattr(workers.get(seat_id), "active_commands", 0) or 0))
        last_command_at = max(last_command_at, _float_or_zero(getattr(workers.get(seat_id), "last_command_at", 0)))

    from motet.core.distributed.seats.registry import STATE_RUNNING

    # A running workspace is the tenant's too: counted, so a release that
    # failed to release one is tried again rather than seen as "nothing running".
    workspaces: List[str] = []
    kept: List[str] = []
    if registry is not None:
        try:
            workspaces = sorted(r.seat_id for r in registry.list(tenant_id=tenant_id, role=WORKSPACE_ROLE, state=STATE_RUNNING))
            kept = sorted(registry.kept_awake_until(workspaces, now=now))
            workspaces = [seat_id for seat_id in workspaces if seat_id not in kept]
        except Exception as exc:
            logger.warning("tenant_activity_workspaces_unreadable", tenant_id=tenant_id, error=str(exc))
    return {
        "tenant_id": tenant_id,
        "seats": sorted(seats),
        "unlisted": unlisted,
        "static": static,
        "active_commands": active,
        "last_command_at": last_command_at,
        "workspaces": workspaces,
        "kept_awake": kept,
    }


def _float_or_zero(value: Any) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def quiet_for(since: float, last_command_at: float, now: float) -> float:
    """How long a tenant has been quiet: since the sweep first saw it quiet, or since its last command started or
    finished when that came later (a command between two sweeps)."""
    return max(0.0, now - max(float(since), float(last_command_at or 0)))


def release_tenant(
    tenant_id: str, *, reason: str = "idle", wait_seconds: float = 0.0, keep: int = 0, require_idle: bool = False,
    include_valkey: bool = False, valkey_wait_seconds: float = 0.0,
) -> Dict[str, Any]:
    """Take one tenant down to ``keep`` worker seats, under the tenant's seat lock.

    ``keep == 0`` is "to zero": workers first, then the tenant's MCP server
    seats (never while a worker stays). ``keep > 0`` scales the workers
    down and leaves the MCP server seats up, since the remaining workers
    may still call them.

    ``include_valkey`` (``keep`` must be 0) then puts the tenant's own
    Valkey to sleep, last and with no sleep grace (``sleep_tenant_valkey``),
    still under the lock; the report's ``valkey`` says whether it sleeps or
    why it stays up. ``valkey_wait_seconds`` bounds the wait for what keeps
    it up a short while after a release (undrained streams, a busy gateway).

    Raises RuntimeError when the lock is held (a wake is in progress) after
    ``wait_seconds``; the sweep treats that as "not this round". With
    ``require_idle`` (the sweep) the tenant's activity is read again under
    the lock and a tenant that has turned busy is not released (RuntimeError,
    likewise "not this round").
    """
    from motet.core.distributed.seats.lifecycle import get_lifecycle_service
    from motet.core.distributed.seats.registry import get_seat_registry

    tid = normalize_tenant_id(tenant_id)
    keep = max(0, int(keep))
    if include_valkey and keep:
        raise ValueError("include_valkey releases to zero: keep must be 0")
    backend = get_lifecycle_service()._backend
    ttl = 600 + int(max(0.0, valkey_wait_seconds)) if include_valkey else 600
    with _TenantSeatLock(tid, wait_seconds=wait_seconds, ttl_seconds=ttl):
        if require_idle:
            busy = int(tenant_activity(tid, running=_running_seat_ids()).get("active_commands") or 0)
            if busy > 0:
                raise RuntimeError(f"tenant {tid} turned busy ({busy} in flight) before its release")
            held = get_seat_registry().holds(tid)
            if held:
                raise RuntimeError(f"tenant {tid} is held ({', '.join(held)}) before its release")
        report = _release_locked(tid, backend, reason=reason, keep=keep)
        if include_valkey:
            report["valkey"] = sleep_tenant_valkey(tid, backend, wait_seconds=valkey_wait_seconds)
    return report


# What ``sleep_now`` answers while a release's trailing work settles: worth waiting for.
_VALKEY_SETTLING = ("undrained:", "busy at its gateway", "a seat of the tenant runs")
# What it answers when the platform could not ask: a failure, not a refusal.
_VALKEY_FAILED = ("drain check failed", "sleep failed")
_VALKEY_POLL_S = 2.0
# How long a move waits for the tenant's Valkey to sleep after its release (undrained streams, a busy gateway).
MOVE_VALKEY_WAIT_S = 60.0


def sleep_tenant_valkey(tid: str, backend: Any, *, wait_seconds: float = 0.0, registry: Any = None,
                        past_keep_awake: bool = False) -> Dict[str, Any]:
    """Put ``tid``'s own Valkey to sleep now (``sleep_now``: no sleep grace); the caller holds the tenant's seat lock.

    ``status`` is ``asleep`` (``outcome``: its record's state, ``hibernated``
    with its memory file or ``stopped`` with its volume), ``refused`` with the
    reason it stays up (another seat of the tenant runs, its plan keeps it
    awake, a hold, undrained entries, a busy gateway, sleep off), or
    ``failed`` when the drain check or the sleep itself failed. A refusal
    that a release's trailing work clears (``_VALKEY_SETTLING``) is asked
    again every two seconds for up to ``wait_seconds``; when that runs out
    the reason says what was still keeping it up and for how long.
    ``past_keep_awake`` sleeps a Valkey its plan keeps awake too: for a
    host whose agent's restart would end it (``sleep_tenant``).
    """
    from motet.core.distributed.seats.registry import get_seat_registry
    from motet.core.distributed.tenant_valkey_sleep import sleep_now, valkey_asleep
    from motet.core.tenancy.tenant_domains import TenantDomainRegistry

    registry = registry or get_seat_registry()

    def outcome() -> str:
        record = registry.get(valkey_seat_id(tid))
        return str(getattr(record, "state", "") or OUTCOME_STOPPED)

    if valkey_asleep(tid, registry):
        return {"status": "asleep", "outcome": outcome(), "changed": False, "waited_s": 0.0}
    domain = TenantDomainRegistry().get_domain(tid)
    if domain is not None and getattr(domain, "valkey_keep_awake", False) and not past_keep_awake:
        return {"status": "refused", "reason": "kept awake by its plan (valkey_keep_awake)", "waited_s": 0.0}
    started = time.monotonic()
    deadline = started + max(0.0, float(wait_seconds))
    while True:
        answer = sleep_now(tid, registry=registry)
        waited = round(time.monotonic() - started, 2)
        if answer == "asleep":
            return {"status": "asleep", "outcome": outcome(), "changed": True, "waited_s": waited}
        if answer.startswith(_VALKEY_FAILED):
            return {"status": "failed", "reason": answer, "waited_s": waited}
        if not answer.startswith(_VALKEY_SETTLING):
            return {"status": "refused", "reason": answer, "waited_s": waited}
        if time.monotonic() + _VALKEY_POLL_S > deadline:
            return {"status": "refused", "reason": _still_up(answer, waited), "waited_s": waited}
        worker_sleep(_VALKEY_POLL_S)


def _still_up(answer: str, waited: float) -> str:
    """Why a Valkey's sleep was refused once its wait ran out, in an operator's words."""
    why = answer
    if answer.startswith("a seat of the tenant runs"):
        why += ("; a stopped seat's record reads running until the host observation retires it, so after hard "
                "stops ask again with a longer valkey_wait_seconds, and release a seat that does run first")
    elif answer.startswith("undrained:"):
        why += "; the platform has not yet drained what the tenant's Valkey holds for it"
    return f"{why} (still so after waiting {waited:.0f} s)" if waited else why


class SeatUnknown(LookupError):
    """No seat of that id in the registry (never started, or terminated and its record gone)."""


def release_seat(
    seat_id: str, *, reason: str = "operator", requested_by: str = "", wait_seconds: float = 60.0,
    valkey_wait_seconds: float = 0.0,
) -> Dict[str, Any]:
    """Release one seat with its role's usual outcome, under its tenant's seat lock, through the idle release's paths.

    Workers ``release_tenant_seats(seat_id=...)``: the tenant's last one
    hibernates (its quiesce finishes its commands), any other is discarded
    as a scale-down discards it, and one with commands in flight that the
    discard would cut off is refused. Workspaces ``release_workspace_seat`` (a
    fresh one is discarded); bundle, media and device broker seats
    ``release_side_seats`` with the seat named; an MCP
    server seat ``release_mcp_server_seat`` (its next call starts or wakes
    it); the tenant's own Valkey ``sleep_tenant_valkey``.

    Returns the report: ``outcome`` is what happened to the seat's VM or
    container as its backend answered, the same for every role:
    ``hibernated`` (its memory kept), ``stopped`` (its volume kept),
    ``discarded`` or ``unchanged``; ``changed`` is False when
    it was already released. The tenant's Valkey's report also carries
    ``valkey``, whose ``status`` ``asleep`` is the sleep the platform acts
    on (its gateway holds clients, passes over tenants skip it). Raises ``SeatUnknown``
    for no such seat, ``SeatReleaseRefused`` (or ``SeatLockBusy``, another
    change to the tenant past ``wait_seconds``) for a refusal, and any other
    exception for a failure. Never wakes a sleeping tenant Valkey.
    """
    from motet.core.distributed.seats.lifecycle import get_lifecycle_service
    from motet.core.distributed.seats.registry import STATE_RUNNING, get_seat_registry, is_released
    from motet.core.distributed.seats.tenant import SeatReleaseRefused
    from motet.core.distributed.tenant_valkey_sleep import sweeping

    started = time.monotonic()
    with sweeping():
        registry = get_seat_registry()
        record = registry.get(seat_id)
        if record is None:
            raise SeatUnknown(f"no seat {seat_id!r} in the registry")
        tid = normalize_tenant_id(record.tenant_id)
        if not tid:
            raise SeatReleaseRefused(f"{seat_id} serves no tenant (a blank): nothing to release it to")
        backend = get_lifecycle_service()._backend
        ttl = 600 + int(max(0.0, valkey_wait_seconds))
        with _TenantSeatLock(tid, wait_seconds=wait_seconds, ttl_seconds=ttl):
            record = registry.get(seat_id)  # read again under the lock: a release or stop may have beaten us here
            if record is None:
                raise SeatUnknown(f"no seat {seat_id!r} in the registry")
            if is_released(record.state):
                report: Dict[str, Any] = {"outcome": record.state, "changed": False, "note": "already released"}
                if record.role == VALKEY_SEAT_ROLE:
                    report["valkey"] = {"status": "asleep", "changed": False, "waited_s": 0.0}
            elif record.state != STATE_RUNNING:
                raise SeatReleaseRefused(f"{seat_id} is {record.state}: a start of it is under way")
            else:
                report = _release_one_locked(record, tid, backend, valkey_wait_seconds=valkey_wait_seconds)
    report = {"seat_id": seat_id, "tenant_id": tid, "role": record.role, "reason": reason,
              "requested_by": requested_by, **report, "seconds": round(time.monotonic() - started, 2)}
    logger.info("seat_released", **{k: v for k, v in report.items() if not isinstance(v, (dict, list))})
    return report


def _release_one_locked(record: Any, tid: str, backend: Any, *, valkey_wait_seconds: float) -> Dict[str, Any]:
    """``release_seat``'s work for a running seat; the caller holds the tenant's seat lock."""
    from motet.core.distributed.seats.roles import MCP_SERVER_ROLE, SIDE_SEAT_ROLES, WORKER_ROLE, mcp_server_keeps_memory
    from motet.core.distributed.seats.tenant import SeatReleaseRefused, release_mcp_server_seat

    seat_id, role = record.seat_id, record.role
    if role == WORKER_ROLE:
        result = release_tenant_seats(tenant_id=tid, seat_id=seat_id, keep_memory=True)
        if result.get("errors"):
            raise RuntimeError(f"{seat_id} did not leave: {result['errors'][seat_id] if seat_id in result['errors'] else result['errors']}")
        if seat_id not in result["outcomes"]:
            raise RuntimeError(f"{seat_id} was not among the workers that left: {sorted(result['outcomes'])}")
        return {"outcome": result["outcomes"][seat_id], "changed": True, "workers": result}
    if role == WORKSPACE_ROLE:
        answer = release_workspace_seat(seat_id=seat_id, tenant_id=tid, keep_memory=True, generation=record.generation)
        if is_fresh_workspace(record):
            if not answer.get("success"):
                raise RuntimeError(f"{seat_id} was not discarded: {answer.get('error') or answer.get('note')}")
            return {"outcome": OUTCOME_DISCARDED, "changed": True, "answer": answer}
        return _released(answer, seat_id)
    if role == MCP_SERVER_ROLE:
        # Its service's x-seat.warm, recorded at ensure: a warm: false server is discarded.
        return _released(release_mcp_server_seat(seat_id=seat_id, tenant_id=tid, keep_memory=mcp_server_keeps_memory(record),
                                                 generation=record.generation), seat_id)
    if role in SIDE_SEAT_ROLES:
        return _side_released(release_side_seats(tid, backend, role=role, seat_id=seat_id)[role], seat_id)
    if role == VALKEY_SEAT_ROLE:
        slept = sleep_tenant_valkey(tid, backend, wait_seconds=valkey_wait_seconds)
        if slept["status"] == "refused":
            raise SeatReleaseRefused(f"its Valkey stays up: {slept['reason']}")
        if slept["status"] != "asleep":
            raise RuntimeError(f"its Valkey did not go to sleep: {slept.get('reason')}")
        return {"outcome": slept["outcome"], "changed": bool(slept.get("changed")), "valkey": slept}
    raise SeatReleaseRefused(f"{seat_id} is a {role} seat, which has no release")


def _released(answer: Dict[str, Any], seat_id: str) -> Dict[str, Any]:
    """A backend release's answer as a release report: its ``outcome`` as it came; busy is refused, a failure raises."""
    if answer.get("note") == "superseded_by_a_newer_ensure":
        return {"outcome": "unchanged", "changed": False, "note": "a newer ensure of the seat superseded this release",
                "answer": answer}
    if answer.get("outcome") == OUTCOME_BUSY:
        from motet.core.distributed.seats.tenant import SeatReleaseRefused

        raise SeatReleaseRefused(f"{seat_id} is busy: {answer.get('error') or answer.get('note') or 'in use'}")
    if not answer.get("success"):
        raise RuntimeError(f"{seat_id} did not release: {answer.get('error') or answer.get('note') or 'no answer'}")
    from motet.core.distributed.seats.tenant import answer_outcome

    return {"outcome": answer_outcome(answer, seat_id), "changed": True, "answer": answer}


def _side_released(released: Dict[str, Any], seat_id: str) -> Dict[str, Any]:
    """A side seat release's report for one seat: refused while its ensure runs or when a command woke it again."""
    from motet.core.distributed.seats.tenant import SeatReleaseRefused

    errors = released.get("errors") or {}
    if seat_id in errors or errors.get("_lookup"):
        raise RuntimeError(f"{seat_id} did not release: {errors.get(seat_id) or errors.get('_lookup')}")
    if seat_id in (released.get("kept") or []):
        raise SeatReleaseRefused(f"an ensure of {seat_id} is under way")
    if seat_id in (released.get("rewoken") or []):
        raise SeatReleaseRefused(f"a command reached {seat_id} while it was released; it was woken again to run it")
    if seat_id not in (released.get("released") or []):
        raise SeatReleaseRefused(f"{seat_id} is not running")
    return {"outcome": released["outcomes"][seat_id], "changed": True, "release": released}


def _release_locked(tid: str, backend: Any, *, reason: str, keep: int, spare_kept_awake: bool = True,
                    workspace_memory: bool = True) -> Dict[str, Any]:
    """``release_tenant``'s work; the caller holds the tenant's seat lock.

    A workspace a person keeps awake stays running unless ``spare_kept_awake``
    is False (a move, which re-homes every seat). Without ``workspace_memory``
    a workspace is stopped with its volume, never hibernated with its memory.
    """
    from motet.core.distributed.seats.registry import get_seat_registry

    started = time.monotonic()
    timings: Dict[str, float] = {}

    def _mark(step: str, since: float) -> float:
        now = time.monotonic()
        timings[step] = round(now - since, 2)
        return now

    # A workspace is owned by a worker seat: it is released before the workers.
    workspaces = (_release_workspace_seats(tid, backend, spare_kept_awake=spare_kept_awake,
                                           keep_memory=workspace_memory) if keep == 0
                  else {"released": [], "errors": {}, "kept_awake": []})
    t = _mark("workspaces", started)
    if workspaces.get("errors"):
        logger.warning("tenant_release_workspace_failed", tenant_id=tid, errors=workspaces["errors"])
    mcp_servers: Dict[str, Any] = {"released": [], "errors": {}}
    # Side seats (bundle, media, the device broker) go with the tenant, role by role in
    # the table's release order; they are not its worker seats. The device broker's
    # devices stay connected to the relay while it is released.
    if keep == 0:
        side = release_side_seats(tid, backend, timings=timings)
    else:
        side = {spec.name: {"released": [], "errors": {}} for spec in SIDE_RELEASE_ROLES}
        timings.update({spec.report_key: 0.0 for spec in SIDE_RELEASE_ROLES})
    t = time.monotonic()
    if keep > 0:
        workers = release_tenant_seats(tenant_id=tid, keep=keep, keep_memory=True)
        _mark("workers", t)
    else:
        workers, mcp_servers = _release_workers_then_mcp_servers(tid, timings, t)
        if mcp_servers.get("errors"):
            logger.warning("tenant_release_mcp_server_failed", tenant_id=tid, errors=mcp_servers["errors"])
        if not workers.get("errors"):
            get_seat_registry().clear_idle(tid)
    timings["total"] = round(time.monotonic() - started, 2)
    report = {
        "tenant_id": tid,
        "reason": reason,
        "keep": keep,
        "workers": workers,
        "workspaces": workspaces,
        "mcp_servers": mcp_servers,
        **{spec.report_key: side[spec.name] for spec in SIDE_RELEASE_ROLES},
        "timings": timings,
    }
    logger.info(
        "tenant_released",
        tenant_id=tid,
        reason=reason,
        hibernated=workers.get("hibernated"),
        discarded=len(workers.get("discarded") or []),
        mcp_servers_released=len(mcp_servers.get("released") or []),
        mcp_servers_note=mcp_servers.get("note"),
        timings=timings,
        hibernate_timings=workers.get("hibernate_timings"),
    )
    return report


def _release_workers_then_mcp_servers(
    tid: str, timings: Dict[str, float], since: float,
) -> "tuple[Dict[str, Any], Dict[str, Any]]":
    """Workers to zero, and the tenant's MCP server seats as soon as no leaving worker can call them, side by side."""
    progress = ReleaseProgress()

    def _workers() -> Dict[str, Any]:
        result = release_tenant_seats(tenant_id=tid, keep=0, keep_memory=True, progress=progress)
        timings["workers"] = round(time.monotonic() - since, 2)
        return result

    def _mcp_servers() -> Dict[str, Any]:
        # They go once no leaving worker can call them, beside the workers and not before them.
        while (state := progress.state()) == "wait":
            worker_sleep(0.1)
        if state == "kept":
            # A worker that did not release may still call them: they stay up, and the idle
            # marker stays so the next sweep tries again.
            return {"released": [], "errors": {}, "note": "kept: a worker did not release",
                    "worker_errors": dict(progress.failed)}
        begun = time.monotonic()
        report = _release_mcp_server_seats(tid)
        timings["mcp_servers"] = round(time.monotonic() - begun, 2)
        return report

    outcomes = portal_run_many(lambda step: step(), [(_workers,), (_mcp_servers,)])
    workers, mcp_servers = outcomes
    if isinstance(workers, BaseException):
        raise workers
    if isinstance(mcp_servers, BaseException):
        mcp_servers = {"released": [], "errors": {"_release": f"{type(mcp_servers).__name__}: {mcp_servers}"}}
    if workers.get("errors") and str(mcp_servers.get("note") or "").startswith("kept"):
        logger.warning("tenant_release_mcp_servers_kept", tenant_id=tid, worker_errors=workers["errors"])
    return workers, mcp_servers


def move_tenant(
    tenant_id: str, host_id: str = "", *, reason: str = "operator", wait_seconds: float = 60.0, push_wait_seconds: float = 120.0
) -> Dict[str, Any]:
    """Release a tenant and name a host as where its seats wake next.

    The release hibernates every seat (workspaces, workers, then its MCP
    server seats), and its own Valkey is put to sleep last, still under the
    lock (``sleep_tenant_valkey``, waiting up to ``MOVE_VALKEY_WAIT_S`` for
    the release's trailing work); a Valkey that does not sleep moves nothing
    (``note: not_moved``, ``valkey`` says why). The fleet then has each
    seat's host push its version and volume to the bucket, waits for the
    pushes, and re-homes every record to ``host_id`` (the least loaded
    active host when empty), the Valkey's with its volume, or none when one
    is not in the bucket in time or a seat still runs. The target fetches
    the Valkey's files before it is handed the Valkey (``valkey_pull`` says
    how that went; a failed one stops nothing). The tenant's next ensure
    wakes on the target, which pulls what it lacks and restores warm. Needs a fleet (``move_tenant`` on the backend).
    """
    from motet.core.distributed.seats.backends_fleet import MOVE_PULL_WAIT_S
    from motet.core.distributed.seats.lifecycle import get_lifecycle_service

    tid = normalize_tenant_id(tenant_id)
    backend = get_lifecycle_service()._backend
    if Capability.MULTI_HOST not in backend.capabilities:
        raise RuntimeError("moving a tenant needs a fleet of Firecracker hosts (Capability.MULTI_HOST); this backend has one host")
    from motet.core.distributed.seats.registry import get_seat_registry

    records = get_seat_registry().list(tenant_id=tid)
    # One lock across the release and the re-homing: a wake in between would
    # start a seat on the old host while its record was being moved. The
    # pushes run at once, a few at a time, then the target fetches the Valkey;
    # the lock outlasts them all.
    ttl = int(600 + MOVE_VALKEY_WAIT_S + MOVE_PULL_WAIT_S + push_wait_seconds * max(1, len(records)))

    def _move() -> Dict[str, Any]:
        # The Valkey goes with the seats or nothing moves: a worker re-homed
        # without it would wake where it cannot reach it, and the wake would
        # start a new worker beside the Valkey instead.
        valkey = _sleep_valkey_for_move(tid, backend)
        if valkey is not None and valkey.get("status") != "asleep":
            seats = sorted(r.seat_id for r in get_seat_registry().list(tenant_id=tid))
            why = valkey.get("reason") or valkey.get("status")
            return {"tenant_id": tid, "target": host_id, "moved": [], "stayed": [], "running": [valkey_seat_id(tid)],
                    "errors": {valkey_seat_id(tid): f"its Valkey did not sleep: {why}"}, "note": "not_moved",
                    "not_moved": seats, "valkey": valkey}
        moved = backend.move_tenant(tid, host_id, wait_seconds=push_wait_seconds)
        if valkey is not None:
            moved["valkey"] = valkey
        return moved

    released, moved = release_and_run(tid, _move, reason=f"move ({reason})", wait_seconds=wait_seconds, ttl_seconds=ttl)
    logger.info("tenant_moved", tenant_id=tid, target=moved.get("target"), moved=len(moved.get("moved") or []), errors=len(moved.get("errors") or {}))
    return {"tenant_id": tid, "released": released, **moved}


class SeatsNotReleased(RuntimeError):
    """A release left seats of the tenant running; ``errors`` names each with why."""

    def __init__(self, tenant_id: str, errors: Dict[str, str]) -> None:
        super().__init__(f"tenant {tenant_id}: {len(errors)} seat(s) did not release: "
                         + "; ".join(f"{seat}: {why}" for seat, why in sorted(errors.items())))
        self.tenant_id, self.errors = tenant_id, errors


def _sleep_valkey_for_move(tid: str, backend: Any, *, past_keep_awake: bool = False) -> Optional[Dict[str, Any]]:
    """Put the tenant's own Valkey to sleep for a move (the caller holds the seat lock); None when it has no Valkey
    record or it already sleeps."""
    from motet.core.distributed.seats.registry import get_seat_registry, is_released

    registry = get_seat_registry()
    record = registry.get(valkey_seat_id(tid))
    if record is None or is_released(record.state):
        return None
    if past_keep_awake:
        return sleep_tenant_valkey(tid, backend, wait_seconds=MOVE_VALKEY_WAIT_S, registry=registry, past_keep_awake=True)
    return sleep_tenant_valkey(tid, backend, wait_seconds=MOVE_VALKEY_WAIT_S, registry=registry)


def sleep_tenant(tenant_id: str, *, reason: str, wait_seconds: float = 60.0, past_keep_awake: bool = False) -> Dict[str, Any]:
    """Release every seat of a tenant and put its own Valkey to sleep, under one hold of its seat lock.

    The release is ``release_and_run``'s (kept-awake workspaces too); the
    Valkey sleeps last, waiting up to ``MOVE_VALKEY_WAIT_S`` for the
    release's trailing work. ``errors`` names every seat still running
    with why, the Valkey included; empty means nothing of the tenant runs.
    A Valkey its plan keeps awake stays up unless ``past_keep_awake``;
    ``kept_awake`` says the plan does, so the caller wakes it again.
    Raises RuntimeError when the seat lock is held past ``wait_seconds``.
    """
    from motet.core.distributed.seats.lifecycle import get_lifecycle_service

    from motet.core.tenancy.tenant_domains import TenantDomainRegistry

    tid = normalize_tenant_id(tenant_id)
    backend = get_lifecycle_service()._backend
    ttl = int(900 + MOVE_VALKEY_WAIT_S)
    # The stored record: the projection is in its Valkey, which may already sleep while a kept-awake workspace runs.
    domain = TenantDomainRegistry().stored_domains([tid]).get(tid)
    kept_awake = bool(domain is not None and getattr(domain, "valkey_keep_awake", False))
    released, valkey = release_and_run(tid, lambda: _sleep_valkey_for_move(tid, backend, past_keep_awake=past_keep_awake),
                                       reason=reason, wait_seconds=wait_seconds, ttl_seconds=ttl)
    errors = release_errors(released)
    if valkey is not None and valkey.get("status") != "asleep":
        errors[valkey_seat_id(tid)] = f"its Valkey did not sleep: {valkey.get('reason') or valkey.get('status')}"
    logger.info("tenant_slept", tenant_id=tid, reason=reason, errors=len(errors), kept_awake=kept_awake)
    return {"tenant_id": tid, "released": released, "valkey": valkey, "errors": errors, "kept_awake": kept_awake}


def release_errors(report: Dict[str, Any]) -> Dict[str, str]:
    """Seat -> why it did not release, from every part of a release report (``_release_locked``)."""
    found: Dict[str, str] = {}
    for part in report.values():
        if isinstance(part, dict) and isinstance(part.get("errors"), dict):
            found.update({str(seat): str(why) for seat, why in part["errors"].items()})
    return found


def release_and_run(tenant_id: str, work: Callable[[], Any], *, reason: str, wait_seconds: float = 60.0,
                    ttl_seconds: int = 900, all_released: bool = False,
                    workspace_memory: bool = True) -> Tuple[Dict[str, Any], Any]:
    """Release every seat of the tenant (kept-awake workspaces too; its Valkey stays up), then run ``work``, both
    under the tenant's seat lock: ``(release report, work's result)``.

    No seat of the tenant starts until ``work`` returns. With
    ``all_released`` a seat the release left running raises
    ``SeatsNotReleased`` and ``work`` does not run, so ``work`` sees the
    tenant with nothing running (an emergency key rotation writes its rows
    here); without it ``work`` runs whatever the release reported.

    Without ``workspace_memory`` no workspace of the tenant keeps its memory:
    a running one is stopped with its volume, and a hibernated one's memory
    file is dropped (``workspace_memory_files`` in the report; a file not
    dropped counts as a seat not released).
    """
    from motet.core.distributed.seats.lifecycle import get_lifecycle_service
    from motet.core.distributed.seats.registry import get_seat_registry, is_released

    tid = normalize_tenant_id(tenant_id)
    backend = get_lifecycle_service()._backend
    released: Dict[str, Any] = {"note": "nothing running"}
    with _TenantSeatLock(tid, wait_seconds=wait_seconds, ttl_seconds=ttl_seconds):
        if any(not is_released(r.state) for r in get_seat_registry().list(tenant_id=tid)):
            released = _release_locked(tid, backend, reason=reason, keep=0, spare_kept_awake=False,
                                       workspace_memory=workspace_memory)
        if not workspace_memory:
            released["workspace_memory_files"] = _drop_workspace_memory_files(tid)
        failed = release_errors(released) if all_released else {}
        if failed:
            raise SeatsNotReleased(tid, failed)
        return released, work()


def _drop_workspace_memory_files(tenant_id: str) -> Dict[str, Any]:
    """Drop the memory file of every hibernated workspace of the tenant, whatever its age (``drop_memory_files``
    drops them by age): its next start restores the golden with its volume."""
    from motet.core.distributed.seats.registry import STATE_HIBERNATED, get_seat_registry

    report: Dict[str, Any] = {"dropped": [], "errors": {}}
    for record in get_seat_registry().list(tenant_id=tenant_id, role=WORKSPACE_ROLE, state=STATE_HIBERNATED):
        if not holds_memory_file(record):
            continue
        try:
            answer = drop_memory_file(seat_id=record.seat_id, tenant_id=tenant_id, wait_seconds=10.0)
        except RuntimeError as exc:
            report["errors"][record.seat_id] = f"busy: {exc}"
            continue
        if not answer.get("success"):
            report["errors"][record.seat_id] = str(answer.get("error") or "drop failed")
        elif answer.get("snapshot_id"):
            report["dropped"].append(record.seat_id)
    if report["dropped"] or report["errors"]:
        logger.info("tenant_workspace_memory_files_dropped", tenant_id=tenant_id, dropped=report["dropped"],
                    errors=report["errors"])
    return report


def _release_workspace_seats(tenant_id: str, backend: Any, *, spare_kept_awake: bool = True,
                             keep_memory: bool = True) -> Dict[str, Any]:
    """Release every running workspace seat of a tenant, each keeping its volume (the release discards a fresh one).

    One a person keeps awake stays running (``kept_awake`` in the report)
    while ``spare_kept_awake``. Without ``keep_memory`` each is stopped, not
    hibernated with its running processes.
    """
    from motet.core.distributed.seats.registry import STATE_RUNNING, get_seat_registry

    registry = get_seat_registry()
    records = list(registry.list(tenant_id=tenant_id, role=WORKSPACE_ROLE, state=STATE_RUNNING))
    kept = sorted(registry.kept_awake_until([r.seat_id for r in records])) if spare_kept_awake else []
    report: Dict[str, Any] = {"released": [], "errors": {}, "kept_awake": kept}
    for record in records:
        if record.seat_id in kept:
            continue
        try:
            answer = release_workspace_seat(
                seat_id=record.seat_id, tenant_id=tenant_id, keep_memory=keep_memory, generation=record.generation
            )
        except Exception as exc:
            logger.warning("tenant_release_workspace_failed", tenant_id=tenant_id, seat_id=record.seat_id, error=str(exc))
            report["errors"][record.seat_id] = str(exc)
            continue
        if answer.get("success"):
            report["released"].append(record.seat_id)
        else:
            report["errors"][record.seat_id] = str(answer.get("error") or answer.get("note") or "release failed")
    return report


def _running_workspace_ids(tenant_id: str, registry: Any) -> List[str]:
    from motet.core.distributed.seats.registry import STATE_RUNNING

    return sorted(r.seat_id for r in registry.list(tenant_id=tenant_id, role=WORKSPACE_ROLE, state=STATE_RUNNING))


def _release_lapsed_workspaces(tenant_id: str, seat_ids: List[str]) -> Dict[str, Any]:
    """Release workspaces whose keep-awake ended while the tenant's Valkey sleeps: each as the idle release does."""
    from motet.core.distributed.seats.registry import get_seat_registry

    report: Dict[str, Any] = {"released": [], "errors": {}}
    for seat_id in seat_ids:
        record = get_seat_registry().get(seat_id)
        if record is None:
            continue
        try:
            answer = release_workspace_seat(seat_id=seat_id, tenant_id=tenant_id, keep_memory=True,
                                            generation=record.generation)
        except Exception as exc:
            logger.warning("lapsed_workspace_release_failed", tenant_id=tenant_id, seat_id=seat_id, error=str(exc))
            report["errors"][seat_id] = str(exc)
            continue
        if answer.get("success"):
            report["released"].append(seat_id)
            logger.info("lapsed_workspace_released", tenant_id=tenant_id, seat_id=seat_id,
                        outcome=answer.get("outcome"))
        else:
            report["errors"][seat_id] = str(answer.get("error") or answer.get("note") or "release failed")
    return report


def _sweep_asleep_tenant(tid: str, running: List[str], registry: Any, now: float, report: Dict[str, Any],
                         *, domain: Any = None) -> None:
    """One tenant whose Valkey sleeps, from the platform's records alone: it never reads or wakes that Valkey.

    Nothing of the tenant runs but its workspaces (``running``, the running
    workspace seat ids): its workers' roster is in the sleeping Valkey. A
    keep-awake among them that reached its end time is ended
    (``keep_awake.end_lapsed``: its Audit row and its chat's ending note), and a
    workspace no person keeps awake is released once the tenant has been quiet
    for its idle TTL, as any other. The TTL is the domain's stored record
    (``TenantDomainRegistry.stored_domains``), read only when there is such a
    workspace; ``domain`` is one the caller already holds.
    """
    from motet.core.distributed.seats import keep_awake
    from motet.core.tenancy.tenant_domains import TenantDomainRegistry, effective_idle_ttl_seconds

    report["skipped"][tid] = "its Valkey sleeps"
    try:
        ended = keep_awake.end_lapsed(tid, registry, running, now=now, tenant_valkey=False) if running else []
    except Exception as exc:
        logger.warning("keep_awake_lapse_failed", tenant_id=tid, error=str(exc), error_type=type(exc).__name__)
        ended = []
    if ended:
        report.setdefault("keep_awake_ended", []).extend(ended)
    kept = registry.kept_awake_until(running, now=now) if running else {}
    lapsed = [seat_id for seat_id in running if seat_id not in kept]
    if not lapsed:
        registry.clear_idle(tid)
        return
    if domain is None:
        try:
            domain = TenantDomainRegistry().stored_domains([tid]).get(tid)
        except Exception as exc:  # the next pass reads it again; the workspaces stay up meanwhile
            logger.warning("asleep_tenant_domain_unreadable", tenant_id=tid, error=str(exc),
                           error_type=type(exc).__name__)
            report["skipped"][tid] = f"its Valkey sleeps; its domain: {exc}"
            return
    ttl = effective_idle_ttl_seconds(domain) if domain is not None else None
    if ttl is None:
        registry.clear_idle(tid)
        report["skipped"][tid] = "never; its Valkey sleeps" if domain is not None else "no domain; its Valkey sleeps"
        return
    # Counted toward its TTL like any tenant: idle, then released, not skipped.
    del report["skipped"][tid]
    since = registry.mark_idle(tid, now)
    if now - since < ttl:
        report["idle"][tid] = round(now - since)
        return
    released = _release_lapsed_workspaces(tid, lapsed)
    report.setdefault("lapsed_workspaces_released", []).extend(released["released"])
    if not released["errors"]:
        registry.clear_idle(tid)


def _sweep_asleep_tenants(records: List[Any], visited: Set[str], registry: Any, now: float,
                          report: Dict[str, Any]) -> None:
    """The tenants the pass over domains left out because their Valkey sleeps, found from ``records`` (the pass's
    one scan of the workspace seat records): each tenant with a running workspace whose Valkey seat's record says
    it sleeps (``valkey_asleep``) gets ``_sweep_asleep_tenant``. A sleeping tenant with no running workspace costs
    nothing here."""
    from motet.core.distributed.seats.registry import STATE_RUNNING
    from motet.core.distributed.tenant_valkey_sleep import sleep_enabled, valkey_asleep

    if not sleep_enabled():
        return
    running: Dict[str, List[str]] = {}
    for record in records:
        tid = normalize_tenant_id(record.tenant_id or "")
        if record.state != STATE_RUNNING or not tid or tid in visited or tid in _NEVER_SWEPT:
            continue
        running.setdefault(tid, []).append(record.seat_id)
    for tid, seat_ids in sorted(running.items()):
        try:
            if not valkey_asleep(tid, registry):
                continue
            report["checked"] += 1
            _sweep_asleep_tenant(tid, sorted(seat_ids), registry, now, report)
        except Exception as exc:  # one tenant failing leaves the others and the next pass
            logger.error("asleep_tenant_sweep_failed", tenant_id=tid, error=str(exc), exc_info=True)
            report["skipped"][tid] = f"its Valkey sleeps; failed: {exc}"


def _end_finished_keep_awakes(tenant_id: str, registry: Any, now: float) -> List[str]:
    """End the keep-awakes of the tenant's running workspaces that reached their end time, or whose last call
    reported no program running."""
    from motet.core.distributed.seats import keep_awake

    running = _running_workspace_ids(tenant_id, registry)
    return keep_awake.sweep(tenant_id, registry, running, now=now) if running else []


def _release_mcp_server_seats(tenant_id: str) -> Dict[str, Any]:
    """Release every running MCP server seat of a tenant.

    Each keeps its memory where its server's ``warm`` says so and its host
    can.
    """
    from motet.core.distributed.seats.registry import STATE_RUNNING, get_seat_registry
    from motet.core.distributed.seats.roles import MCP_SERVER, mcp_server_keeps_memory
    from motet.core.distributed.seats.tenant import release_mcp_server_seat

    report: Dict[str, Any] = {"released": [], "errors": {}}
    records = list(get_seat_registry().list(tenant_id=tenant_id, role=MCP_SERVER.name, state=STATE_RUNNING))
    if not records:
        return report

    def _release(record: Any) -> Dict[str, Any]:
        answer: Dict[str, Any] = release_mcp_server_seat(
            seat_id=record.seat_id, tenant_id=tenant_id, keep_memory=mcp_server_keeps_memory(record),
            generation=record.generation)
        return answer

    # Side by side: each is its own seat on its own lock.
    for record, answer in zip(records, portal_run_many(_release, [(record,) for record in records])):
        if isinstance(answer, BaseException):
            logger.warning("tenant_release_mcp_server_failed", tenant_id=tenant_id, seat_id=record.seat_id,
                           error=str(answer), error_type=type(answer).__name__)
            report["errors"][record.seat_id] = str(answer)
        elif answer.get("success"):
            report["released"].append(record.seat_id)
        else:
            report["errors"][record.seat_id] = str(answer.get("error") or answer.get("note") or "release failed")
    return report


def workspace_retire_ttl_seconds() -> int:
    """How long a hibernated workspace keeps its snapshot and volume with nobody asking for it (default seven days)."""
    return max(0, env_int("MOTET_WORKSPACE_RETIRE_TTL_S", 7 * 86400))


def memory_ttl_seconds(role: str) -> int:
    """How long a hibernated seat of ``role`` keeps its memory file before it wakes the cheaper way, from its volume.

    A workspace's (its managed processes, resumable) ``MOTET_WORKSPACE_MEMORY_TTL_S``,
    default a day; a tenant Valkey's (a warm wake instead of an AOF reload)
    ``MOTET_VALKEY_MEMORY_TTL_S``, default seven days.
    """
    if role == VALKEY_SEAT_ROLE:
        return max(0, env_int("MOTET_VALKEY_MEMORY_TTL_S", 7 * 86400))
    return max(0, env_int("MOTET_WORKSPACE_MEMORY_TTL_S", 86400))


def drop_memory_files(*, now: Optional[float] = None) -> Dict[str, Any]:
    """Drop the memory file of every workspace or tenant Valkey hibernated with one longer than its role's TTL.

    A Firecracker workspace released with managed processes running keeps
    a memory file so they resume on wake, and a tenant Valkey keeps one so
    its wake skips the AOF reload. Past the TTL (``memory_ttl_seconds``)
    the file goes and the volume stays: the next wake restores the golden
    with the volume, where the workspace starts each process marked
    ``restart: on_wake`` again and Valkey loads its AOF. A seat whose lock
    is held (an ensure waking it) is the next pass's.
    """
    from motet.core.distributed.seats.registry import STATE_HIBERNATED, get_seat_registry

    now = time.time() if now is None else float(now)
    report: Dict[str, Any] = {"dropped": [], "errors": {}}
    for role in (WORKSPACE_ROLE, VALKEY_SEAT_ROLE):
        ttl = memory_ttl_seconds(role)
        for record in get_seat_registry().list(role=role, state=STATE_HIBERNATED):
            if not holds_memory_file(record) or now - float(record.updated_at or record.created_at or now) < ttl:
                continue
            try:
                answer = drop_memory_file(seat_id=record.seat_id, tenant_id=record.tenant_id)
            except RuntimeError as exc:
                report["errors"][record.seat_id] = f"busy: {exc}"
                continue
            if not answer.get("success"):
                report["errors"][record.seat_id] = str(answer.get("error") or "drop failed")
            elif answer.get("snapshot_id"):
                report["dropped"].append(record.seat_id)
    if report["dropped"] or report["errors"]:
        logger.info("memory_files_dropped", dropped=report["dropped"], errors=report["errors"])
    return report


def mcp_server_snapshot_ttl_seconds() -> int:
    """How long a hibernated MCP server seat keeps its snapshot with nobody calling it (default seven days; 0 keeps it)."""
    return max(0, env_int("MOTET_MCP_SERVER_SNAPSHOT_TTL_S", 7 * 86400))


def retire_idle_mcp_server_seats(*, now: Optional[float] = None) -> Dict[str, Any]:
    """Discard every MCP server seat hibernated longer than ``mcp_server_snapshot_ttl_seconds``.

    The seat's snapshot goes from its host and the bucket and its record is
    retired (``discard_mcp_server_seat``); the instance's next
    call starts a seat from the golden. A seat whose lock is held (an
    ensure waking it) is the next pass's, and one that woke meanwhile is
    left alone.
    """
    from motet.core.distributed.seats.registry import STATE_HIBERNATED, get_seat_registry

    ttl = mcp_server_snapshot_ttl_seconds()
    now = time.time() if now is None else float(now)
    report: Dict[str, Any] = {"retired": [], "errors": {}, "ttl": ttl}
    if ttl <= 0:
        return report
    for record in get_seat_registry().list(role=MCP_SERVER_ROLE, state=STATE_HIBERNATED):
        if not record.snapshot_id or now - float(record.updated_at or record.created_at or now) < ttl:
            continue
        try:
            answer = discard_mcp_server_seat(
                seat_id=record.seat_id, tenant_id=record.tenant_id, wait_seconds=0.0, hibernated_on=record.snapshot_id)
        except RuntimeError as exc:
            report["errors"][record.seat_id] = f"busy: {exc}"
            continue
        if not answer.get("success"):
            report["errors"][record.seat_id] = str(answer.get("error") or "discard failed")
        elif not answer.get("note"):
            report["retired"].append(record.seat_id)
    if report["retired"] or report["errors"]:
        logger.info("mcp_server_seats_retired", retired=report["retired"], errors=report["errors"], ttl=ttl)
    return report


# A listing seat (a version listed for its publish) older than this was left by a publish that died.
LISTING_SEAT_GRACE_S = 900


def stream_link_seat_verdict(record: Any, *, now: float, entry: Optional[Dict[str, Any]], ended_at: float = 0.0,
                             use_allowed: Optional[bool] = None, last_used: float = 0.0,
                             current_revision: str = "") -> str:
    """Why an MCP server seat should go, or "" to leave it.

    The platform's idle pass ends a seat for each of these
    (``sweep_stream_link_seats``):

    - ``listing_left``: a publish's listing seat that outlived its listing;
    - ``uninstalled``: its server is no longer installed for the tenant;
    - ``ended``: started before the server's last restart or disable;
    - ``revoked``: its person no longer allows the server their entry (``use_allowed`` False);
    - ``replaced``: its person saved another token since its server was started (``current_revision``, the
      revision in the token's row now, is not the one on the seat's record);
    - ``idle``: running, and unused for the server's idle timeout (released, not discarded).

    ``entry`` is the tenant's installed entry (None: not installed),
    ``last_used`` the newest of the seat's start and its last answer.
    ``current_revision`` is "" when it was not read or there is nothing to
    compare: the seat is then never ``replaced``, and neither is one whose
    record holds no revision.
    """
    from motet.core.distributed.seats.registry import STATE_RUNNING
    from motet.core.distributed.seats.roles import mcp_server_entry_revision
    from motet.core.mcp.protocol import MCP_DISCOVERY_TENANT_ID

    started = float(getattr(record, "run_started_at", 0.0) or record.created_at or 0.0)
    if f":{MCP_DISCOVERY_TENANT_ID}" in str(record.instance_key or ""):
        return "listing_left" if now - started > LISTING_SEAT_GRACE_S else ""
    if entry is None:
        return "uninstalled"
    if ended_at and started < ended_at:
        return "ended"
    if use_allowed is False:
        return "revoked"
    started_with = mcp_server_entry_revision(record)
    if current_revision and started_with and current_revision != started_with:
        return "replaced"
    if record.state == STATE_RUNNING:
        from motet.core.mcp.server_config import MCPInstanceConfig, normalize_server_config_dict

        try:
            timeout = MCPInstanceConfig(**normalize_server_config_dict(
                str(record.service_id), dict(entry.get("config") or {}))).idle_timeout_seconds()
        except Exception as exc:
            logger.warning("mcp_link_seat_config_unreadable", seat_id=record.seat_id, service_id=record.service_id,
                           error=str(exc), error_type=type(exc).__name__)
            return ""
        if timeout > 0 and now - max(started, float(last_used or 0.0)) > timeout:
            return "idle"
    return ""


def _link_seat_facts(record: Any, entry: Optional[Dict[str, Any]], client: Any) -> Dict[str, Any]:
    """What the verdict needs from the tenant's working set: the last end, the person's use, the last answer."""
    from motet.core.mcp.server_control import seats_ended_at
    from motet.core.mcp.protocol import StreamType, generate_stream_name, infer_scope_from_instance_key, parse_instance_key
    from motet.core.security import lockbox_uses

    tenant, service, key = str(record.tenant_id), str(record.service_id), str(record.instance_key or "")
    facts: Dict[str, Any] = {"ended_at": seats_ended_at(tenant, service, redis_client=client)}
    visibility, _lifecycle = infer_scope_from_instance_key(service, key)
    auth = (entry or {}).get("config", {}).get("auth") or {}
    if auth.get("from") == "person" and auth.get("entry"):
        parts = parse_instance_key(service, visibility, key)
        if parts.get("principal_id"):
            consumer = lockbox_uses.mcp_consumer(service)
            found = lockbox_uses.record(tenant, str(auth["entry"]), parts.get("project_id"), parts["principal_id"],
                                        consumer, redis=client)
            if found is None:
                # No person's record: a service principal's seat holds while the organization's entry is shared
                # with it and the server's use is on (``lockbox_org``); for anyone else this is False. It also
                # ends at the entry's own moment: a token replaced or removed, a share or a use ended.
                facts["use_allowed"] = _shared_use_allowed(tenant, str(auth["entry"]), parts.get("project_id"),
                                                           str(parts["principal_id"]), consumer, client)
                principal_end = _principal_seats_ended_at(tenant, str(auth["entry"]), client)
                if principal_end:
                    facts["ended_at"] = max(float(facts.get("ended_at") or 0.0), principal_end)
            else:
                facts["use_allowed"] = found.get("allowed") is True and found.get("on") is True
    responses = generate_stream_name(service, visibility, key, StreamType.RESPONSES, routing_prefix=record.seat_id,
                                     bus_tenant_id=tenant)
    newest = client.xrevrange(responses, count=1)
    if newest:
        entry_id = newest[0][0]
        facts["last_used"] = int((entry_id.decode() if isinstance(entry_id, bytes) else str(entry_id)).split("-")[0]) / 1000
    return facts


def _shared_use_allowed(tenant: str, entry: str, project: Any, principal: str, consumer: str, client: Any) -> bool:
    """Whether a service principal's seat may keep the organization's entry it was started with: the share and the
    server's use (``OrganizationLockbox.shared_use_allowed``). False for a principal that is no service principal,
    and when the records cannot be read (logged): the seat is then discarded, as a person's switched-off use is."""
    from motet.core.security.lockbox_org import OrganizationLockbox

    try:
        return OrganizationLockbox(redis=client).shared_use_allowed(entry, tenant, project, principal, consumer)
    except Exception as exc:
        logger.warning("mcp_link_seat_share_unread", tenant_id=tenant, entry=entry, error=str(exc)[:200],
                       error_type=type(exc).__name__)
        return False


def _principal_seats_ended_at(tenant: str, entry: str, client: Any) -> float:
    """When the organization's ``entry`` last stopped being wanted in service principals' seats (0 for never). A
    record that cannot be read is logged and read again next pass; the seat's use check still holds meanwhile."""
    from motet.core.security.lockbox_shares import principal_seats_ended_at

    try:
        return principal_seats_ended_at(tenant, entry, redis=client)
    except Exception as exc:
        logger.warning("mcp_link_seat_principal_end_unread", tenant_id=tenant, entry=entry, error=str(exc)[:200],
                       error_type=type(exc).__name__)
        return 0.0


def mcp_server_entry_check_interval_seconds() -> int:
    """How often the idle pass reads a person's entry row for one MCP server seat (default two hours; 0 every pass).

    The longest a replaced token stays in a seat nobody calls again, while
    its organization is awake.
    """
    return max(0, env_int("MOTET_MCP_SERVER_ENTRY_CHECK_INTERVAL_S", 2 * 3600))


# The most entry rows one pass reads: a pass that finds more seats due (a first pass, a large organization waking)
# reads the rest on later passes, so it never runs long for this.
ENTRY_CHECKS_PER_PASS = 1000


def _entry_check_due(record: Any, now: float) -> bool:
    """Whether the pass should read this seat's entry row now: it holds a revision, and the interval has passed
    since the row was last read for it (a seat never read for is due)."""
    from motet.core.distributed.seats.roles import mcp_server_entry_checked_at, mcp_server_entry_revision

    if not mcp_server_entry_revision(record):
        return False
    return now - mcp_server_entry_checked_at(record) >= mcp_server_entry_check_interval_seconds()


def _mark_entry_checked(seat_id: str, now: float) -> None:
    """Keep on the seat's record when its entry row was read. Never raises: an unwritten time reads the row again
    next pass."""
    from motet.core.distributed.seats.registry import get_seat_registry
    from motet.core.distributed.seats.roles import MCP_ENTRY_CHECKED_AT_FIELD

    try:
        get_seat_registry().set_fields(seat_id, {MCP_ENTRY_CHECKED_AT_FIELD: str(int(now))})
    except Exception as exc:
        logger.warning("mcp_link_seat_entry_check_not_recorded", seat_id=seat_id, error=str(exc)[:200],
                       error_type=type(exc).__name__, exc_info=True)


def _token_revision_now(record: Any, entry: Optional[Dict[str, Any]], client: Any) -> Optional[str]:
    """The revision of the token the seat's person uses for its server now, read from the token's own row.

    One ``Lockbox.state`` read: the state and the revision, no value and
    no audit row. "" when there is nothing to compare: the server does not
    use a person's entry, the entry is gone, or it is a sign-in (the
    access token a server was started with ends by itself, and every
    refresh is a new revision). None when the row cannot be read: that
    is logged, and the seat is kept and read for again next pass. The
    revision is never logged.
    """
    from motet.core.mcp.protocol import infer_scope_from_instance_key, parse_instance_key
    from motet.core.security import lockbox_uses
    from motet.core.security.lockbox import Lockbox, entry_kinds
    from motet.core.security.lockbox_templates import KIND_TOKEN
    from motet.core.utils.async_helpers import run_async_safe

    tenant, service, key = str(record.tenant_id), str(record.service_id), str(record.instance_key or "")
    auth = (entry or {}).get("config", {}).get("auth") or {}
    if auth.get("from") != "person" or not auth.get("entry") or KIND_TOKEN not in entry_kinds(str(auth["entry"])):
        return ""  # no person's entry, or one that is only ever a sign-in: nothing is read
    try:
        visibility, _lifecycle = infer_scope_from_instance_key(service, key)
        parts = parse_instance_key(service, visibility, key)
        if not parts.get("principal_id"):
            return ""
        state = run_async_safe(Lockbox(redis=client).state(
            str(auth["entry"]), tenant, parts.get("project_id"), parts["principal_id"],
            lockbox_uses.mcp_consumer(service)))
    except Exception as exc:
        logger.warning("mcp_link_seat_entry_unread", seat_id=record.seat_id, service_id=service, tenant_id=tenant,
                       error=str(exc)[:200], error_type=type(exc).__name__, exc_info=True)
        return None
    return str(state.revision or "") if state.kind == KIND_TOKEN else ""


def sweep_stream_link_seats(*, now: Optional[float] = None) -> Dict[str, Any]:
    """End the MCP server seats that should not be there (``stream_link_seat_verdict``).

    An idle one is released (its memory kept where its server's ``warm``
    says so); the others are discarded with their snapshots. A seat whose
    record holds the revision of a person's entry, and that nothing else
    discards, has that entry's row read when its check is due
    (``_entry_check_due``, ``_token_revision_now``): a token saved since
    goes with the seat (``replaced``). A tenant
    whose Valkey sleeps is never woken for this (its seats were released
    with it) and is read on a later pass; so is one whose working set
    cannot be read, and a seat whose lock is held.
    """
    from motet.core.bundles.mcp_installs import installed_mcp_service
    from motet.core.distributed.redis_manager import get_sync_redis_client
    from motet.core.distributed.seats.registry import STATE_HIBERNATED, STATE_RUNNING, get_seat_registry
    from motet.core.distributed.seats.roles import mcp_server_keeps_memory
    from motet.core.distributed.seats.tenant import release_mcp_server_seat
    from motet.core.distributed.tenant_valkey_sleep import sleep_enabled, valkey_asleep

    now = time.time() if now is None else float(now)
    report: Dict[str, Any] = {"ended": [], "reasons": {}, "errors": {}}
    records = [r for r in get_seat_registry().list(role=MCP_SERVER_ROLE)
               if r.tenant_id and r.state in (STATE_RUNNING, STATE_HIBERNATED)]
    if not records:
        return report
    client = get_sync_redis_client("mcp_link_seat_sweep")
    entry_reads = 0
    for record in records:
        try:
            if sleep_enabled() and valkey_asleep(record.tenant_id):
                continue  # never woken for this: its seats were released with it, and a later pass reads it awake
            entry = installed_mcp_service(record.tenant_id, record.service_id)
            facts = _link_seat_facts(record, entry, client)
        except Exception as exc:  # the tenant's working set cannot be read: the next pass
            report["errors"][record.seat_id] = f"unread: {type(exc).__name__}: {exc}"[:200]
            continue
        verdict = stream_link_seat_verdict(record, now=now, entry=entry, **facts)
        if verdict in ("", "idle") and entry_reads < ENTRY_CHECKS_PER_PASS and _entry_check_due(record, now):
            # Nothing else discards it and its check is due: one read of its person's entry, for a token
            # replaced since its server was started.
            entry_reads += 1
            current = _token_revision_now(record, entry, client)
            if current:
                verdict = stream_link_seat_verdict(record, now=now, entry=entry, **facts, current_revision=current)
            if current is not None and verdict != "replaced":
                _mark_entry_checked(record.seat_id, now)  # a seat that goes needs no time; an unread row is read again
        if not verdict:
            continue
        try:
            if verdict == "idle":
                answer = release_mcp_server_seat(seat_id=record.seat_id, tenant_id=record.tenant_id,
                                                 keep_memory=mcp_server_keeps_memory(record),
                                                 generation=record.generation)
            else:
                answer = discard_mcp_server_seat(seat_id=record.seat_id, tenant_id=record.tenant_id, wait_seconds=0.0)
        except RuntimeError as exc:  # its lock is held: an ensure or a release is under way
            report["errors"][record.seat_id] = f"busy: {exc}"
            continue
        if answer.get("success"):
            report["ended"].append(record.seat_id)
            report["reasons"][record.seat_id] = verdict
        else:
            report["errors"][record.seat_id] = str(answer.get("error") or answer.get("note") or "not ended")
    if report["ended"] or report["errors"]:
        logger.info("mcp_link_seats_swept", ended=report["reasons"], errors=report["errors"])
    return report


# A fresh workspace older than this has outlived its call (the tool command's
# own limit is 300 s): its worker died or its discard failed.
FRESH_WORKSPACE_GRACE_S = 900


def workspace_retires_at(record: Any, *, ttl: int, now: float) -> Optional[float]:
    """When the idle pass discards this workspace if nothing uses it; None while it lives on (running, or a TTL of 0).

    A fresh workspace goes ``FRESH_WORKSPACE_GRACE_S`` after it started; a
    kept one ``ttl`` after its release. A running kept workspace is released when
    its tenant is idle and only then starts its TTL. A person's own
    workspace answers None here: its record's ``retires_at`` is its time.
    """
    from motet.core.distributed.seats.registry import is_released

    if is_fresh_workspace(record):
        return float(record.created_at or now) + FRESH_WORKSPACE_GRACE_S
    if own_workspace_id(record):  # its own record's unused days decide (``retire_own_workspaces``)
        return None
    if ttl > 0 and is_released(record.state):
        return float(record.updated_at or record.created_at or now) + ttl
    return None


def _prune_usage(records: List[Any], *, errors: Dict[str, str]) -> None:
    """Drop the usage reports of workspaces with no record left in each tenant that has workspaces."""
    from motet.core.distributed.seats.workspace_usage import forget_usage, read_usage

    known: Dict[str, Set[str]] = {}
    for record in records:
        known.setdefault(record.tenant_id, set()).add(record.seat_id)
    for tid, seat_ids in sorted(known.items()):
        if not tid:
            continue
        try:
            forget_usage(tid, [seat_id for seat_id in read_usage(tid) if seat_id not in seat_ids])
        except Exception as exc:  # a stale report is harmless until the next pass
            logger.warning("workspace_usage_prune_failed", tenant_id=tid, error=str(exc))
            errors[f"usage:{tid}"] = str(exc)


def retire_idle_workspaces(*, now: Optional[float] = None, records: Optional[List[Any]] = None) -> Dict[str, Any]:
    """Discard the workspace seats past their life: the seat stops, its snapshot and volume go from the host, the record is retired.

    A kept workspace's life ends ``MOTET_WORKSPACE_RETIRE_TTL_S`` after it
    hibernated (0 keeps them); a fresh one's ``FRESH_WORKSPACE_GRACE_S``
    after it started, whatever its state, since its call discards it and
    one still here was left behind. A workspace of a deleted conversation
    (a tombstone) has no life left, whatever its state: its delete's
    discard failed. A person's own workspace's seat goes once its record
    is gone (``retire_own_workspaces`` deletes the ones past their unused
    days first). No new sweep: this rides the idle pass. A seat whose
    lock is held (an ensure waking it) is the next pass's. ``records`` is
    the workspace seat records when the caller has read them (the sweep
    reads them once for this and its sleeping tenants).
    """
    from motet.core.distributed.seats.registry import get_seat_registry

    ttl = workspace_retire_ttl_seconds()
    now = time.time() if now is None else float(now)
    report: Dict[str, Any] = {"retired": [], "errors": {}, "ttl": ttl, "own_retired": []}
    from motet.core.distributed.tenant_valkey_sleep import asleep_tenants

    if records is None:
        records = get_seat_registry().list(role=WORKSPACE_ROLE)
    # A tenant whose Valkey sleeps has its tombstones, own workspaces and usage there: they wait for its wake.
    # Its workspaces past their life still go (that needs only the seat record).
    asleep = asleep_tenants()
    tenants = ({r.tenant_id for r in records if r.tenant_id} | _domain_tenants(report["errors"])) - asleep
    deleted = _deleted_conversations(tenants, now=now, errors=report["errors"])
    own = retire_own_workspaces(tenants, deleted, now=now, report=report)

    def _expired(record: Any) -> bool:
        if str((record.fields or {}).get("conversation_id") or "") in deleted.get(record.tenant_id, ()):
            return True
        workspace_id = own_workspace_id(record)
        if workspace_id:  # its record is gone (deleted, or retired above) or unreadable this pass
            return record.tenant_id in own and workspace_id not in own[record.tenant_id]
        retires = workspace_retires_at(record, ttl=ttl, now=now)
        return retires is not None and now >= retires

    _prune_usage([r for r in records if r.tenant_id not in asleep], errors=report["errors"])
    for record in records:
        if not _expired(record):
            continue
        try:
            answer = discard_workspace_seat(seat_id=record.seat_id, tenant_id=record.tenant_id,
                                            generation=record.generation, wait_seconds=0.0)
        except RuntimeError as exc:
            report["errors"][record.seat_id] = f"busy: {exc}"
            continue
        if not answer.get("success"):
            report["errors"][record.seat_id] = str(answer.get("error") or "discard failed")
            continue
        if answer.get("note") != "superseded_by_a_newer_ensure":
            report["retired"].append(record.seat_id)
    if report["retired"] or report["errors"]:
        logger.info("workspace_seats_retired", retired=report["retired"], errors=report["errors"])
    return report


def retire_own_workspaces(
    tenants: Set[str], deleted: Dict[str, Set[str]], *, now: float, report: Dict[str, Any],
) -> Dict[str, Set[str]]:
    """Delete the people's own workspaces past their unused days; each tenant's workspace ids still kept.

    Their seats go in the same pass: a seat whose own record is gone is
    discarded (``retire_idle_workspaces``). Attachments of deleted
    conversations, and to records that are gone, are dropped. A tenant
    whose records cannot be read is reported and left out, so none of its
    seats is discarded for it.
    """
    from motet.core.distributed.seats import own_workspaces
    from motet.core.distributed.seats.workspace_usage import read_usage

    kept: Dict[str, Set[str]] = {}
    for tid in sorted(tenants):
        try:
            current = own_workspaces.all_workspaces(tid)
            usage = read_usage(tid) if current else {}
            seats = {wid: own_workspaces.seat_id(tid, wid) for wid in current}
            last_calls = {wid: usage[seat].at for wid, seat in seats.items() if seat in usage}
            for ws in own_workspaces.expired(tid, last_calls=last_calls, now=now):
                own_workspaces.delete(tid, ws.id)
                current.pop(ws.id, None)
                report["own_retired"].append(ws.id)
                logger.info("own_workspace_retired", tenant_id=tid, workspace_id=ws.id,
                            retire_after_days=ws.retire_after_days, last_used_at=ws.last_used_at(last_calls.get(ws.id)))
            stale = [cid for cid, wid in own_workspaces.attachments(tid).items()
                     if wid not in current or cid in deleted.get(tid, ())]
            own_workspaces.detach(tid, stale)
        except Exception as exc:  # its seats stay; the next pass reads it again
            logger.error("own_workspaces_unreadable", tenant_id=tid, error=str(exc), exc_info=True)
            report["errors"][f"own:{tid}"] = str(exc)
            continue
        kept[tid] = set(current)
    return kept


def _domain_tenants(errors: Dict[str, str]) -> Set[str]:
    """Every provisioned tenant, so one whose own workspaces have no seat yet is still looked at."""
    from motet.core.tenancy.tenant_domains import TenantDomainRegistry

    try:
        return {d.tenant_id for d in TenantDomainRegistry().list_domains() if d.tenant_id not in _NEVER_SWEPT}
    except Exception as exc:  # the tenants with workspace seats are still looked at
        logger.warning("workspace_pass_domains_unreadable", error=str(exc))
        errors["domains"] = str(exc)
        return set()


def _deleted_conversations(tenant_ids: Set[str], *, now: float, errors: Dict[str, str]) -> Dict[str, Set[str]]:
    """Each tenant's deleted conversations (their tombstones); a tenant whose set is unreadable is reported and skipped."""
    from motet.core.distributed.seats.workspace_tombstones import deleted_conversations

    found: Dict[str, Set[str]] = {}
    for tid in sorted(t for t in tenant_ids if t):
        try:
            found[tid] = deleted_conversations(tid, now=now)
        except Exception as exc:  # the TTL and fresh rules still run; the next pass reads it again
            logger.error("workspace_tombstones_unreadable", tenant_id=tid, error=str(exc), exc_info=True)
            errors[f"tombstones:{tid}"] = str(exc)
    return found


def _released_entry(tid: str, outcome: Dict[str, Any]) -> Dict[str, Any]:
    """The sweep report's line for one released tenant."""
    return {
        "tenant_id": tid,
        "hibernated": outcome["workers"].get("hibernated"),
        "discarded": outcome["workers"].get("discarded") or [],
        "unlisted": outcome["workers"].get("unlisted") or [],
        "mcp_servers_released": outcome.get("mcp_servers", {}).get("released") or [],
        "workspaces_released": outcome.get("workspaces", {}).get("released") or [],
        "workspaces_kept_awake": outcome.get("workspaces", {}).get("kept_awake") or [],
        **{f"{spec.report_key}_released": outcome.get(spec.report_key, {}).get("released") or []
           for spec in SIDE_RELEASE_ROLES},
        "timings": outcome.get("timings") or {},
    }


def sweep_idle_tenants(*, now: Optional[float] = None) -> Dict[str, Any]:
    """One pass of the idle policy over every provisioned tenant domain (a sweep: it wakes no tenant Valkey)."""
    from motet.core.distributed.tenant_valkey_sleep import sweeping

    with sweeping():
        return _sweep_idle_tenants(now=now)


def _sweep_idle_tenants(*, now: Optional[float] = None) -> Dict[str, Any]:
    from motet.core.distributed.seats.registry import get_seat_registry
    from motet.core.distributed.tenant_valkey_sleep import maybe_sleep, sleep_enabled, valkey_asleep
    from motet.core.tenancy.tenant_domains import TenantDomainRegistry, effective_idle_ttl_seconds

    now = time.time() if now is None else float(now)
    registry = get_seat_registry()
    running = _running_seat_ids()  # one host round trip per sweep
    report: Dict[str, Any] = {"status": "success", "checked": 0, "released": [], "idle": {}, "skipped": {}}
    visited: Set[str] = set()

    for domain in TenantDomainRegistry().list_domains():
        tid = domain.tenant_id
        visited.add(normalize_tenant_id(tid))
        if tid in _NEVER_SWEPT:
            continue
        report["checked"] += 1
        # Leases first, whatever the TTL: an always-warm tenant's seats
        # still reach their lease's hard cap, and a seat whose lease died
        # takes commands it can never answer (its result cannot be sealed).
        due = registry.lease_renewal_due(tid, now=now)
        if due["dead"] or due["expiring"]:
            kind = "dead" if due["dead"] else "expiring"
            try:
                outcome = release_tenant(tid, reason=f"seat lease {kind}: {', '.join(due[kind])}", require_idle=kind == "expiring")
            except RuntimeError as exc:
                report["skipped"][tid] = f"lease renewal: {exc}"
                continue
            except Exception as exc:
                logger.error("tenant_lease_renewal_failed", tenant_id=tid, seats=due[kind], error=str(exc), exc_info=True)
                report["skipped"][tid] = f"lease renewal failed: {exc}"
                continue
            report["released"].append({**_released_entry(tid, outcome), "lease": kind})
            continue
        ttl = effective_idle_ttl_seconds(domain)
        # A tenant never released by idleness ("never") still has its Valkey
        # considered for sleep once nothing of it runs: its seats can be down
        # for another reason (released by hand or by a deploy, never started).
        never = "never; " if ttl is None else ""
        if ttl is None and not sleep_enabled():
            registry.clear_idle(tid)
            report["skipped"][tid] = "never"
            continue
        if sleep_enabled() and valkey_asleep(tid, registry):
            # Listed although its Valkey sleeps (it fell asleep after the listing read the asleep set): the
            # platform's records alone, as for the sleeping tenants the listing leaves out (below).
            _sweep_asleep_tenant(tid, _running_workspace_ids(tid, registry), registry, now, report, domain=domain)
            continue
        # A kept-awake workspace whose last call reported no program running ends its keep-awake here (its
        # Valkey is awake: the reports are there); it is then released as any other.
        try:
            ended = _end_finished_keep_awakes(tid, registry, now)
        except Exception as exc:
            logger.warning("keep_awake_sweep_failed", tenant_id=tid, error=str(exc), error_type=type(exc).__name__)
            ended = []
        if ended:
            report.setdefault("keep_awake_ended", []).extend(ended)
        try:
            activity = tenant_activity(tid, running=running, registry=registry, now=now)
        except Exception as exc:
            logger.warning("tenant_idle_activity_failed", tenant_id=tid, error=str(exc))
            report["skipped"][tid] = f"{never}activity: {exc}"
            continue
        if not activity["seats"] and not activity["unlisted"] and not activity.get("workspaces"):
            registry.clear_idle(tid)
            if activity.get("kept_awake"):
                never += f"workspaces kept awake: {', '.join(activity['kept_awake'])}; "
            report["skipped"][tid] = f"{never}nothing running"
            if sleep_enabled() and domain.valkey_keep_awake:
                report["skipped"][tid] = f"{never}nothing running; its Valkey: kept awake by its plan"
            elif sleep_enabled():
                try:
                    slept = maybe_sleep(tid, registry=registry)
                except Exception as exc:
                    logger.error("tenant_valkey_sleep_check_failed", tenant_id=tid, error=str(exc), exc_info=True)
                    slept = f"failed: {exc}"
                if slept == "asleep":
                    report.setdefault("valkeys_asleep", []).append(tid)
                report["skipped"][tid] = f"{never}nothing running; its Valkey: {slept}"
            continue
        if ttl is None:
            # Something of it runs: a never-release tenant is not released by idleness.
            registry.clear_idle(tid)
            report["skipped"][tid] = "never"
            continue
        if activity.get("static"):
            # Compose workers keep the tenant warm and call its MCP servers; a
            # release could stop nothing but the seats under them.
            registry.clear_idle(tid)
            report["skipped"][tid] = f"Compose workers serve it: {', '.join(activity['static'])}"
            continue
        if activity["active_commands"] > 0:
            registry.clear_idle(tid)
            report["skipped"][tid] = f"busy: {activity['active_commands']} in flight"
            continue
        held = registry.holds(tid)
        if held:
            registry.clear_idle(tid)
            report["skipped"][tid] = f"held: {', '.join(held)}"
            continue
        since = registry.mark_idle(tid, now)
        idle_for = quiet_for(since, float(activity.get("last_command_at") or 0), now)
        if idle_for < ttl:
            report["idle"][tid] = round(idle_for)
            continue
        try:
            outcome = release_tenant(tid, reason=f"idle {round(idle_for)}s >= ttl {ttl}s", require_idle=True)
        except RuntimeError as exc:
            report["skipped"][tid] = f"release: {exc}"
            continue
        except Exception as exc:
            logger.error("tenant_idle_release_failed", tenant_id=tid, error=str(exc), exc_info=True)
            report["skipped"][tid] = f"release failed: {exc}"
            continue
        report["released"].append({**_released_entry(tid, outcome), "idle_for": round(idle_for), "ttl": ttl})
    # The listing leaves out the tenants whose Valkey sleeps. The pass's one scan of the workspace seat records
    # (the retire pass's) finds those with a workspace still running: a keep-awake that reached its end there is
    # ended, and a workspace no one keeps awake is released after the TTL.
    try:
        workspace_records: Optional[List[Any]] = list(registry.list(role=WORKSPACE_ROLE))
    except Exception as exc:  # the retire pass and the sleeping tenants wait for the next sweep
        logger.warning("workspace_records_unreadable", error=str(exc), error_type=type(exc).__name__)
        workspace_records = None
    report["workspaces_retired"] = []
    if workspace_records is not None:
        try:
            report["workspaces_retired"] = retire_idle_workspaces(now=now, records=workspace_records)["retired"]
        except Exception as exc:  # one pass failing leaves the others and the next sweep
            logger.warning("workspace_retire_failed", error=str(exc))
        retired = set(report["workspaces_retired"])
        _sweep_asleep_tenants([r for r in workspace_records if r.seat_id not in retired], visited, registry, now,
                              report)
    released_passes = (
        ("workspace_memory_dropped", "workspace_memory_drop_failed",
         lambda: drop_memory_files(now=now)["dropped"]),
        ("mcp_server_seats_retired", "mcp_server_seat_retire_failed",
         lambda: retire_idle_mcp_server_seats(now=now)["retired"]),
        ("mcp_link_seats_ended", "mcp_link_seat_sweep_failed",
         lambda: sweep_stream_link_seats(now=now)["ended"]),
    )
    for key, failed, run in released_passes:
        try:
            report[key] = run()
        except Exception as exc:  # one pass failing leaves the other and the next sweep
            logger.warning(failed, error=str(exc))
            report[key] = []
    return report


__all__ = [
    "SeatsNotReleased", "drop_memory_files", "mcp_server_snapshot_ttl_seconds", "memory_ttl_seconds",
    "release_and_run", "release_errors", "release_seat", "release_tenant",
    "retire_idle_mcp_server_seats", "retire_idle_workspaces",
    "retire_own_workspaces", "SeatUnknown", "sleep_tenant", "sleep_tenant_valkey", "sweep_idle_tenants", "tenant_activity",
    "workspace_retire_ttl_seconds",
]
