"""
Motet - Tenant Routing Filters

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-21

Description:
    Tenant routing filters for the Motet distributed framework.

    ``TenantDomainFilter`` keeps every command in its own pool, fail-closed:
    a product tenant's command routes only to workers advertising
    ``assigned_tenant_id == tenant`` (that tenant's seats), never onto the
    platform pool or another tenant. Platform work routes only to platform
    workers. Blank warm-checkout-pool workers (``unassigned``) and rows
    with no assignment are never selected. The catalog tenant ``platform``
    is the platform's own tenant (same slug as the worker assignment).
    Commands that carry it route as platform work.

Dependencies:
    - typing: Type hints and annotations
    - Base interfaces and implementations

Usage:
    from motet.core.workers.routing.filters.tenant import TenantDomainFilter

    domain_filter = TenantDomainFilter()
    eligible = domain_filter.filter_workers(workers, context)

Notes:
    - ``worker_eligible_for_tenant`` is the pure decision function shared with
      the resume sweeper's fallback worker scan.
    - ``platform`` (catalog tenant and assignment) is operator work.
    - A tenant's seat requests (``SEAT_REQUEST_COMMANDS``: wake, MCP server
      seat ensure, the announcement of an MCP server's changed tools, workspace seat ensure/release, schedule create, change and list,
      and cost reports) addressed to the platform role skip the tenant check;
      a platform worker runs them for that tenant only.
    - The filter does not judge whether a seat still runs: the roster
      publisher leaves out a dead minted seat
      (``tenant_roster.is_ghost_row``), and a waiting caller pulls back a
      command sent to one (``command_reclaim.target_unroutable``).
"""


from typing import Dict, List, Any, Optional

from motet.core.distributed.tenant_keys import PLATFORM_TENANT_ID, is_platform_tenant_id, normalize_tenant_id

from .base import WorkerFilter

# Reserved assignment values (see motet.core.workers.worker_assignment).
_PLATFORM = PLATFORM_TENANT_ID
_UNASSIGNED = "unassigned"


def worker_eligible_for_tenant(assigned_tenant_id: Optional[str], tenant_id: Optional[str]) -> bool:
    """
    Fail-closed tenant eligibility for one worker (ADR-0151).

    Rules:
    - A worker assigned to tenant T serves only tenant T's commands.
    - ``platform`` workers serve platform work only, never a product
      tenant's commands.
    - The platform's own tenant ``platform`` routes like a command with
      no tenant id: platform work.
    - ``unassigned`` (blank checkout-pool) workers, and a row with no
      assignment, are never eligible.
    """
    assigned = normalize_tenant_id(assigned_tenant_id) or None
    if assigned is None or assigned == _UNASSIGNED:
        return False
    tenant = normalize_tenant_id(tenant_id) or None
    if tenant is None or is_platform_tenant_id(tenant):
        # Platform/system/operator command: keep it off product tenant pools.
        return assigned == _PLATFORM
    return assigned == tenant


# Commands whose explicit target is, by design, a worker outside the caller's
# tenant pool: claiming a *blank* (unassigned) seat is platform work aimed at
# a worker no tenant filter would ever admit. They are exempt from the tenant
# check when they run as the platform tenant, or when the platform sends
# them under the tenant being claimed (a leased seat answers only under
# its own tenant): the router is then in a process that serves the whole
# fleet, which a tenant's seat never is.
PLATFORM_TARGETING_COMMANDS = frozenset({"core.claim_tenant_worker"})
# Requests a tenant's seat makes of the platform role under its own tenant:
# a platform worker runs them for that tenant only
# (``motet.core.tenancy.caller.require_platform_or_seat_of``): seats, and
# the schedules the platform worker holds, and shelved conversations (their
# rows are in Postgres, which seats cannot reach), and a waiting message's
# turn (its user grant, which seats cannot sign). And a platform admin's read from
# ``operator``'s seat (``core.admin_read``, ``require_operator_admin``).
SEAT_REQUEST_COMMANDS = frozenset({
    "core.ensure_tenant_seat",
    "core.ensure_bundle_seat",
    "core.ensure_media_seat",
    "core.ensure_device_broker_seat",
    "core.ensure_mcp_server_seat",
    "core.announce_mcp_tools_changed",
    "core.ensure_workspace_seat",
    "core.release_workspace_seat",
    "core.discard_workspace_seat",
    "core.discard_conversation_workspaces",
    "core.schedule",
    "core.schedule_change",
    "core.schedule_list",
    "core.admin_read",
    "core.conversation_unshelve",
    "core.conversation_shelf_page",
    "core.conversation_shelf_search",
    "core.conversation_older_search",
    "core.conversation_turn_start",
})


