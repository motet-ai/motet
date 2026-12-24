"""
Motet - An organization's seat budget

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-17

Description:
    The seat budget is the class memory an organization's running seats may
    hold at once, in GiB, every role counted: worker seats,
    media seats, the device broker, bundle seats, MCP server seats,
    workspaces and the tenant's own Valkey. A seat holds its class's memory
    while it is starting or running; a released seat (hibernated or
    stopped) holds none.

    Only seats started on demand by a call are refused at the budget: an
    MCP server seat, a workspace, and a tools package's extra bundle seats
    (index 1 and up). ``budget_claim`` is the check their ensures take,
    under a short per-tenant lock around the count and a claim that holds
    the seat's memory until its own registry record does, so starts in
    flight count. Each package's first bundle seat is never refused, and
    counts while it runs. Worker seats, media, the broker and
    the tenant Valkey always run (``fixed_seats_mib``); an install or
    settings change is refused when a package's own seats (count × class)
    and those would pass the budget together (``fixed_budget_problem``).

    The budget is the operator's plan (``seat_budget_gib`` on the tenant's
    domain record, else the tier's ``MOTET_SEAT_BUDGET_GIB_BY_TIER``, else
    16 GiB), or the tenant admin's lower limit (``seat_budget_limit_gib``).

Dependencies:
    - motet.core.distributed.seats.registry: the tenant's seat records and
      the store the claims and refusals live in
    - motet.core.distributed.seats.roles: the size classes and each role's
      default class
    - motet.core.distributed.redis_manager: the per-tenant budget lock
    - motet.core.bundles: a tenant's hosted packages and their seat settings
      (``fixed_seats_mib``)

Usage:
    from motet.core.distributed.seats.seat_budget import SeatBudgetFull, budget_claim

    with budget_claim("acme", seat_id, role="mcp_server", size_class="small", what="playwright"):
        start_the_seat()          # SeatBudgetFull raised before it when the budget is full

    budget_view("acme")           # {"budget_mib": 16384, "held_mib": 9216, "seats": [...], ...}

Notes:
    - A seat already starting or running passes without a check: it holds
      its memory already.
    - A claim names its seat; while both a claim and the seat's record
      exist the seat is counted once. A claim expires after
      ``CLAIM_TTL_SECONDS`` if its ensure died without removing it.
    - A refusal is logged (``seat_budget_full``) and appended to the
      platform's refusal stream (``refusals``) for Manage's Home.
    - ``SEAT_BUDGET_FULL`` begins every refusal's message, so a refusal
      that crossed a command or tool boundary as text is still recognized
      (``budget_notice``).
"""

from __future__ import annotations

import json
import os
import time
from contextlib import contextmanager
from typing import Any, Dict, Iterator, List, Mapping, Optional

import structlog

from motet.core.distributed.tenant_keys import normalize_tenant_id

logger = structlog.get_logger(__name__)

SEAT_BUDGET_FULL = "seat_budget_full"
ENV_BUDGET_BY_TIER = "MOTET_SEAT_BUDGET_GIB_BY_TIER"
DEFAULT_BUDGET_GIB = 16
CLAIM_TTL_SECONDS = 360
LOCK_CLIENT_ID = "seat_budget"
LOCK_PREFIX = "lock:platform:seats:budget:"
LOCK_TTL_SECONDS = 30
LOCK_WAIT_SECONDS = 15.0
_LOCK_POLL_S = 0.05
REFUSALS_MAXLEN = 5000

# The class a role's seat runs in when its record names none (the host's
# role defaults; a Docker worker clone has no class of its own).
ROLE_DEFAULT_CLASS: Dict[str, str] = {
    "worker": "large", "mcp_server": "small", "workspace": "small", "bundle": "medium",
    "media": "large", "device_broker": "medium", "valkey": "small",
}

# What each refused role is called in a message, and what the person can do.
_NOUNS = {"mcp_server": "an MCP server", "workspace": "a workspace", "bundle": "another seat"}
_CONVERSATION_HINT = "Finish or close a conversation that uses one, or ask an admin to raise the seat budget"
_HINTS = {"bundle": "The package runs on fewer seats until there is room; an admin can raise the seat budget"}


