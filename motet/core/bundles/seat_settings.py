"""
Motet - A package's seat size and count for one organization

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-09

Description:
    What a package's seats run as for one organization: the size class
    and, for a ``tools`` package, how many seats. Three parties set it:

    - the publisher's ``resources`` (``min_size``, ``max_seats``), which
      the version's catalog carries (``motet_sdk.seat_resources``);
    - the organization's install setting, ``InstallRecord.seats``
      (``{"size_class": "large", "count": 2}``; empty is the platform's
      choice), set at install or later without a publish;
    - the operator's plan caps (``plan_caps``): the largest class and the
      most seats per package, by tier (``MOTET_PLAN_MAX_SIZE_CLASS``,
      ``MOTET_PLAN_MAX_PACKAGE_SEATS``, ``tier=value`` pairs) with an
      override on the tenant's domain record (``max_size_class``,
      ``max_package_seats``). ``plan_tiers`` is the tiers those settings
      name, ``tier_plan`` what one tier gives, and ``plan_values`` an
      organization's plan as it applies (its seat budget too), which the
      operator's plan editor shows.

    ``effective_seat_size`` and ``effective_seat_count`` are the one answer
    every reader uses: the MCP server seat's start, a skill's workspace
    and the bundle seat. ``installed_catalog`` is the one reader of the
    catalog of the version an organization runs (its copy, else the
    publisher's), and ``installed_seat_size`` the one answer to the class
    an install runs in. ``settings_problem`` is what install and the
    settings route refuse. An organization's MCP servers are held to the
    same plan: ``own_mcp_server_problem`` is what adding or changing one of
    its own servers refuses (its ``x-seat`` class above the plan's largest,
    the class it already runs kept), the gallery's install refuses with
    ``settings_problem``, and ``mcp_size_choice`` is the classes both
    listings offer (``mcp_plan_caps``: the platform's own servers are held
    to no plan). ``size_suggestion`` reads what a package's runs
    used (peak memory, out-of-memory kills) and says when it needs a
    larger class: Compute time and Home show it.

Dependencies:
    - motet_sdk.seat_resources: the classes each type runs in and its default
    - motet.core.tenancy.tenant_domains: the tenant's tier and its caps' override
    - motet.core.bundles.bundle_registry: the install and its version's catalog
    - motet.core.distributed.seats.seat_budget: ``tier_values``, the ``tier=value`` plan settings
    - motet.core.distributed.tenant_keys: the platform's id, whose own MCP servers no plan holds

Usage:
    from motet.core.bundles.seat_settings import effective_seat_size, installed_seat_size, settings_problem

    size = effective_seat_size(catalog, install.seats)            # "large"
    installed_seat_size(redis, "acme", "playwright")             # the class acme's install runs in
    install, catalog = installed_catalog(redis, "acme", "sales")  # the install and its version's catalog
    installed_seat_count(redis, "acme", "scraper")               # how many seats it runs (1 or more)
    settings_problem(catalog, "xlarge", 1, plan_caps("acme"))    # "" or why it is refused
    own_mcp_server_problem(redis, "acme", "crm", "large")        # "" or why acme's own server may not run so
    tier_plan("pro")              # {"tier": "pro", "seat_budget_gib": 64, "max_size_class": "xlarge", ...}
    plan_values(get_tenant_domain("acme"))  # acme's plan as it applies: its overrides, else its tier's
    mcp_size_choice("acme")       # {"size_classes": ["small", "medium"], "plan_max_size_class": "medium"}
    size_suggestion("bundle", "medium", 490, 0)                  # {"reason": "near_limit", "raise_to": "large", ...}

Notes:
    - An ``app`` package has no runtime: its size is "" and its count 0.
    - Reads take what is stored: a cap lowered after a setting was made
      does not move a running install; the next settings change is held to
      the new cap.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Tuple

import structlog

from motet_sdk.bundle_types import TYPE_MCP, TYPE_TOOLS
from motet_sdk.seat_resources import (
    DEFAULT_MAX_SEATS, MAX_SEATS_KEY, MIN_SIZE_KEY, PACKAGE_SIZE_CLASSES, PLATFORM_MAX_SIZE, PUBLISHER_MAX_SEATS,
    TYPE_SIZE_CLASSES, default_size, size_rank,
)

from motet.core.distributed.seats.seat_budget import tier_values

logger = structlog.get_logger(__name__)

SIZE_KEY = "size_class"
COUNT_KEY = "count"
ENV_PLAN_MAX_SIZE = "MOTET_PLAN_MAX_SIZE_CLASS"
ENV_PLAN_MAX_SEATS = "MOTET_PLAN_MAX_PACKAGE_SEATS"
DEFAULT_PLAN_MAX_SIZE = "large"
DEFAULT_PLAN_MAX_SEATS = PUBLISHER_MAX_SEATS


@dataclass(frozen=True)
class PlanCaps:
    """The largest class and the most seats per package an organization may choose."""

    max_size: str = DEFAULT_PLAN_MAX_SIZE
    max_seats: int = DEFAULT_PLAN_MAX_SEATS


def plan_caps(tenant_id: str, *, domain: Any = None) -> PlanCaps:
    """The tenant's caps: its domain's override, else its tier's setting, else ``large`` and four seats."""
    if domain is None:
        from motet.core.tenancy.tenant_domains import get_tenant_domain

        domain = get_tenant_domain(tenant_id)
    tier = str(getattr(domain, "tier", "") or "standard")
    size = str(getattr(domain, "max_size_class", "") or "") or tier_values(ENV_PLAN_MAX_SIZE).get(tier, "")
    if size not in PACKAGE_SIZE_CLASSES:
        size = DEFAULT_PLAN_MAX_SIZE
    seats = int(getattr(domain, "max_package_seats", 0) or 0)
    if seats <= 0:
        try:
            seats = int(tier_values(ENV_PLAN_MAX_SEATS).get(tier, "") or DEFAULT_PLAN_MAX_SEATS)
        except ValueError:
            seats = DEFAULT_PLAN_MAX_SEATS
    return PlanCaps(max_size=size, max_seats=max(seats, 1))