def explicit_target_exempt(context: Any) -> bool:
    """May this command's explicit ``target_worker_id`` skip tenant filtering?

    Only control-plane traffic may pin a worker outside its own pool, and
    control-plane traffic runs as the platform tenant: a command of the
    platform component, one aimed at the lifecycle worker itself, or a
    platform claim of a blank seat (under the platform tenant, or under the
    claimed tenant when a whole-fleet process routes it). A product-tenant
    command keeps the tenant check whatever it names: pinning the lifecycle
    worker, or naming a platform command, does not take it out of its own
    pool (the deploy commands run there and check nothing themselves).
    """
    tenant = normalize_tenant_id(getattr(context, "tenant_id", None))
    command_type = str(getattr(context, "command_type", "") or "")
    target = getattr(context, "target_worker_id", None)
    if tenant and not is_platform_tenant_id(tenant):
        # The exceptions: a tenant's seat request pinned to the platform
        # worker, and the platform's own claim sent under the claimed tenant.
        if command_type in PLATFORM_TARGETING_COMMANDS and target and _router_serves_whole_fleet():
            return True
        return is_platform_seat_request(command_type, target)
    from motet.core.workers.components import PLATFORM

    if getattr(context, "component", None) == PLATFORM:
        return True
    if target and target == _platform_target():
        return True
    if command_type in PLATFORM_TARGETING_COMMANDS:
        return True
    return False


def _router_serves_whole_fleet() -> bool:
    from motet.core.workers.worker_assignment import serves_whole_fleet

    return serves_whole_fleet()


def _platform_target() -> str:
    from motet.core.workers.worker_utils import PLATFORM_TARGET

    return PLATFORM_TARGET


def is_platform_seat_request(command_type: Optional[str], target_worker_id: Optional[str]) -> bool:
    """A tenant's seat request (``SEAT_REQUEST_COMMANDS``) addressed to the platform role."""
    return command_type in SEAT_REQUEST_COMMANDS and target_worker_id == _platform_target()


class TenantDomainFilter(WorkerFilter):
    """
    Enforce tenant compute domain isolation on the routing worker set.

    Every worker is checked with ``worker_eligible_for_tenant``; the
    result is fail-closed — an empty list (which a wake can answer) rather
    than spill onto platform or another tenant's pool.

    An explicit ``target_worker_id`` does not bypass the check unless
    ``explicit_target_exempt`` says the command is control-plane work: a
    product-tenant caller that pins another tenant's worker (for example
    through a schedule) gets an empty set, not that worker.
    """

    def filter_workers(
        self,
        workers: List[Dict[str, Any]],
        context: Any,
    ) -> List[Dict[str, Any]]:
        if not workers:
            return []

        # Explicit worker targeting is honored as-is only for control-plane
        # operations (bundle reload fan-out, lifecycle probes, blank claims);
        # every other pinned command still has to land in its own tenant pool.
        explicit = getattr(context, "target_worker_id", None) or getattr(
            context, "require_specific_worker", False
        )
        if explicit and explicit_target_exempt(context):
            return workers

        tenant_id = getattr(context, "tenant_id", None)
        return [w for w in workers if worker_eligible_for_tenant(w.get("assigned_tenant_id"), tenant_id)]