class SeatBudgetFull(RuntimeError):
    """A seat started on demand would take the organization's running seats past its seat budget."""

    def __init__(self, *, tenant_id: str, role: str, need_mib: int, held_mib: int, budget_mib: int, what: str = "",
                 valkey_class: str = "") -> None:
        self.tenant_id = tenant_id
        self.role = role
        self.need_mib = need_mib
        self.held_mib = held_mib
        self.budget_mib = budget_mib
        self.what = what
        self.valkey_class = valkey_class
        super().__init__(f"{SEAT_BUDGET_FULL}: {refusal_text(role=role, need_mib=need_mib, held_mib=held_mib, budget_mib=budget_mib, what=what, valkey_class=valkey_class)}")


def _gib(mib: int) -> str:
    return f"{mib / 1024:g} GiB" if mib >= 1024 else f"{mib} MiB"


def refusal_text(*, role: str, need_mib: int, held_mib: int, budget_mib: int, what: str = "", valkey_class: str = "") -> str:
    """What a refused seat tells the person: the budget, what the seats hold, what was asked and where to change it."""
    noun = _NOUNS.get(role, "a seat")
    named = f" for {what}" if what else ""
    grown = ""
    if valkey_class and valkey_class != ROLE_DEFAULT_CLASS["valkey"]:
        from motet.core.distributed.seats.roles import SIZE_CLASSES

        size = SIZE_CLASSES.get(valkey_class)
        grown = f" (its Valkey has grown to {valkey_class}, {_gib(size.mem_mib)})" if size else ""
    return (f"this organization's running seats hold {_gib(held_mib)} of its {_gib(budget_mib)} seat budget{grown}, "
            f"and {noun}{named} needs {_gib(need_mib)}. {_HINTS.get(role, _CONVERSATION_HINT)}")


def budget_notice(text: Any) -> Optional[str]:
    """The person's message of a budget refusal found anywhere in ``text`` (an error, a tool result, its JSON); None otherwise."""
    import re

    found = re.search(
        rf"(?:{SEAT_BUDGET_FULL}|SeatBudgetFull): (?:{SEAT_BUDGET_FULL}: )?"
        r"(this organization's running seats hold .*?needs [\d.]+ (?:GiB|MiB)(?:\. .*?raise the seat budget)?)",
        str(text or ""), re.DOTALL)
    if not found:
        return None
    message = found.group(1).strip()
    return message[:1].upper() + message[1:]


# --- the budget -----------------------------------------------------------------------------------


def tier_values(env_name: str) -> Dict[str, str]:
    """``tier=value`` pairs from a plan setting (``standard=16,pro=64``), by tier; a value may be "" (read as unset)."""
    out: Dict[str, str] = {}
    for part in (os.environ.get(env_name) or "").split(","):
        tier, _, value = part.partition("=")
        if tier.strip():
            out[tier.strip()] = value.strip()
    return out


def _tier_budgets() -> Dict[str, int]:
    """``tier=GiB`` pairs from ``MOTET_SEAT_BUDGET_GIB_BY_TIER`` (``standard=16,pro=64``); a bad pair is skipped."""
    out: Dict[str, int] = {}
    for tier, value in tier_values(ENV_BUDGET_BY_TIER).items():
        try:
            if int(value) > 0:
                out[tier] = int(value)
        except ValueError:
            logger.warning("seat_budget_tier_value_ignored", setting=ENV_BUDGET_BY_TIER, pair=f"{tier}={value}")
    return out


def seat_budget_plan_gib(domain: Any) -> int:
    """The operator's plan for the tenant's seat budget, in GiB: its record's, else its tier's, else 16."""
    own = int(getattr(domain, "seat_budget_gib", 0) or 0) if domain is not None else 0
    if own > 0:
        return own
    tier = str(getattr(domain, "tier", "") or "standard") if domain is not None else "standard"
    return _tier_budgets().get(tier, DEFAULT_BUDGET_GIB)


