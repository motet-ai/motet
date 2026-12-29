"""
Motet - Tenant Valkey sleep: when a quiet tenant's Valkey sleeps, and how it wakes

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-28

Description:
    With sleep on (``MOTET_TENANT_VALKEY_SLEEP``), a tenant's own Valkey
    sleeps once the tenant is quiet (its seat is released: ``hibernated``
    on Firecracker, ``stopped`` on Docker), and its host's gateway is its
    front while it sleeps (``valkey_gateway.front``).

    **Sleep** (``maybe_sleep``, from the platform's idle sweep, for a tenant
    with no seat running): the tenant's Valkey is mapped and running, the
    tenant has no hold, the gateway's activity key for it
    (``motet:tenant_valkey_front:{T}``) has expired (nothing used the
    Valkey for the sleep grace), the streams the platform drains from it
    are empty, its event stream is empty and its event handlers hold no
    work (a batch queued for its window, in flight, a retry not yet due,
    one held while its seat wakes): the platform's handler pass skips a
    sleeping tenant, so that work would wait for its next wake. No seat of
    the tenant is starting either: a start is the work its Valkey woke for,
    and until the seat is ready and reaches the gateway nothing else shows
    it. Then it is put to sleep; a gateway whose clients still use it
    answers busy, and it stays up for the next sweep.

    **Wake** (``serve_wake_requests``, a thread on every platform worker):
    a gateway holding commands for a sleeping tenant pushes the tenant onto
    ``motet:tenant_valkey_wakes``; one platform worker pops it and starts
    the tenant's Valkey again (``provision_tenant_valkey`` at its class),
    which restores its memory and tells the gateway it serves. A wake
    counts as a use (``mark_in_use`` writes the activity key before the
    start), so the Valkey stays up for the sleep grace while the work that
    asked for it arrives.

    **Who wakes a Valkey: only that tenant's own work.** ``tenant_valkey_url``
    logs in as ``fleet:<T>`` (a login that wakes) only when the context is
    ``T``'s work (``waking(T)``, ``wakes_for``), and as ``fleet-nowake:<T>``
    otherwise, which a sleeping Valkey answers ``ASLEEP`` (``is_asleep_error``)
    and whose reads never count as use. Each piece of tenant work names its
    tenant: an API request (its principal's tenant and, for a platform
    admin's change, the tenant its path or query names), a command (its
    envelope's tenant; the platform's own commands wake no one), a
    schedule's fire, a preview relay request (the preview's tenant), a
    device's connection, a migration of that tenant. So a pass over other
    tenants wakes none of them whatever runs it, and a waking connection
    pool is used only inside its tenant's work (``usable_here``: the
    commands sent to every instance leave the others alone).
    Platform work that must reach a sleeping tenant on purpose says so and
    names why: ``wake_if_asleep``, ``wake_asleep`` or ``held_awake`` under
    ``wake_cause``.

    **Every wake is logged with its cause** (``wake_cause``; the wake log
    ``motet:tenant_valkey_wake_log``, ``wakes_since``): ``wake_request`` (a
    gateway held a waking login, or a seat start asked), ``base_check``,
    ``bundle_rebuild``, ``operator_mcp``, ``migration_catch_up``,
    ``schedule`` and the rest.
    ``finish-deploy`` reads it to name any tenant asleep when the deploy
    began that something other than ``DEPLOY_WAKE_CAUSES`` woke
    (``deploy_window``).

Dependencies:
    - contextvars (stdlib): the sweep marker and the wake cause
    - motet.core.distributed.tenant_valkeys: the map, the URL, provisioning
    - motet.core.distributed.seats: the Valkey seat's record and its sleep
    - motet.core.workers.concurrency_primitives: the wake listener's thread and pool

Usage:
    from motet.core.distributed.tenant_valkey_sleep import maybe_sleep, sweeping, waking

    with waking("acme"):
        ...  # acme's work: its Valkey wakes if it sleeps; every other tenant's stays asleep
    with sweeping():
        ...  # every tenant's Valkey reached here is reached without waking it
    maybe_sleep("acme")   # "asleep", or why not

Notes:
    - Four records of a Valkey's sleep, each with one job: the seat record's
      state (released: ``hibernated`` or ``stopped``) is the truth (``valkey_asleep``); the asleep set
      ``motet:tenant_valkey_asleep`` is its copy for passes over every tenant
      (a sleep adds the tenant before it goes to sleep and takes it out when the
      sleep does not happen, every provisioning takes it out, and
      ``reconcile_asleep_hint`` rebuilds it from the records every 15 s);
      while a sleep is in flight its falling-asleep key
      (``motet:tenant_valkey_parking:{T}``, ``falling_asleep``) tells the rebuild
      that the set leads the record on purpose, so the rebuild keeps that
      mark, and the rebuild writes only if no record, mark or falling-asleep key it
      read changed meanwhile (``WATCH``), so a wake between its read and its
      write is not undone;
      the gateway's hand-off file is the host's view, which the gateway
      acts on (hold and ask for a wake, or serve); and the activity key is
      use, not state (a waking session at the gateway renews it, and a
      wake writes it). Inside a
      sweep, ``tenant_projection.for_each_tenant`` passes over the tenants
      in the set, so a pass over every tenant reaches none that sleeps; one
      that reaches a sleeping Valkey anyway (the set was a pass behind) is
      answered ``ASLEEP`` and wakes nothing. A pass with its own list of
      tenants drops the sleeping ones with ``awake_only`` and treats an
      ``ASLEEP`` answer as a skip with ``skipped_tenant``, never as a
      failure. Tenant work that records sleeping tenants instead of waking
      them (a stored-data migration run) names them with ``leaving_asleep``,
      and ``for_each_tenant`` leaves them out as it does in a sweep.
    - A workspace a person keeps awake (``seats.keep_awake``) is not a seat
      that keeps the Valkey up: it needs nothing of it, so a tenant whose
      only running seat is one sleeps as one with none (``_other_seats``).
    - A tenant whose domain sets ``valkey_keep_awake`` (``operator``, by
      its seed) is never put to sleep: the idle sweep does not ask.
    - A wake goes through ``tenant_valkeys.provision_tenant_valkey``, whose
      fence discards a copy older than the Valkey's last start.
    - A tenant seat's start asks for its Valkey's wake first
      (``request_wake_if_asleep``), so the two wake side by side.
    - A wake is idempotent: a second request for a Valkey that already
      serves finds it running. A worker drops a request for a tenant whose
      wake it is already running, and one whose wake another platform
      worker has claimed (``motet:tenant_valkey_waking:{T}``, held for the
      wake and at most 10 s past its start): a seat start and its gateway
      both ask, a few milliseconds apart, and the wake runs once.
    - Each platform worker wakes ``MOTET_TENANT_VALKEY_WAKE_THREADS`` Valkeys
      at once (``wake_threads``, 8 by default, at most 64); requests past
      that queue for a thread. ``tenant_valkey_wake_taken`` logs how many a
      worker has under way against that count.
    - ``asleep_strict`` reads both the asleep set and the Valkey seats'
      records and counts a tenant either names as asleep: for work that
      must not wake a sleeping tenant by mistake (the deploy's stored-data
      migration run), where a set a pass behind would wake one.
    - The sleep grace is ``MOTET_TENANT_VALKEY_SLEEP_GRACE_SECONDS`` (300 s by
      default), the same setting the gateway reads for its activity key.
      ``sleep_now`` skips it, for platform upkeep that woke a sleeping
      tenant and puts it back at once (the stored-data migration catch-up,
      ``data_migrations.catch_up``) and for an operator's release of the
      Valkey (``tenant_idle.sleep_tenant_valkey``); its other checks hold.
"""