def plan_tiers() -> List[str]:
    """The tiers the operator's plan settings name, ``standard`` always among them, sorted."""
    from motet.core.distributed.seats.seat_budget import ENV_BUDGET_BY_TIER

    named = {"standard"}
    for env_name in (ENV_BUDGET_BY_TIER, ENV_PLAN_MAX_SIZE, ENV_PLAN_MAX_SEATS):
        named.update(tier_values(env_name))
    return sorted(named)


def tier_plan(tier: str) -> Dict[str, Any]:
    """What a tier gives an organization with no override of its own: its seat budget in GiB, largest class and
    most seats per package (a tier no setting names gets 16 GiB, ``large`` and 4)."""
    from types import SimpleNamespace

    blank = SimpleNamespace(tier=str(tier or "").strip() or "standard", seat_budget_gib=0, max_size_class="",
                            max_package_seats=0)
    return plan_values(blank)


def plan_values(domain: Any) -> Dict[str, Any]:
    """An organization's plan as it applies: its overrides, else its tier's values (``tier_plan`` for a tier)."""
    from motet.core.distributed.seats.seat_budget import seat_budget_plan_gib

    caps = plan_caps("", domain=domain)
    return {
        "tier": str(getattr(domain, "tier", "") or "standard"),
        "seat_budget_gib": seat_budget_plan_gib(domain),
        "max_size_class": caps.max_size,
        "max_package_seats": caps.max_seats,
    }


def _article(kind: str) -> str:
    """'an' before a type read aloud with a vowel sound (an mcp, an app), else 'a'."""
    return "an" if kind[:1] in ("a", "e", "i", "o", "m") else "a"


def _resources(catalog: Mapping[str, Any]) -> Mapping[str, Any]:
    raw = catalog.get("resources")
    return raw if isinstance(raw, Mapping) else {}