def effective_seat_budget_mib(domain: Any) -> int:
    """The class memory the tenant's running seats may hold, in MiB: the plan, or the tenant admin's lower limit."""
    plan = seat_budget_plan_gib(domain)
    limit = int(getattr(domain, "seat_budget_limit_gib", 0) or 0) if domain is not None else 0
    return (min(limit, plan) if limit > 0 else plan) << 10


def class_mib(size_class: str, role: str = "") -> int:
    """The memory of a size class; an unknown or empty class is the role's default."""
    from motet.core.distributed.seats.roles import SIZE_CLASSES

    size = SIZE_CLASSES.get(size_class or "") or SIZE_CLASSES.get(ROLE_DEFAULT_CLASS.get(role, "medium"))
    return int(size.mem_mib) if size is not None else 1024


def seat_mib(record: Any) -> int:
    """The memory a seat's record holds while it runs: its committed MiB, else its class's, else its role's default."""
    mem = int(getattr(record, "mem_mib", 0) or 0)
    return mem if mem > 0 else class_mib(str(getattr(record, "size_class", "") or ""), str(getattr(record, "role", "")))


def _holding(record: Any) -> bool:
    from motet.core.distributed.seats.registry import STATE_RUNNING, STATE_STARTING

    return getattr(record, "state", "") in (STATE_STARTING, STATE_RUNNING)


# --- claims ---------------------------------------------------------------------------------------


def _claims_key(tid: str) -> str:
    from motet.core.distributed.seats.registry import _key

    return _key("budget", tid, "claims")


def _claim_key(tid: str, seat_id: str) -> str:
    from motet.core.distributed.seats.registry import _key

    return _key("budget", tid, "claim", seat_id)


def _refusals_key() -> str:
    from motet.core.distributed.seats.registry import _key

    return _key("budget", "refusals")


def _claims(registry: Any, tid: str) -> Dict[str, Dict[str, Any]]:
    """The tenant's live claims by seat id; an expired one is dropped from the set."""
    store = registry.store
    ids = store.smembers(_claims_key(tid))
    if not ids:
        return {}
    out: Dict[str, Dict[str, Any]] = {}
    for seat_id, raw in zip(ids, store.mget([_claim_key(tid, s) for s in ids])):
        if not raw:
            store.srem(_claims_key(tid), seat_id)
            continue
        try:
            out[seat_id] = json.loads(raw)
        except (TypeError, ValueError):
            store.srem(_claims_key(tid), seat_id)
    return out


def held_seats(tenant_id: str, *, registry: Any = None) -> Dict[str, Dict[str, Any]]:
    """What the tenant's seats hold now, by seat id: ``{role, mib, state, package}``; starting and running seats and live claims."""
    from motet.core.distributed.seats.registry import get_seat_registry

    reg = registry or get_seat_registry()
    tid = normalize_tenant_id(tenant_id)
    out: Dict[str, Dict[str, Any]] = {}
    for record in reg.list(tenant_id=tid):
        if _holding(record):
            fields = record.fields or {}
            out[record.seat_id] = {"role": record.role, "mib": seat_mib(record), "state": record.state,
                                   "size_class": record.size_class or ROLE_DEFAULT_CLASS.get(record.role, ""),
                                   "package": str(fields.get("bundle_id") or record.service_id or "")}
    for seat_id, claim in _claims(reg, tid).items():
        mib = int(claim.get("mib") or 0)
        if seat_id not in out or out[seat_id]["mib"] < mib:
            out[seat_id] = {"role": str(claim.get("role") or ""), "mib": mib, "state": "claimed",
                            "size_class": str(claim.get("size_class") or ""), "package": str(claim.get("what") or "")}
    return out