from __future__ import annotations

import contextvars
import time
from contextlib import contextmanager
from typing import Any, Dict, Iterable, Iterator, List, Optional, Set

import structlog

from motet.core.distributed.tenant_keys import normalize_tenant_id
from motet.core.utils.env import env_flag, env_float, env_int

logger = structlog.get_logger(__name__)

ENV_SLEEP = "MOTET_TENANT_VALKEY_SLEEP"
# How long nothing must use a tenant's Valkey before it may sleep; the gateway's activity key lives this long.
ENV_SLEEP_GRACE = "MOTET_TENANT_VALKEY_SLEEP_GRACE_SECONDS"
WAKES_KEY = "motet:tenant_valkey_wakes"
# The tenants whose Valkey sleeps (a hint for passes over every tenant; the seat record is the truth).
ASLEEP_KEY = "motet:tenant_valkey_asleep"
# A sleep in flight: the asleep set names the tenant before its record says released, and the rebuild keeps it.
FALLING_ASLEEP_PREFIX = "motet:tenant_valkey_parking:"  # its stored name, read by every build
# Longer than a sleep can take: it runs under its Valkey seat's lock, waited for at most 60 s and held at most
# 180 s (``seats.tenant.sleep_tenant_valkey_seat``). A process that dies mid-sleep leaves the key to expire.
FALLING_ASLEEP_TTL_SECONDS = 240
# Writes the rebuild tries before it leaves the set to its next pass (each try aborted by a sleep or wake).
_RECONCILE_TRIES = 3
_ASLEEP_CACHE_SECONDS = 1.0
ACTIVITY_PREFIX = "motet:tenant_valkey_front:"
FENCE_PREFIX = "motet:tenant_valkey_fence:"
# Seconds a wake listener blocks on the request list before it looks at its stop flag.
_POP_SECONDS = 2
# How many Valkey wakes one platform worker runs at once. A wake is mostly a wait on the tenant's host (about half a
# second to restore the Valkey), so the threads are idle while it runs; wakes past the count queue for a thread.
ENV_WAKE_THREADS = "MOTET_TENANT_VALKEY_WAKE_THREADS"
DEFAULT_WAKE_THREADS = 8
MAX_WAKE_THREADS = 64
# One platform worker's claim on a tenant's wake: another worker that pops a request for the same tenant drops it.
WAKING_PREFIX = "motet:tenant_valkey_waking:"
# Longer than a wake and its wait for a thread usually take, and shorter than a gateway holds a waiter (30 s): a
# worker that dies with a claim blocks that tenant's wake for this long, then the gateway's next request is taken.
WAKING_CLAIM_SECONDS = 10
# Every wake, with its cause: a stream on the platform, capped (about a day of wakes on a busy stack).
WAKE_LOG_KEY = "motet:tenant_valkey_wake_log"
WAKE_LOG_MAXLEN = 5000
# The wakes a deploy makes on purpose: the installed-bundles check, the installed-bundles rebuild and the operator MCP
# publish (each holds, wakes, does its work and puts back to sleep: ``held_awake``) and the stored-data migration
# catch-up pass (wakes, migrates, re-sleeps). Any other wake of a tenant asleep when the deploy began is named by
# finish-deploy.
DEPLOY_WAKE_CAUSES = frozenset({"base_check", "bundle_rebuild", "migration_catch_up", "operator_mcp"})

# The tenants whose work this context is: a fleet login to one of them wakes its sleeping Valkey; to any other
# tenant it does not. Empty (the default): no tenant's work, so no login wakes.
_WAKES: contextvars.ContextVar[frozenset] = contextvars.ContextVar("tenant_valkey_wakes", default=frozenset())
# Tenants a piece of tenant work has chosen to leave asleep (a migration run records them as pending instead).
_LEFT_ASLEEP: contextvars.ContextVar[frozenset] = contextvars.ContextVar("tenant_valkey_left_asleep",
                                                                         default=frozenset())
# Why a wake made in this context happens (the wake log); "unnamed" when no caller said.
_CAUSE: contextvars.ContextVar[str] = contextvars.ContextVar("tenant_valkey_wake_cause", default="unnamed")


def sleep_enabled() -> bool:
    """Whether quiet tenants' Valkeys sleep (``MOTET_TENANT_VALKEY_SLEEP``)."""
    return env_flag(ENV_SLEEP, False)


@contextmanager
def waking(*tenant_ids: Optional[str]) -> Iterator[None]:
    """The work of ``tenant_ids``: fleet logins to their Valkeys wake them (and count as their use); no other's do.

    It replaces the enclosing scope rather than adding to it: work for one
    tenant started inside another's wakes only its own. ``waking()`` with no
    tenant (the platform's own work) wakes no one. Blank ids are ignored.
    """
    token = _WAKES.set(frozenset(normalize_tenant_id(t) for t in tenant_ids if t and normalize_tenant_id(t)))
    try:
        yield
    finally:
        _WAKES.reset(token)


@contextmanager
def sweeping() -> Iterator[None]:
    """A read across tenants, even inside tenant work: no login wakes, a sleeping Valkey answers ``ASLEEP``."""
    token = _WAKES.set(frozenset())
    try:
        yield
    finally:
        _WAKES.reset(token)


def enter_waking(*tenant_ids: Optional[str]) -> contextvars.Token:
    """``waking(*tenant_ids)`` for code that cannot use a ``with`` block; ``exit_waking`` the token it returns."""
    return _WAKES.set(frozenset(normalize_tenant_id(t) for t in tenant_ids if t and normalize_tenant_id(t)))


def exit_waking(token: contextvars.Token) -> None:
    _WAKES.reset(token)