def _type(catalog: Mapping[str, Any]) -> str:
    """The version's bundle type (``tools``, ``skills``, ``mcp``, ``app``) as its catalog records it."""
    return str(catalog.get("type") or "")


def min_size(catalog: Mapping[str, Any]) -> str:
    """The version's ``resources.min_size``; "" for none."""
    return str(_resources(catalog).get(MIN_SIZE_KEY) or "")


def max_seats(catalog: Mapping[str, Any]) -> int:
    """The most seats a tools version may run on (its ``resources.max_seats``, 1 when it names none); 0 for other types."""
    if _type(catalog) != TYPE_TOOLS:
        return 0
    seats = _resources(catalog).get(MAX_SEATS_KEY)
    return seats if isinstance(seats, int) and not isinstance(seats, bool) and seats >= 1 else DEFAULT_MAX_SEATS


def runnable_classes(kind: str) -> Tuple[str, ...]:
    """The classes a type's seats run in on this stack: a tools bundle's are those the operator offers bundle seats (``MOTET_FC_BUNDLE_CLASSES``)."""
    allowed = TYPE_SIZE_CLASSES.get(kind, ())
    if kind == TYPE_TOOLS:
        from motet.core.distributed.seats.roles import offered_bundle_classes

        offered = offered_bundle_classes()
        return tuple(c for c in allowed if c in offered)
    return allowed


def effective_seat_size(catalog: Mapping[str, Any], seats: Optional[Mapping[str, Any]] = None) -> str:
    """The class a version's seats run in for an install with ``seats``: its chosen class when it is one the type runs in and not below the minimum, else the type's default raised to the minimum; "" for an app."""
    kind = _type(catalog)
    if kind not in TYPE_SIZE_CLASSES:
        return ""
    floor = default_size(kind, min_size(catalog))
    chosen = str((seats or {}).get(SIZE_KEY) or "")
    if chosen in TYPE_SIZE_CLASSES[kind] and size_rank(chosen) >= size_rank(floor):
        return chosen
    return floor


def effective_seat_count(catalog: Mapping[str, Any], seats: Optional[Mapping[str, Any]] = None) -> int:
    """How many seats run a tools version for an install with ``seats``: its chosen count up to the version's ``max_seats``, else 1; 0 for other types."""
    most = max_seats(catalog)
    if most == 0:
        return 0
    chosen = (seats or {}).get(COUNT_KEY)
    count = chosen if isinstance(chosen, int) and not isinstance(chosen, bool) and chosen >= 1 else 1
    return min(count, most)


def settings_problem(catalog: Mapping[str, Any], size_class: Optional[str], count: Optional[int],
                     caps: PlanCaps) -> str:
    """Why an organization may not run a version at ``size_class`` on ``count`` seats; "" when it may.

    ``None`` leaves that part to the platform. The class must be one the
    type runs in, at or above the version's minimum and at or below the
    plan's largest; the count is for a tools version only, from 1 up to
    the lesser of its ``max_seats`` and the plan's most.
    """
    kind = _type(catalog)
    if kind not in TYPE_SIZE_CLASSES:
        if size_class or count:
            return f"an {kind or 'untyped'} bundle has no seats to size"
        return ""
    if size_class:
        allowed = TYPE_SIZE_CLASSES[kind]
        if size_class not in allowed:
            return f"{_article(kind)} {kind} bundle runs in {', '.join(allowed)}, not {size_class!r}"
        floor = min_size(catalog)
        if floor and size_rank(size_class) < size_rank(floor):
            return f"its publisher says it needs at least {floor!r}; {size_class!r} is smaller"
        if size_rank(size_class) > size_rank(caps.max_size):
            return f"{size_class!r} is above {caps.max_size!r}, the largest your plan allows"
        runnable = runnable_classes(kind)
        if size_class not in runnable:
            return f"this stack runs {kind} bundles in {', '.join(runnable)}, not {size_class!r}"
    if count is not None:
        if kind != TYPE_TOOLS:
            return f"{_article(kind)} {kind} bundle runs on one seat at a time; only a tools bundle takes a seat count"
        if count < 1:
            return "the seat count is 1 or more"
        most = max_seats(catalog)
        if count > most:
            return f"its publisher allows at most {most} seat{'s' if most != 1 else ''}"
        if count > caps.max_seats:
            return f"{count} seats is above {caps.max_seats}, the most your plan allows per package"
    if not size_class and min_size(catalog) and size_rank(min_size(catalog)) > size_rank(caps.max_size):
        return f"its publisher says it needs at least {min_size(catalog)!r}, above {caps.max_size!r}, the largest your plan allows"
    return ""