def _valkey_class(reg: Any, tid: str) -> str:
    from motet.core.distributed.seats.roles import VALKEY_DEFAULT_CLASS, VALKEY_SEAT_ROLE

    for record in reg.list(tenant_id=tid, role=VALKEY_SEAT_ROLE):
        return str(record.size_class or (record.fields or {}).get("size_class") or VALKEY_DEFAULT_CLASS)
    return VALKEY_DEFAULT_CLASS


def _acquire_budget_lock(tid: str) -> Any:
    from motet.core.distributed.redis_manager import acquire_distributed_lock_sync
    from motet.core.workers.platform_member import member_lock_holder

    return acquire_distributed_lock_sync(LOCK_CLIENT_ID, f"{LOCK_PREFIX}{tid}", lock_value=member_lock_holder(),
                                         ttl_seconds=LOCK_TTL_SECONDS)


@contextmanager
def _budget_lock(tid: str) -> Iterator[None]:
    from motet.core.workers.concurrency_primitives import worker_sleep

    deadline = time.monotonic() + LOCK_WAIT_SECONDS
    lock = _acquire_budget_lock(tid)
    while lock is None:
        if time.monotonic() >= deadline:
            raise RuntimeError(f"the seat budget of {tid!r} is being counted elsewhere (waited {LOCK_WAIT_SECONDS:.0f}s); retry")
        worker_sleep(_LOCK_POLL_S)
        lock = _acquire_budget_lock(tid)
    try:
        yield
    finally:
        try:
            lock.release_sync()
        except Exception as exc:  # the lock's TTL frees it
            logger.warning("seat_budget_lock_release_failed", tenant_id=tid, error=str(exc), error_type=type(exc).__name__)


@contextmanager
def budget_claim(tenant_id: str, seat_id: str, *, role: str, size_class: str = "", what: str = "",
                 registry: Any = None, refuse: bool = True) -> Iterator[None]:
    """Hold ``seat_id``'s memory against the tenant's seat budget while the seat starts; ``SeatBudgetFull`` when it does not fit.

    A seat already starting or running passes without a check. The claim is
    written under the tenant's budget lock and removed when the block ends
    (the seat's own record holds it from then on, while it runs).
    ``refuse=False`` claims a seat that always starts, without a check, so
    seats started beside it on demand count it before its record exists.
    """
    from motet.core.distributed.seats.registry import get_seat_registry
    from motet.core.tenancy.tenant_domains import get_tenant_domain

    reg = registry or get_seat_registry()
    tid = normalize_tenant_id(tenant_id)
    need = class_mib(size_class, role)
    claimed = False
    with _budget_lock(tid):
        held = held_seats(tid, registry=reg)
        if seat_id not in held:
            budget = effective_seat_budget_mib(get_tenant_domain(tid))
            total = sum(int(s["mib"]) for s in held.values())
            if refuse and total + need > budget:
                refusal = SeatBudgetFull(tenant_id=tid, role=role, need_mib=need, held_mib=total, budget_mib=budget,
                                         what=what, valkey_class=_valkey_class(reg, tid))
                _record_refusal(reg, refusal, seat_id=seat_id, size_class=size_class)
                raise refusal
            reg.store.set(_claim_key(tid, seat_id), json.dumps({"role": role, "mib": need, "size_class": size_class,
                                                                 "what": what, "at": time.time()}),
                          ttl_seconds=CLAIM_TTL_SECONDS)
            reg.store.sadd(_claims_key(tid), seat_id)
            claimed = True
    try:
        yield
    finally:
        if claimed:
            try:
                reg.store.delete(_claim_key(tid, seat_id))
                reg.store.srem(_claims_key(tid), seat_id)
            except Exception as exc:  # the claim expires on its own
                logger.warning("seat_budget_claim_drop_failed", tenant_id=tid, seat_id=seat_id, error=str(exc))