def command_tenants(command: Any) -> List[str]:
    """The tenants a platform command acts for, by its data: ``tenant_id``, ``tenant_ids``, ``targeting.tenant_ids``,
    and ``publisher`` where the data says the command works in that registry (``works_in_publisher``).

    The platform's own commands run under the platform tenant and name the
    tenants they act on in their data (ensure acme's seat, propagate a
    bundle to acme): that is those tenants' work. A publish is its
    publisher's work too, whoever it installs for: it reads and writes that
    registry's claims. An install only names the publisher it takes a
    version from, which stays asleep (the registry's record answers). A
    command that names no tenant (a shared publish) wakes no one.
    """
    data = getattr(command, "data", None)

    def _get(obj: Any, name: str) -> Any:
        return obj.get(name) if isinstance(obj, dict) else getattr(obj, name, None)

    found: List[str] = []
    publisher = _get(data, "publisher") if getattr(data, "works_in_publisher", False) is True else None
    for value in (_get(data, "tenant_id"), publisher, *(_get(data, "tenant_ids") or ()),
                  *(_get(_get(data, "targeting"), "tenant_ids") or ())):
        tid = normalize_tenant_id(str(value)) if isinstance(value, str) else ""
        if tid and tid not in found:
            found.append(tid)
    return found


def waking_scope() -> frozenset:
    """The tenants whose work this context is (``waking``): the only ones a fleet login here wakes."""
    return _WAKES.get()


def wakes_for(tenant_id: str) -> bool:
    """Whether a fleet login to ``tenant_id``'s Valkey made here wakes it: this is that tenant's work."""
    return normalize_tenant_id(tenant_id) in _WAKES.get()


def asleep_not_woken() -> frozenset:
    """The tenants in the asleep set this work does not wake: the ones a pass over tenants leaves out.

    A tenant whose work this is (``waking``) is not among them; its
    login wakes it. Empty with sleep off or when the set cannot be read
    (``asleep_tenants``): a pass that must not wake a tenant the set missed
    reaches tenants with logins that do not wake (any but its own).
    """
    asleep = asleep_tenants()
    return frozenset(asleep - _WAKES.get()) if asleep else asleep


def passed_over() -> frozenset:
    """The tenants a read made here leaves out: asleep and not this work's to wake, or left asleep by it.

    What a pass over tenants and a listing of one tenant's keys both skip
    (``asleep_not_woken``, ``leaving_asleep``): the tenant runs no worker
    and the read would only be told its Valkey sleeps.
    """
    return left_asleep() | asleep_not_woken()


@contextmanager
def wake_cause(cause: str) -> Iterator[None]:
    """Name why the wakes made in the block happen (``wake``'s entry in the wake log)."""
    token = _CAUSE.set(str(cause or "unnamed"))
    try:
        yield
    finally:
        _CAUSE.reset(token)


def current_wake_cause() -> str:
    return _CAUSE.get()


@contextmanager
def leaving_asleep(tenant_ids: Iterable[str]) -> Iterator[None]:
    """Tenant work that passes over ``tenant_ids`` (sleeping Valkeys it records rather than wakes) for its span.

    ``tenant_projection.for_each_tenant``, and so every scan across tenants,
    leaves them out; the work's own logins still wake any other tenant.
    Threads the work starts do not inherit it.
    """
    token = _LEFT_ASLEEP.set(frozenset(_LEFT_ASLEEP.get()) | {normalize_tenant_id(t) for t in tenant_ids})
    try:
        yield
    finally:
        _LEFT_ASLEEP.reset(token)


def left_asleep() -> frozenset:
    """The tenants the current work leaves asleep (``leaving_asleep``)."""
    return _LEFT_ASLEEP.get()


def in_sweep() -> bool:
    """Whether this is no tenant's work: no fleet login made here wakes any tenant Valkey."""
    return not _WAKES.get()


# How redis-py prefixes a pipeline command's error (``Command # 2 (SET k v) of pipeline caused error: ...``).
_PIPELINE_ERROR = "of pipeline caused error: "


def is_asleep_error(exc: BaseException) -> bool:
    """Whether ``exc`` is a gateway's answer that the tenant's Valkey sleeps (a pipeline's annotated one too)."""
    text = str(exc).lstrip()
    if _PIPELINE_ERROR in text:
        text = text.split(_PIPELINE_ERROR, 1)[1].lstrip()
    return text.startswith("ASLEEP")


def waking_login_tenant(url: str) -> str:
    """The tenant ``url`` logs in to wake (``fleet:<T>``, ``tenant_valkeys.fleet_url``), or "" for any other login.

    A client on such a URL wakes its tenant whenever it connects, whatever
    context uses it later: only that tenant's work may use it.
    """
    from urllib.parse import unquote, urlsplit

    from motet.core.distributed.tenant_valkeys import FLEET_USER_PREFIX

    try:
        user = unquote(urlsplit(str(url or "")).username or "")
    except ValueError:
        return ""
    return user[len(FLEET_USER_PREFIX):] if user.startswith(FLEET_USER_PREFIX) else ""


def is_waking_login(url: str) -> bool:
    """Whether ``url`` logs in to a tenant Valkey as ``fleet:<T>``, a login that wakes it."""
    return bool(waking_login_tenant(url))


def usable_here(url: str) -> bool:
    """Whether a client on ``url`` may be used in this context: any URL but a waking login of a tenant whose
    work this is not (connecting it would wake that tenant)."""
    tenant = waking_login_tenant(url)
    return not tenant or wakes_for(tenant)


def activity_key(tenant_id: str) -> str:
    return f"{ACTIVITY_PREFIX}{normalize_tenant_id(tenant_id)}"


def sleep_grace_seconds() -> int:
    """The sleep grace (``MOTET_TENANT_VALKEY_SLEEP_GRACE_SECONDS``, 300 s): the gateway reads the same setting."""
    return max(1, int(env_float(ENV_SLEEP_GRACE, 300.0)))


def mark_in_use(tenant_id: str, why: str) -> None:
    """Count a use of ``tenant_id``'s Valkey now, for the sleep grace: the idle sweep leaves it up meanwhile.

    The gateway writes the activity key for what its clients do, on a flush
    every few seconds. A Valkey woken for work that has not reached the
    gateway yet (a seat that is still starting) has no key, and a sweep in
    that gap would put it straight back to sleep under the work that woke
    it. So a wake writes the key itself. Never raises: the wake goes on,
    and the starting-seat check in ``maybe_sleep`` still holds.
    """
    from motet.core.distributed.tenant_valkeys import _platform

    tid = normalize_tenant_id(tenant_id)
    try:
        # The gateway's value: when, then what used it last (for "what keeps this Valkey awake").
        _platform().set(activity_key(tid), f"{int(time.time())} {why}".strip(), ex=sleep_grace_seconds())
    except Exception as exc:
        logger.warning("tenant_valkey_use_mark_failed", tenant_id=tid, why=why, error=str(exc))