def seats_setting(size_class: Optional[str], count: Optional[int]) -> Dict[str, Any]:
    """The ``InstallRecord.seats`` value for a choice; parts left to the platform are left out."""
    out: Dict[str, Any] = {}
    if size_class:
        out[SIZE_KEY] = size_class
    if count is not None:
        out[COUNT_KEY] = int(count)
    return out


def installed_catalog(redis_client: Any, tenant_id: str, bundle_id: str, *, fallback: bool = True) -> Any:
    """``(install, catalog)`` of the version ``tenant_id`` runs of ``bundle_id``; ``(None, None)`` when it runs none.

    The catalog is the tenant's copy of the version, else (``fallback``)
    its publisher's; None when neither holds it. This is the one reader of
    an install's catalog: seats, workspaces, dependencies and namespaces.
    """
    from motet.core.bundles import bundle_registry as registry

    install = registry.get_install(redis_client, tenant_id, bundle_id)
    if install is None:
        return None, None
    package = registry.get_package(redis_client, tenant_id, bundle_id, install.bundle_version)
    if package is None and fallback:
        package = registry.get_package(redis_client, install.publisher, bundle_id, install.bundle_version)
    return install, (dict(package.catalog or {}) if package is not None else None)


def installed_seat_size(redis_client: Any, tenant_id: str, bundle_id: str, *, of_type: str = "") -> str:
    """The class ``tenant_id``'s install of ``bundle_id`` runs in; "" when it runs none (or, with ``of_type``, when
    the version it runs is another type)."""
    install, catalog = installed_catalog(redis_client, tenant_id, bundle_id)
    if install is None or catalog is None or (of_type and _type(catalog) != of_type):
        return ""
    return effective_seat_size(catalog, install.seats)


def installed_seat_count(redis_client: Any, tenant_id: str, bundle_id: str) -> int:
    """How many seats ``tenant_id``'s install of a tools bundle ``bundle_id`` runs; 1 when it names none or runs none."""
    install, catalog = installed_catalog(redis_client, tenant_id, bundle_id)
    if install is None or catalog is None:
        return 1
    return max(1, effective_seat_count(catalog, install.seats))


def classes_within(kind: str, floor: str, caps: PlanCaps) -> List[str]:
    """The classes a ``kind`` bundle may run in for an organization: those this stack runs, from ``floor`` (the
    version's minimum, else the type's default) up to the plan's largest."""
    lowest = default_size(kind, floor)
    return [c for c in runnable_classes(kind) if size_rank(lowest) <= size_rank(c) <= size_rank(caps.max_size)]


def mcp_plan_caps(tenant_id: str) -> PlanCaps:
    """The caps an organization's MCP servers' seats are held to: its plan's (``plan_caps``); the platform's own
    servers are held to no plan, only to the largest class a publisher may ask for."""
    from motet.core.distributed.tenant_keys import is_platform_tenant_id

    if is_platform_tenant_id(tenant_id):
        return PlanCaps(max_size=PLATFORM_MAX_SIZE)
    return plan_caps(tenant_id)