def _record_refusal(reg: Any, refusal: SeatBudgetFull, *, seat_id: str, size_class: str) -> None:
    logger.warning(SEAT_BUDGET_FULL, tenant_id=refusal.tenant_id, role=refusal.role, seat_id=seat_id,
                   size_class=size_class, what=refusal.what, need_mib=refusal.need_mib, held_mib=refusal.held_mib,
                   budget_mib=refusal.budget_mib, valkey_class=refusal.valkey_class)
    try:
        reg.store.xadd(_refusals_key(), {
            "tenant_id": refusal.tenant_id, "role": refusal.role, "seat_id": seat_id, "what": refusal.what,
            "size_class": size_class, "need_mib": str(refusal.need_mib), "held_mib": str(refusal.held_mib),
            "budget_mib": str(refusal.budget_mib), "valkey_class": refusal.valkey_class, "at": f"{time.time():.3f}",
        }, maxlen=REFUSALS_MAXLEN)
    except Exception as exc:
        logger.warning("seat_budget_refusal_not_recorded", tenant_id=refusal.tenant_id, error=str(exc),
                       error_type=type(exc).__name__)


# --- fixed seats (install and settings) ------------------------------------------------------------


def package_seats_mib(catalog: Mapping[str, Any], seats: Optional[Mapping[str, Any]]) -> int:
    """What a tools package's seats hold when all run (count × class), in MiB; 0 for a package of another type."""
    from motet.core.bundles.hosting import catalog_is_hosted
    from motet.core.bundles.seat_settings import effective_seat_count, effective_seat_size

    if not catalog_is_hosted(dict(catalog)):
        return 0
    return max(1, effective_seat_count(catalog, seats)) * class_mib(effective_seat_size(catalog, seats), "bundle")


def fixed_seats_mib(tenant_id: str, *, domain: Any = None, registry: Any = None) -> Dict[str, int]:
    """What the tenant's seats that always run hold, by part (``worker``, ``media``, ...), in MiB.

    Worker seats (``desired_workers``), media seats, the
    device broker and the tenant Valkey at its current class. A package's
    seats are not among them: they start when the package is called and are
    released when idle, so they count while they run.
    """
    from motet.core.distributed.seats.registry import get_seat_registry
    from motet.core.distributed.seats.roles import max_media_seats_per_tenant
    from motet.core.distributed.seats.tenant import max_seats_per_tenant
    from motet.core.tenancy.tenant_domains import get_tenant_domain

    tid = normalize_tenant_id(tenant_id)
    dom = domain if domain is not None else get_tenant_domain(tid)
    reg = registry or get_seat_registry()
    workers = min(max(int(getattr(dom, "desired_workers", 1) or 1), 1), max_seats_per_tenant())
    media = min(max(int(getattr(dom, "media_seats", 1) or 1), 1), max_media_seats_per_tenant())
    return {
        "worker": workers * class_mib("", "worker"),
        "media": media * class_mib("", "media"),
        "device_broker": class_mib("", "device_broker"),
        "valkey": class_mib(_valkey_class(reg, tid), "valkey"),
    }


def fixed_budget_problem(tenant_id: str, bundle_id: str, catalog: Mapping[str, Any], seats: Mapping[str, Any]) -> str:
    """Why an install or settings change of ``bundle_id`` to ``seats`` is refused at the seat budget; "" when it is not.

    The package's own seats (count × class) and the seats that always run
    must fit the budget together, or the package could never run all its
    seats. A change that does not add to them is never refused, so an
    organization already past a lowered budget can still shrink a package.
    """
    from motet.core.bundles.seat_settings import installed_catalog
    from motet.core.distributed.redis_manager import get_sync_redis_client
    from motet.core.tenancy.tenant_domains import get_tenant_domain

    tid = normalize_tenant_id(tenant_id)
    domain = get_tenant_domain(tid)
    core = sum(fixed_seats_mib(tid, domain=domain).values())
    install, installed = installed_catalog(get_sync_redis_client(), tid, bundle_id)
    before = core + (package_seats_mib(installed, install.seats) if install is not None and installed else 0)
    after = core + package_seats_mib(catalog, seats)
    budget = effective_seat_budget_mib(domain)
    if after <= budget or after <= before:
        return ""
    logger.warning("seat_budget_fixed_refused", tenant_id=tid, bundle_id=bundle_id, seats=dict(seats),
                   before_mib=before, after_mib=after, budget_mib=budget)
    return (f"its seats and this organization's seats that always run would hold {_gib(after)} of its "
            f"{_gib(budget)} seat budget; choose fewer or smaller seats, or ask the operator for a larger budget")