def _other_seats(registry: Any, tenant_id: str, states: Iterable[str]) -> List[str]:
    """The seats of ``tenant_id`` in ``states``, its Valkey's own seat and the workspaces its people keep awake left
    out, sorted. A kept-awake workspace needs nothing of its tenant's Valkey (its process, proxy and held values are
    in its guest), so it does not keep the Valkey up."""
    from motet.core.distributed.seats.roles import WORKSPACE_ROLE, valkey_seat_id

    own = valkey_seat_id(tenant_id)
    wanted = set(states)
    found = [r for r in registry.list(tenant_id=tenant_id) if r.seat_id != own and r.state in wanted]
    workspaces = [r.seat_id for r in found if r.role == WORKSPACE_ROLE]
    kept = registry.kept_awake_until(workspaces) if workspaces else {}
    return sorted(r.seat_id for r in found if r.seat_id not in kept)


# How many times ``held_awake`` looks for a tenant that fell asleep around its hold before the block runs.
HELD_AWAKE_LOOKS = 3


def falling_asleep_key(tenant_id: str) -> str:
    """The platform key that says ``tenant_id``'s Valkey sleep is in flight (``falling_asleep``)."""
    return f"{FALLING_ASLEEP_PREFIX}{normalize_tenant_id(tenant_id)}"


@contextmanager
def falling_asleep(tenant_id: str) -> Iterator[None]:
    """Mark ``tenant_id`` asleep before it goes to sleep, with the sleep in flight, for the block that puts it to sleep.

    Marked first: a wake that beats the sleep's answer takes the mark out
    again (``provision_tenant_valkey``). The falling-asleep key keeps
    ``reconcile_asleep_hint`` from taking the mark out while the record
    still says ``running``; it goes when the block ends, after the sleep
    wrote the record (or did not go to sleep), and expires on its own after
    ``FALLING_ASLEEP_TTL_SECONDS``. The caller takes the mark out when the sleep
    does not happen (``mark_awake``).
    """
    from motet.core.distributed.tenant_valkeys import _platform

    tid = normalize_tenant_id(tenant_id)
    client = _platform()
    client.set(falling_asleep_key(tid), "1", ex=FALLING_ASLEEP_TTL_SECONDS)
    client.sadd(ASLEEP_KEY, tid)
    try:
        yield
    finally:
        try:
            client.delete(falling_asleep_key(tid))
        except Exception as exc:  # it expires; until then the rebuild keeps this tenant's mark
            logger.warning("tenant_valkey_falling_asleep_key_not_cleared", tenant_id=tid, error=str(exc),
                           error_type=type(exc).__name__, expires_in_s=FALLING_ASLEEP_TTL_SECONDS)


def fence_key(tenant_id: str) -> str:
    """The platform's count of the tenant Valkey's starts (``tenant_valkeys.advance_fence``)."""
    return f"{FENCE_PREFIX}{normalize_tenant_id(tenant_id)}"


def epoch_key(tenant_id: str) -> str:
    """The same count inside the tenant's own Valkey: the start its data was written after."""
    from motet.core.distributed.tenant_keys import tenant_key

    return tenant_key(normalize_tenant_id(tenant_id), "tenant_valkey:epoch")


def valkey_asleep(tenant_id: str, registry: Any = None) -> bool:
    """Whether the tenant's Valkey seat is released, hibernated or stopped (its record says so: nothing is asked of its host)."""
    from motet.core.distributed.seats.registry import get_seat_registry, is_released
    from motet.core.distributed.seats.roles import valkey_seat_id

    record = (registry or get_seat_registry()).get(valkey_seat_id(normalize_tenant_id(tenant_id)))
    return record is not None and is_released(record.state)


_ASLEEP: Dict[str, Any] = {"at": -1e9, "tenants": frozenset()}


def asleep_now() -> frozenset:
    """The tenants whose Valkey sleeps, read now (no cache); empty when sleep is off. Raises when unreadable.

    For work that records the sleeping tenants instead of reaching them
    (a stored-data migration run): a stale or unread answer would be wrong.
    """
    if not sleep_enabled():
        return frozenset()
    from motet.core.distributed.tenant_valkeys import _platform

    return frozenset(str(t) for t in _platform().smembers(ASLEEP_KEY))


def _released_mapped(client: Any) -> Set[str]:
    """The mapped tenants whose Valkey seat's record says it is released, ``hibernated`` or ``stopped`` (the truth): one SCAN, one MGET."""
    from motet.core.distributed.tenant_valkeys import mapped_tenants

    return _released(client, mapped_tenants(client))


def _record_keys(tenants: Iterable[str]) -> List[str]:
    from motet.core.distributed.seats.registry import record_key
    from motet.core.distributed.seats.roles import valkey_seat_id

    return [record_key(valkey_seat_id(t)) for t in tenants]


def _released(client: Any, tenants: List[str]) -> Set[str]:
    """Those of ``tenants`` whose Valkey seat's record says it is released: one MGET."""
    import json

    from motet.core.distributed.seats.registry import is_released

    raws = client.mget(_record_keys(tenants)) if tenants else []
    truth: Set[str] = set()
    for tid, raw in zip(tenants, raws):
        try:
            if raw and is_released(str(json.loads(raw).get("state") or "")):
                truth.add(tid)
        except ValueError as exc:
            logger.warning("tenant_valkey_seat_record_unreadable", tenant_id=tid, error=str(exc))
    return truth


def asleep_strict() -> frozenset:
    """The tenants whose Valkey sleeps by the asleep set or by their seat's record; empty when sleep is off.

    Fails closed: a tenant either names as asleep counts as asleep (the set
    leads the record while a sleep runs, and can lag it by a reconcile
    pass), and either one unread raises. For work that records sleeping
    tenants rather than waking them (the stack's stored-data migration
    run). A record that cannot be parsed is not counted (logged).
    """
    if not sleep_enabled():
        return frozenset()
    from motet.core.distributed.tenant_valkeys import _platform

    client = _platform()
    hinted = {str(t) for t in client.smembers(ASLEEP_KEY)}
    return frozenset(hinted | _released_mapped(client))


def asleep_tenants(*, now: Optional[float] = None) -> frozenset:
    """The tenants whose Valkey sleeps, read at most every second; empty when sleep is off or it cannot be read."""
    if not sleep_enabled():
        return frozenset()
    now = time.monotonic() if now is None else now
    if now - _ASLEEP["at"] < _ASLEEP_CACHE_SECONDS:
        cached: frozenset = _ASLEEP["tenants"]
        return cached
    try:
        tenants = asleep_now()
    except Exception as exc:
        # A sweep that reaches a sleeping tenant anyway is answered ASLEEP: nothing wakes.
        logger.warning("tenant_valkey_asleep_set_unreadable", error=str(exc))
        tenants = frozenset()
    _ASLEEP.update(at=now, tenants=tenants)
    return tenants