def mcp_size_choice(tenant_id: str, floor: str = "", *, caps: Optional[PlanCaps] = None) -> Dict[str, Any]:
    """The MCP seat classes ``tenant_id`` may choose at or above ``floor`` (``size_classes``) and its plan's largest
    class (``plan_max_size_class``), as the tenant-server and gallery listings show them."""
    held = caps or mcp_plan_caps(tenant_id)
    return {"size_classes": classes_within(TYPE_MCP, floor, held), "plan_max_size_class": held.max_size}


def own_mcp_server_problem(redis_client: Any, tenant_id: str, server_id: str, size_class: str) -> str:
    """Why an organization's own MCP server may not run in ``size_class`` ("" when it may): one MCP seats do not
    run in, or one above its plan's largest. The class the installed version already runs in is kept, never
    refused: a lowered plan holds the next change, not what runs."""
    problem = settings_problem({"type": TYPE_MCP}, size_class or None, None, mcp_plan_caps(tenant_id))
    if problem and size_class and size_class == installed_seat_size(redis_client, tenant_id, server_id,
                                                                    of_type=TYPE_MCP):
        return ""
    return problem


def seats_view(catalog: Mapping[str, Any], seats: Optional[Mapping[str, Any]], caps: PlanCaps) -> Optional[Dict[str, Any]]:
    """What the install screen and listings show: the class and count that run, the choice, the minimum and the caps; None for an app."""
    kind = _type(catalog)
    if kind not in TYPE_SIZE_CLASSES:
        return None
    allowed = classes_within(kind, min_size(catalog), caps)
    view: Dict[str, Any] = {
        "size_class": effective_seat_size(catalog, seats),
        "chosen_size_class": str((seats or {}).get(SIZE_KEY) or ""),
        "min_size": min_size(catalog),
        "size_classes": allowed,
        "plan_max_size_class": caps.max_size,
    }
    if kind == TYPE_TOOLS:
        view.update(count=effective_seat_count(catalog, seats), chosen_count=(seats or {}).get(COUNT_KEY),
                    max_seats=min(max_seats(catalog), caps.max_seats))
    return view


NEAR_LIMIT = 0.9


def size_suggestion(role: str, size_class: str, peak_mib: Optional[int], oom_kills: int) -> Optional[Dict[str, Any]]:
    """Whether a package's seats need a larger class, from what its runs used; None when they fit.

    ``out_of_memory`` when its runs were killed for memory, ``near_limit``
    when the largest peak reached 90% of what the seat's code may use (a
    bundle seat's process limit, the class less the runtime's reserve; the
    class otherwise). ``raise_to`` is the next package class ("" at the
    largest). ``percent`` is the peak against that limit.
    """
    from motet.core.distributed.seats.roles import SIZE_CLASSES, bundle_process_memory_mib

    size = SIZE_CLASSES.get(size_class or "")
    if size is None:
        return None
    limit = bundle_process_memory_mib(size_class) if role == "bundle" else size.mem_mib
    percent = round(100 * peak_mib / limit) if peak_mib and limit else None
    if oom_kills > 0:
        reason = "out_of_memory"
    elif percent is not None and percent >= NEAR_LIMIT * 100:
        reason = "near_limit"
    else:
        return None
    rank = size_rank(size_class)
    larger = PACKAGE_SIZE_CLASSES[rank + 1] if 0 <= rank < len(PACKAGE_SIZE_CLASSES) - 1 else ""
    return {"reason": reason, "raise_to": larger, "percent": percent, "oom_kills": int(oom_kills),
            "size_class": size_class}


__all__ = [
    "COUNT_KEY", "DEFAULT_PLAN_MAX_SEATS", "DEFAULT_PLAN_MAX_SIZE", "ENV_PLAN_MAX_SEATS", "ENV_PLAN_MAX_SIZE",
    "PlanCaps", "SIZE_KEY", "classes_within", "effective_seat_count", "effective_seat_size", "installed_catalog",
    "installed_seat_count", "installed_seat_size", "max_seats", "mcp_plan_caps", "mcp_size_choice", "min_size",
    "own_mcp_server_problem", "plan_caps", "seats_setting", "seats_view", "settings_problem", "size_suggestion",
]