def budget_view(tenant_id: str, *, registry: Any = None) -> Dict[str, Any]:
    """The tenant's budget and what holds it now: totals, by role and by package, and each seat.

    ``fixed`` is what its seats that always run hold by part (None while its
    Valkey sleeps: the view does not wake it).
    """
    from motet.core.distributed.seats.registry import get_seat_registry
    from motet.core.tenancy.tenant_domains import get_tenant_domain

    tid = normalize_tenant_id(tenant_id)
    reg = registry or get_seat_registry()
    domain = get_tenant_domain(tid)
    held = held_seats(tid, registry=reg)
    by_role: Dict[str, int] = {}
    by_package: Dict[str, int] = {}
    for seat in held.values():
        by_role[seat["role"]] = by_role.get(seat["role"], 0) + int(seat["mib"])
        if seat["package"]:
            by_package[seat["package"]] = by_package.get(seat["package"], 0) + int(seat["mib"])
    seats: List[Dict[str, Any]] = [{"seat_id": seat_id, **seat} for seat_id, seat in sorted(held.items())]
    fixed: Optional[Dict[str, int]]
    try:
        fixed = fixed_seats_mib(tid, domain=domain, registry=reg)
    except Exception as exc:
        from motet.core.distributed.tenant_valkey_sleep import is_asleep_error

        if not is_asleep_error(exc):
            raise
        fixed = None  # its packages are in its sleeping Valkey; a view does not wake it
    return {
        "tenant_id": tid,
        "budget_mib": effective_seat_budget_mib(domain),
        "plan_gib": seat_budget_plan_gib(domain),
        "limit_gib": int(getattr(domain, "seat_budget_limit_gib", 0) or 0) if domain is not None else 0,
        "held_mib": sum(int(s["mib"]) for s in held.values()),
        "fixed_mib": sum(fixed.values()) if fixed is not None else None,
        "fixed": fixed,
        "valkey_class": _valkey_class(reg, tid),
        "by_role": by_role,
        "by_package": by_package,
        "seats": seats,
    }


def recent_refusals(tenant_id: str, *, since: float = 0.0, registry: Any = None, limit: int = 50) -> List[Dict[str, Any]]:
    """The tenant's refusals at the seat budget since ``since`` (epoch seconds), newest first, at most ``limit``."""
    from motet.core.distributed.seats.registry import get_seat_registry

    reg = registry or get_seat_registry()
    tid = normalize_tenant_id(tenant_id)
    out: List[Dict[str, Any]] = []
    for entry in reg.store.xrevrange(_refusals_key(), REFUSALS_MAXLEN):
        try:
            at = float(entry.get("at") or 0)
        except ValueError:
            continue
        if at < since:
            break
        if entry.get("tenant_id") == tid:
            out.append({"at": at, "role": entry.get("role", ""), "what": entry.get("what", ""),
                        "size_class": entry.get("size_class", ""), "need_mib": int(entry.get("need_mib") or 0),
                        "held_mib": int(entry.get("held_mib") or 0), "budget_mib": int(entry.get("budget_mib") or 0),
                        "valkey_class": entry.get("valkey_class", "")})
            if len(out) >= limit:
                break
    return out


__all__ = [
    "CLAIM_TTL_SECONDS", "DEFAULT_BUDGET_GIB", "ENV_BUDGET_BY_TIER", "ROLE_DEFAULT_CLASS", "SEAT_BUDGET_FULL",
    "SeatBudgetFull", "budget_claim", "budget_notice", "budget_view", "class_mib", "effective_seat_budget_mib",
    "fixed_budget_problem", "fixed_seats_mib", "held_seats", "package_seats_mib", "recent_refusals", "refusal_text", "seat_budget_plan_gib", "tier_values",
    "seat_mib",
]