def awake_only(tenant_ids: Iterable[str]) -> List[str]:
    """``tenant_ids`` less those whose own Valkey sleeps: the tenants a pass over tenants does work for.

    The pass is not that tenant's work, so it never wakes one; the first
    pass after the tenant's next wake does its work. A tenant whose work
    this is (``waking``) stays in: its login wakes it.
    """
    asleep = asleep_not_woken()
    tenants = list(tenant_ids)
    return [t for t in tenants if normalize_tenant_id(t) not in asleep] if asleep else tenants


def skipped_tenant(exc: BaseException, *, what: str, tenant_id: str) -> bool:
    """True (logged) when ``exc`` is ``tenant_id``'s Valkey sleeping or not answering: the pass ``what`` goes on without it.

    A tenant can fall asleep after ``awake_only`` read the set; its Valkey
    answers ``ASLEEP`` and stays asleep. One that does not answer (its host
    or its Valkey is down, ``tenant_valkey_reach``) is left out too, unless
    this is its own work: then the failure is its own to report. Neither is
    a failure of the pass. A tenant left out for not answering may still
    run workers, so the pass removes nothing on its account. False for any
    other failure, which the caller reports as one.
    """
    from motet.core.distributed import tenant_valkey_reach

    tid = normalize_tenant_id(tenant_id)
    if is_asleep_error(exc):
        logger.info("tenant_pass_skipped_asleep", what=what, tenant_id=tid)
        return True
    if not tenant_valkey_reach.unreachable(exc, tid):
        return False
    tenant_valkey_reach.log_skip(what, tid, exc)
    return True


def mark_awake(tenant_id: str) -> None:
    """Take ``tenant_id`` out of the asleep set (its Valkey serves)."""
    from motet.core.distributed.tenant_valkeys import _platform

    _platform().srem(ASLEEP_KEY, normalize_tenant_id(tenant_id))
    _ASLEEP["at"] = -1e9


def reconcile_asleep_hint() -> Dict[str, Any]:
    """Make the asleep set name exactly the tenants whose Valkey seat's record is released.

    The record is the truth (``valkey_asleep``) and the set its copy for
    passes over every tenant. A sleep that stopped between its mark and its
    sleep, a wake that did not take its mark out, or a platform Valkey
    restored from a backup leaves the set wrong; this pass puts it back
    (the platform's catalog pass, ``imf.catalog.project``, every 15 s).

    Two cases are not wrong and are left alone. A tenant whose sleep is in
    flight (its falling-asleep key, ``falling_asleep``) is marked while its record still
    says ``running``: its mark stays (``falling_asleep`` in the answer). And a
    sleep or wake between this pass's read and its write changes a record,
    the set or a falling-asleep key: the write is made under ``WATCH`` of each,
    re-read and computed again after an abort, at most ``_RECONCILE_TRIES``
    times, then left to the next pass (``deferred``). One SCAN of the map
    and one MGET of the Valkey seats' records find the tenants to change;
    only theirs are watched.
    """
    import redis

    from motet.core.distributed.tenant_valkeys import _platform, mapped_tenants

    client = _platform()
    mapped = mapped_tenants(client)
    truth = _released(client, mapped)
    hinted = {str(m) for m in client.smembers(ASLEEP_KEY)}
    candidates = sorted((truth - hinted) | (hinted - truth))
    report: Dict[str, Any] = {"asleep": len(truth), "added": [], "removed": [], "falling_asleep": [], "deferred": []}
    if not candidates:
        return report
    known = set(mapped)
    for _attempt in range(_RECONCILE_TRIES):
        with client.pipeline(transaction=True) as pipe:
            try:
                falling_keys = [falling_asleep_key(t) for t in candidates]
                pipe.watch(ASLEEP_KEY, *_record_keys(candidates), *falling_keys)
                released = _released(pipe, [t for t in candidates if t in known])
                marked = {str(m) for m in pipe.smembers(ASLEEP_KEY)}
                in_flight = {t for t, raw in zip(candidates, pipe.mget(falling_keys)) if raw}
                added = sorted(t for t in candidates if t in released and t not in marked)
                stale = sorted(t for t in candidates if t in marked and t not in released)
                removed = [t for t in stale if t not in in_flight]
                pipe.multi()
                if added:
                    pipe.sadd(ASLEEP_KEY, *added)
                if removed:
                    pipe.srem(ASLEEP_KEY, *removed)
                pipe.execute()
            except redis.WatchError:
                continue
        report.update(added=added, removed=removed, falling_asleep=sorted(set(stale) - set(removed)))
        if added or removed:
            _ASLEEP["at"] = -1e9
            logger.warning("tenant_valkey_asleep_hint_repaired", added=added, removed=removed,
                           falling_asleep=report["falling_asleep"])
        return report
    logger.info("tenant_valkey_asleep_hint_repair_deferred", tenants=candidates, tries=_RECONCILE_TRIES,
                note="a sleep or wake changed them during each try; the next pass repairs them")
    report["deferred"] = candidates
    return report


# Event handler work that waits on time, not on a new event: a batch queued for its window, one in
# flight, a retry not yet due, a batch held while its seat wakes. Each key goes when it empties.
_HANDLER_WORK = ("handlers:queue:*", "handlers:inflight:*", "handlers:retry:*", "handlers:waking:*")


def _undrained(tenant_id: str) -> int:
    """What the platform still has to do from the tenant's Valkey: entries in the ingest's streams and the
    event stream, artifacts queued for reindex, and each key of event handler work it holds (a sleeping
    tenant's would wait for its wake)."""
    import redis

    from motet.core.audit.ingest import STREAMS
    from motet.core.distributed.tenant_keys import tenant_key
    from motet.core.distributed.tenant_valkeys import tenant_valkey_url
    from motet.core.event_handlers import keys as handler_keys
    from motet.core.rag.reindex_queue import queue_key as reindex_queue_key

    with sweeping():
        url = tenant_valkey_url(tenant_id)
    client = redis.Redis.from_url(url, socket_timeout=5.0, socket_connect_timeout=5.0)
    try:
        pipe = client.pipeline(transaction=False)
        for spec in STREAMS:
            if not spec.platform_only:
                pipe.xlen(spec.key(tenant_id))
        pipe.xlen(handler_keys.stream_key(tenant_id))
        pipe.hlen(reindex_queue_key(tenant_id))
        pending = sum(int(n or 0) for n in pipe.execute())
        for logical in _HANDLER_WORK:
            pending += sum(1 for _ in client.scan_iter(match=tenant_key(tenant_id, logical), count=200))
        return pending
    finally:
        client.close()


def maybe_sleep(tenant_id: str, *, registry: Any = None, grace: bool = True) -> str:
    """Hibernate ``tenant_id``'s Valkey when nothing uses it; ``asleep`` or the reason it stays up.

    The caller has found no seat of the tenant running. A seat of the
    tenant that is starting keeps it up: its start is the work the Valkey
    woke for, and it is not running, ready or at the gateway yet, so no
    other check here sees it. ``grace=False`` does not wait for the
    gateway's activity key to expire (``sleep_now``).
    """
    from motet.core.distributed.seats.registry import STATE_RUNNING, STATE_STARTING, get_seat_registry
    from motet.core.distributed.seats.roles import valkey_seat_id
    from motet.core.distributed.seats.tenant import sleep_tenant_valkey_seat
    from motet.core.distributed.tenant_valkeys import _platform, read_entry

    if not sleep_enabled():
        return "sleep off"
    from motet.core.distributed.seats.lifecycle import get_lifecycle_service
    from motet.core.distributed.seats.backends import OUTCOME_BUSY, Capability

    backend = get_lifecycle_service()._backend
    tid = normalize_tenant_id(tenant_id)
    if Capability.VALKEY_SLEEP not in backend.seat_capabilities(valkey_seat_id(tid)):
        # Nothing would hold its clients while it is down (a Docker stack without its gateway's control socket).
        return "its seat backend cannot put it to sleep"
    registry = registry or get_seat_registry()
    if read_entry(tid) is None:
        return "no Valkey of its own"
    record = registry.get(valkey_seat_id(tid))
    if record is None or record.state != STATE_RUNNING:
        return f"its Valkey is {record.state if record is not None else 'not recorded'}"
    held = registry.holds(tid)
    if held:
        return f"held: {', '.join(held)}"
    starting = _other_seats(registry, tid, (STATE_STARTING,))
    if starting:
        return f"a seat of the tenant is starting: {', '.join(starting)}"
    if grace and _platform().exists(activity_key(tid)):
        return "in use at its gateway"
    try:
        pending = _undrained(tid)
    except Exception as exc:
        if is_asleep_error(exc):
            return "asleep"
        logger.warning("tenant_valkey_sleep_drain_check_failed", tenant_id=tid, error=str(exc))
        return f"drain check failed: {exc}"
    if pending:
        return f"undrained: {pending} entries"
    started = time.monotonic()
    with falling_asleep(tid):  # marked first, with the sleep in flight so the hint's rebuild keeps the mark
        answer = sleep_tenant_valkey_seat(tenant_id=tid)
    if answer.get("outcome") == OUTCOME_BUSY:
        mark_awake(tid)
        return f"busy at its gateway: {answer.get('error') or ''}".strip()
    if not answer.get("success"):
        mark_awake(tid)
        logger.error("tenant_valkey_sleep_failed", tenant_id=tid, error=answer.get("error") or answer.get("note"))
        return f"sleep failed: {answer.get('error') or answer.get('note')}"
    logger.info("tenant_valkey_asleep", tenant_id=tid, seat_id=answer.get("seat_id"),
                snapshot_id=answer.get("snapshot_id"), seconds=round(time.monotonic() - started, 2))
    return "asleep"


def sleep_now(tenant_id: str, *, registry: Any = None) -> str:
    """Put ``tenant_id``'s Valkey back to sleep without the sleep grace: ``asleep`` or the reason it stays up.

    For platform work that woke a sleeping tenant only to do the tenant's
    upkeep (the scheduled catch-up of stored-data migrations): its own use
    renewed the activity key, so waiting for the key would keep the Valkey
    up for the grace. Every other check of ``maybe_sleep`` holds: a seat of
    the tenant running (one started while the work ran), a hold, undrained
    streams or handler work keep it up, and a gateway whose clients are
    mid-command answers busy. The idle sweep sleeps a Valkey kept up here
    once its grace has passed.
    """
    from motet.core.distributed.seats.registry import STATE_RUNNING, STATE_STARTING, get_seat_registry

    tid = normalize_tenant_id(tenant_id)
    registry = registry or get_seat_registry()
    seats = _other_seats(registry, tid, (STATE_STARTING, STATE_RUNNING))
    if seats:
        return f"a seat of the tenant runs: {', '.join(seats)}"
    return maybe_sleep(tid, registry=registry, grace=False)


def request_wake_if_asleep(tenant_id: str) -> bool:
    """Ask a platform worker to wake ``tenant_id``'s Valkey when it sleeps (a seat of the tenant is about to start).

    Never raises: the seat's first command waits for the wake at the gateway anyway.
    """
    from motet.core.distributed.tenant_valkeys import _platform

    tid = normalize_tenant_id(tenant_id)
    try:
        if not sleep_enabled() or tid not in asleep_tenants():
            return False
        _platform().lpush(WAKES_KEY, tid)
        # With ``tenant_valkey_wake_taken`` and ``tenant_valkey_woken``, the times of one wake: asked, begun, done.
        logger.info("tenant_valkey_wake_requested", tenant_id=tid)
        return True
    except Exception as exc:
        logger.warning("tenant_valkey_wake_request_failed", tenant_id=tid, error=str(exc))
        return False


def wake_if_asleep(tenant_id: str) -> bool:
    """Wake ``tenant_id``'s Valkey now, and wait for it, when it sleeps: for platform work about to run for it.

    A wake from the volume can outlast what a client waits at the gateway
    (a large tenant's AOF and index backfill), so work the platform starts
    for a sleeping tenant (a schedule's fire) wakes it first. Never raises:
    the gateway's hold is the fallback. True when it woke it. The caller
    names why in ``wake_cause``.
    """
    tid = normalize_tenant_id(tenant_id)
    try:
        if not tid or not sleep_enabled() or not valkey_asleep(tid):
            return False
        wake(tid)
        return True
    except Exception as exc:
        logger.error("tenant_valkey_wake_before_work_failed", tenant_id=tid, error=str(exc), exc_info=True)
        return False


def wake_asleep(tenant_ids: Optional[Any] = None, *, max_workers: int = 8) -> List[str]:
    """Wake every sleeping tenant Valkey (only ``tenant_ids``' when given) and wait for them; the tenants woken.

    For work about to reach every tenant (stored-data migrations, the index
    check) while the platform workers that answer gateways' wake requests may
    be restarting. Raises when one does not wake: the work would fail on it.
    The caller's ``wake_cause`` is each wake's, on the pool's threads too.
    """
    from motet.core.distributed.tenant_valkeys import _platform
    from motet.core.workers.concurrency_primitives import WorkerExecutor

    if not sleep_enabled():
        return []
    wanted = {normalize_tenant_id(t) for t in tenant_ids} if tenant_ids else None
    tenants = sorted(t for t in (str(m) for m in _platform().smembers(ASLEEP_KEY)) if wanted is None or t in wanted)
    if not tenants:
        return []
    cause = current_wake_cause()
    with WorkerExecutor(max_workers=max_workers) as pool:
        for future in [pool.submit(_wake_for, cause, t) for t in tenants]:
            future.result()
    return tenants


@contextmanager
def held_awake(tenant_ids: Iterable[str], *, holder: str, cause: str,
               ttl_seconds: int = 3600, registry: Any = None) -> Iterator[List[str]]:
    """``tenant_ids`` held from the idle sweep for the block, those whose Valkey sleeps woken and then put back.

    For platform work that must reach tenants' Valkeys on purpose (the
    installed-bundles check, the installed-bundles rebuild, the operator MCP
    publish). Every tenant is held (``holder``) first, the awake ones too:
    the sweep puts none of them to sleep mid-block. The ones asleep then,
    a sleep in flight included (it is marked before it starts), are woken
    under ``cause`` (the wake log); a tenant a sleep reached between its
    hold and that look is found by a second look. At the end every hold is
    released and the tenants this woke are put to sleep again (``sleep_now``;
    one that stays up, a seat of it started meanwhile, is the idle sweep's).
    Yields the tenants it woke. Raises when one does not wake: the block
    does not run. With sleep off it yields [].
    """
    if not sleep_enabled():
        yield []
        return
    tenants = sorted({normalize_tenant_id(t) for t in tenant_ids if t})
    if not tenants:
        yield []
        return
    if registry is None:
        from motet.core.distributed.seats.registry import get_seat_registry

        registry = get_seat_registry()
    for tenant in tenants:
        registry.hold_tenant(tenant, holder, ttl_seconds)
    woken: List[str] = []
    try:
        for _ in range(HELD_AWAKE_LOOKS):
            asleep = sorted((set(tenants) & asleep_now()) - set(woken))
            if not asleep:
                break
            with wake_cause(cause):
                woken.extend(wake_asleep(asleep))
        yield woken
    finally:
        for tenant in tenants:
            registry.release_hold(tenant, holder)
        for tenant in woken:
            try:
                answer = sleep_now(tenant, registry=registry)
            except Exception as exc:  # it stays up; the idle sweep sleeps it after its grace
                logger.warning("tenant_valkey_left_awake", tenant_id=tenant, holder=holder, error=str(exc))
                continue
            if answer != "asleep":
                logger.info("tenant_valkey_left_awake", tenant_id=tenant, holder=holder, reason=answer)


def _wake_for(cause: str, tenant_id: str) -> Dict[str, Any]:
    """``wake(tenant_id)`` under ``cause`` (a pool's thread does not inherit the caller's context)."""
    with wake_cause(cause):
        return wake(tenant_id)


def wake(tenant_id: str) -> Dict[str, Any]:
    """Start ``tenant_id``'s sleeping Valkey at its class; where it serves. Logged with its cause (``wake_cause``)."""
    from motet.core.distributed.tenant_valkeys import provision_tenant_valkey, read_entry

    tid = normalize_tenant_id(tenant_id)
    asked = time.monotonic()
    entry = read_entry(tid)
    if entry is None:
        raise RuntimeError(f"tenant {tid!r} has no Valkey of its own to wake")
    cause = current_wake_cause()
    # Before it starts: from its first moment running, the idle sweep sees a Valkey something just asked for.
    mark_in_use(tid, f"woken: {cause}")
    started = time.monotonic()
    woken = provision_tenant_valkey(tid, size_class=entry.size_class)
    seconds = round(time.monotonic() - started, 2)
    logger.info("tenant_valkey_woken", tenant_id=tid, seat_id=woken.seat_id, host_id=woken.host_id, seconds=seconds,
                cause=cause, read_entry_ms=int((started - asked) * 1000))
    record_wake(tid, cause, seconds)
    return {"tenant_id": tid, "seat_id": woken.seat_id, "host_id": woken.host_id, "seconds": seconds, "cause": cause}


def record_wake(tenant_id: str, cause: str, seconds: float = 0.0) -> None:
    """Add a wake to the wake log (``WAKE_LOG_KEY``). Never raises: the wake happened either way."""
    from motet.core.distributed.tenant_valkeys import _platform

    try:
        _platform().xadd(WAKE_LOG_KEY, {"tenant_id": normalize_tenant_id(tenant_id), "cause": str(cause or "unnamed"),
                                        "seconds": str(seconds)}, maxlen=WAKE_LOG_MAXLEN, approximate=True)
    except Exception as exc:
        logger.warning("tenant_valkey_wake_log_failed", tenant_id=tenant_id, cause=cause, error=str(exc))


def wakes_since(at: float, client: Any = None) -> List[Dict[str, Any]]:
    """The wake log's entries from ``at`` (epoch seconds) on, oldest first: ``tenant_id``, ``cause``, ``at``."""
    from motet.core.utils.redis_decode import redis_text

    if client is None:
        from motet.core.distributed.tenant_valkeys import _platform

        client = _platform()
    floor = int(float(at) * 1000)
    out: List[Dict[str, Any]] = []
    for entry_id, fields in client.xrange(WAKE_LOG_KEY, min=f"{floor}-0") or []:
        ms = int(redis_text(entry_id).partition("-")[0] or 0)
        if ms < floor:
            continue
        values = {redis_text(k): redis_text(v) for k, v in (fields or {}).items()}
        out.append({"tenant_id": values.get("tenant_id", ""), "cause": values.get("cause", "unnamed"),
                    "at": ms / 1000.0})
    return out


def wake_threads() -> int:
    """Valkey wakes one platform worker runs at once (``MOTET_TENANT_VALKEY_WAKE_THREADS``, 8; from 1 to 64).

    Every platform worker has its own pool, so a stack runs this many
    times its platform workers at once. With many tenants waking together
    the wakes past that queue for a thread (measured on dev-ovh on
    2026-11-19 with 8 a worker and two workers: 0.4 s at the median for 30
    tenants at once, 1.1 to 1.5 s for 50).
    """
    return max(1, min(MAX_WAKE_THREADS, env_int(ENV_WAKE_THREADS, DEFAULT_WAKE_THREADS)))


def waking_key(tenant_id: str) -> str:
    return f"{WAKING_PREFIX}{normalize_tenant_id(tenant_id)}"


class WakeListener:
    """Pops wake requests on a platform worker and wakes each tenant's Valkey on a pool of ``max_workers`` threads.

    One tenant's wake is asked for twice, a few milliseconds apart: by the
    seat start (``request_wake_if_asleep``) and by the gateway that holds
    the start's first read. A worker drops the second when it has the
    first (``take``), and the platform workers share a claim on each
    tenant's wake (``waking_key``), so the worker that pops the second
    drops it too. Without the claim that worker ran the wake again: it
    held a thread waiting for the tenant's seat lock behind the first,
    only to be told the Valkey was already running (measured on dev-ovh on
    2026-11-19: 0.5 to 1.1 s a repeat, a third to a half of the wake
    threads' time in a burst).
    """

    def __init__(self, *, max_workers: int = DEFAULT_WAKE_THREADS, client: Any = None) -> None:
        import uuid

        from motet.core.workers.concurrency_primitives import WorkerEvent, WorkerLock

        self.max_workers = max_workers
        self.client = client
        self.stopping = WorkerEvent()
        self._lock = WorkerLock()
        self._running: Set[str] = set()
        # This listener's name on the claims it holds.
        self._owner = uuid.uuid4().hex

    def _platform(self) -> Any:
        from motet.core.distributed.tenant_valkeys import _platform

        return self.client or _platform()

    def claim(self, tenant_id: str) -> bool:
        """Claim ``tenant_id``'s wake for this worker among the platform workers; False when another has it.

        A claim that cannot be read or written counts as held here: a
        wake run twice is slow, one not run leaves the tenant waiting.
        """
        try:
            return bool(self._platform().set(waking_key(tenant_id), self._owner, nx=True, ex=WAKING_CLAIM_SECONDS))
        except Exception as exc:
            logger.warning("tenant_valkey_wake_claim_failed", tenant_id=tenant_id, error=str(exc))
            return True

    def _hold_claim(self, tenant_id: str) -> None:
        """Start the claim's time again as the wake begins: it covered the wait for a thread until now."""
        try:
            self._platform().set(waking_key(tenant_id), self._owner, ex=WAKING_CLAIM_SECONDS)
        except Exception as exc:
            logger.warning("tenant_valkey_wake_claim_failed", tenant_id=tenant_id, error=str(exc))

    def _drop_claim(self, tenant_id: str) -> None:
        """Give the claim up once the wake has ended, so the next request for the tenant is taken (never raises)."""
        try:
            platform = self._platform()
            key = waking_key(tenant_id)
            if str(platform.get(key) or "") == self._owner:
                platform.delete(key)
        except Exception as exc:
            logger.warning("tenant_valkey_wake_claim_release_failed", tenant_id=tenant_id, error=str(exc))

    def _wake_one(self, tenant_id: str) -> None:
        try:
            self._hold_claim(tenant_id)
            with wake_cause("wake_request"):  # a gateway holding a waking login, or a seat start, asked
                wake(tenant_id)
        except Exception as exc:
            logger.error("tenant_valkey_wake_failed", tenant_id=tenant_id, error=str(exc),
                         error_type=type(exc).__name__, exc_info=True)
        finally:
            self._drop_claim(tenant_id)
            with self._lock:
                self._running.discard(tenant_id)

    def _untake(self, tenant_id: str) -> None:
        with self._lock:
            self._running.discard(normalize_tenant_id(tenant_id))

    def take(self, tenant_id: str) -> bool:
        """Claim ``tenant_id``'s wake for this worker; False while one is running here."""
        tid = normalize_tenant_id(tenant_id)
        with self._lock:
            if not tid or tid in self._running:
                return False
            self._running.add(tid)
            return True

    def running(self) -> int:
        """How many wakes this worker has under way."""
        with self._lock:
            return len(self._running)

    def run(self) -> None:
        from motet.core.workers.concurrency_primitives import WorkerExecutor, worker_sleep

        client = self._platform()
        logger.info("tenant_valkey_wake_listener_started", max_workers=self.max_workers)
        with WorkerExecutor(max_workers=self.max_workers) as pool:
            while not self.stopping.is_set():
                try:
                    item = client.brpop(WAKES_KEY, timeout=_POP_SECONDS)
                except Exception as exc:
                    logger.error("tenant_valkey_wake_pop_failed", error=str(exc), error_type=type(exc).__name__)
                    worker_sleep(1.0)
                    continue
                if not item:
                    continue
                tenant_id = normalize_tenant_id(str(item[1]))
                if not self.take(tenant_id):
                    continue
                if not self.claim(tenant_id):
                    # Another platform worker is waking it: this request is the same wake asked for twice.
                    self._untake(tenant_id)
                    logger.info("tenant_valkey_wake_already_claimed", tenant_id=tenant_id)
                    continue
                # ``running`` counts this one: how many of this worker's wakes are under way at once.
                logger.info("tenant_valkey_wake_taken", tenant_id=tenant_id,
                            running=self.running(), max_workers=self.max_workers)
                pool.submit(self._wake_one, tenant_id)


_LISTENER: Dict[str, Optional[WakeListener]] = {"listener": None}


def start_wake_listener() -> Optional[WakeListener]:
    """Start this platform worker's wake listener once, on a stack whose tenant Valkeys sleep."""
    from motet.core.workers.concurrency_primitives import WorkerThread

    if not sleep_enabled() or _LISTENER["listener"] is not None:
        return _LISTENER["listener"]
    listener = _LISTENER["listener"] = WakeListener(max_workers=wake_threads())
    WorkerThread(target=listener.run, daemon=True).start()
    return listener


__all__ = [
    "activity_key", "ACTIVITY_PREFIX", "mark_in_use", "sleep_grace_seconds", "wake_threads", "waking_key",
    "WAKING_PREFIX", "ASLEEP_KEY", "asleep_now", "asleep_strict", "asleep_tenants", "awake_only",
    "current_wake_cause", "DEPLOY_WAKE_CAUSES", "held_awake", "ENV_SLEEP", "epoch_key", "fence_key", "FENCE_PREFIX", "in_sweep",
    "is_asleep_error", "is_waking_login", "leaving_asleep", "usable_here", "left_asleep", "mark_awake", "maybe_sleep", "sleep_now",
    "falling_asleep", "falling_asleep_key", "FALLING_ASLEEP_PREFIX", "FALLING_ASLEEP_TTL_SECONDS",
    "reconcile_asleep_hint", "record_wake", "request_wake_if_asleep", "sleep_enabled",
    "start_wake_listener", "sweeping", "valkey_asleep", "wake", "wake_asleep", "wake_cause", "wake_if_asleep",
    "WAKE_LOG_KEY", "WAKE_LOG_MAXLEN", "WakeListener", "wakes_for", "wakes_since", "WAKES_KEY", "waking",
    "command_tenants", "enter_waking", "exit_waking",
    "waking_login_tenant", "waking_scope", "asleep_not_woken",
]
