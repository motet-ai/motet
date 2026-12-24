"""
Motet - Tenants / Projects Catalog CLI

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-18

Description:
    CLI for the tenant and project catalog and tenant compute domains.
    Calls /api/v1/tenants.

Dependencies:
    - click: CLI framework
    - motet_sdk.cli._api / _auth: HTTP helpers
    - motet_sdk.cli._output: --json and the failure contract

Usage:
    motet tenants list --include-projects
    motet tenants create acme --name "Acme Corp"           # with the starter MCP servers
    motet tenants create lab --no-starter-servers
    motet tenants create newco --admin-email ada@newco.example   # its first admin is invited
    motet tenants get acme --include-projects
    motet tenants update acme --name "Acme Corporation"
    motet tenants update acme --status disabled
    motet tenants admin-data-access acme off --reason "Works council agreement"
    motet tenants rotate-key acme --reason yearly                  # the platform role
    motet tenants rotate-key acme --emergency --reason "suspected leak"
    motet tenants workspace-storage acme 10
    motet tenants seat-budget acme
    motet tenants seat-budget acme 12
    motet tenants plans
    motet tenants plan acme
    motet tenants plan acme --seat-budget-gib 32 --max-size-class xlarge
    motet tenants plan acme --tier pro --seat-budget-gib 0 --max-size-class default   # the pro tier's
    motet tenants plan acme --schedules-per-person 100          # raise a schedule cap (the platform role)
    motet tenants schedule-limits acme --per-person 20          # the organization's own lower limit
    motet tenants workspace-retire-max acme 180
    motet tenants audit-retention acme 180                     # 0 for the platform's default
    motet tenants keep-awake acme --off
    motet tenants keep-awake acme --on --cap-hours 12
    motet tenants delete acme
    motet tenants ensure-defaults
    motet tenants projects list acme
    motet tenants projects create acme research --name Research
    motet tenants projects delete acme research                # disabled first; purges what it holds
    motet tenants domain list --include-workers
    motet tenants domain provision acme --desired-workers 2 --workspace-storage-gib 40
    motet tenants domain provision acme --max-size-class large --max-package-seats 4 --seat-budget-gib 24
    motet tenants domain get acme --include-workers
    motet tenants domain delete acme

Notes:
    - Mutations require an admin-authenticated API session
    - A project is a unit inside an organization (tenant) that separates
      data and credentials; every tenant has the project ``default``
    - A provisioned compute domain routes the tenant's commands fail-closed
      to its dedicated workers (claim workers with ``motet workers claim``)
    - ``plan`` changes only an organization's plan (tier, seat budget,
      largest size class, seats per package); ``domain provision`` also
      re-states the tier, worker count, slots and request budget, so a
      value it is not given goes back to its default
"""

from __future__ import annotations

from typing import Any, Dict, Optional

import click

from ._api import api_request, api_url_option, normalize_base_url
from ._auth import get_api_headers
from ._output import emit_json, json_flag, json_option

API_TIMEOUT = 30
# A delete stops seats and forgets snapshots on every host.
DELETE_TIMEOUT = 660


def _base(api_url: str) -> str:
    return normalize_base_url(api_url)


@click.group("tenants")
def tenants_group() -> None:
    """Tenant and project catalog (API: /api/v1/tenants)."""
    pass


@tenants_group.command("list")
@click.option(
    "--include-projects",
    is_flag=True,
    help="Nest projects under each tenant",
)
@click.option(
    "--status",
    "status_filter",
    type=click.Choice(["active", "disabled"], case_sensitive=False),
    help="Filter by status",
)
@json_option(help="Print raw JSON")
@api_url_option()
def list_tenants(
    include_projects: bool,
    status_filter: Optional[str],
    as_json: bool,
    api_url: str,
) -> None:
    """List tenants visible to the current principal."""
    params: Dict[str, Any] = {}
    if include_projects:
        params["include_projects"] = "true"
    if status_filter:
        params["status"] = status_filter
    response = api_request(
        "GET",
        f"{_base(api_url)}/api/v1/tenants",
        headers=get_api_headers(),
        params=params,
        timeout=API_TIMEOUT,
    )
    data = response.json()
    if as_json:
        emit_json(data)
        return

    tenants = data.get("tenants") or []
    can_all = data.get("is_platform_admin")
    click.echo(f"Tenants ({len(tenants)})  is_platform_admin={can_all}")
    if not tenants:
        return
    for tenant in tenants:
        click.echo(
            f"  {tenant['id']}: {tenant.get('name')} [{tenant.get('status')}]"
        )
        for project in tenant.get("projects") or []:
            click.echo(
                f"    - {project['id']}: {project.get('name')} [{project.get('status')}]"
            )


@tenants_group.command("create")
@click.argument("tenant_id")
@click.option("--name", help="Display name (defaults to id)")
@click.option("--description", help="Optional description")
@click.option(
    "--status",
    "status_value",
    type=click.Choice(["active", "disabled"], case_sensitive=False),
    default="active",
    show_default=True,
)
@click.option("--starter-server", "starter_servers", multiple=True, metavar="SERVER",
              help="An MCP server to start with (repeat); the starter set (google_workspace, playwright) when omitted")
@click.option("--no-starter-servers", is_flag=True, help="Start with no MCP servers")
@click.option("--admin-email", default=None, metavar="EMAIL",
              help="The organization's first admin: mailed an invitation and made its admin on accepting")
@api_url_option()
def create_tenant(
    tenant_id: str,
    name: Optional[str],
    description: Optional[str],
    status_value: str,
    starter_servers: tuple,
    no_starter_servers: bool,
    admin_email: Optional[str],
    api_url: str,
) -> None:
    """Create a tenant: its catalog entry, its organization in the identity provider, its first admin's
    invitation (--admin-email), and its starter MCP servers with their first review."""
    payload: Dict[str, Any] = {"id": tenant_id, "status": status_value}
    if admin_email:
        payload["admin_email"] = admin_email
    if name is not None:
        payload["name"] = name
    if description is not None:
        payload["description"] = description
    if no_starter_servers:
        payload["starter_servers"] = []
    elif starter_servers:
        payload["starter_servers"] = list(starter_servers)
    response = api_request(
        "POST",
        f"{_base(api_url)}/api/v1/tenants",
        headers=get_api_headers(),
        json=payload,
        timeout=API_TIMEOUT,
    )
    click.echo(f"Created tenant '{tenant_id}'")
    emit_json(response.json())


@tenants_group.command("get")
@click.argument("tenant_id")
@click.option("--include-projects", is_flag=True, help="Include nested projects")
@json_flag()
@api_url_option()
def get_tenant(tenant_id: str, include_projects: bool, api_url: str) -> None:
    """Get one tenant."""
    params = {"include_projects": "true"} if include_projects else None
    response = api_request(
        "GET",
        f"{_base(api_url)}/api/v1/tenants/{tenant_id}",
        headers=get_api_headers(),
        params=params,
        timeout=API_TIMEOUT,
    )
    emit_json(response.json())


@tenants_group.command("update")
@click.argument("tenant_id")
@click.option("--name", help="Display name")
@click.option("--description", help="Description")
@click.option(
    "--status",
    "status_value",
    type=click.Choice(["active", "disabled"], case_sensitive=False),
    help="disabled refuses the tenant's sign-ins and work and releases its seats; active restores it",
)
@api_url_option()
def update_tenant(
    tenant_id: str,
    name: Optional[str],
    description: Optional[str],
    status_value: Optional[str],
    api_url: str,
) -> None:
    """Update a tenant catalog entry."""
    payload: Dict[str, Any] = {}
    if name is not None:
        payload["name"] = name
    if description is not None:
        payload["description"] = description
    if status_value is not None:
        payload["status"] = status_value
    if not payload:
        raise click.UsageError("Provide at least one of --name, --description, --status")
    response = api_request(
        "PATCH",
        f"{_base(api_url)}/api/v1/tenants/{tenant_id}",
        headers=get_api_headers(),
        json=payload,
        timeout=API_TIMEOUT,
    )
    click.echo(f"Updated tenant '{tenant_id}'")
    emit_json(response.json())


@tenants_group.command("admin-data-access")
@click.argument("tenant_id")
@click.argument("setting", type=click.Choice(["with_reason", "off"]))
@click.option("--reason", required=True, help="Why (5-500 characters), kept on the Audit row")
@api_url_option()
def set_admin_data_access(tenant_id: str, setting: str, reason: str, api_url: str) -> None:
    """Set whether the organization's admins may read members' private data (with_reason) or not (off)."""
    response = api_request(
        "PUT",
        f"{_base(api_url)}/api/v1/tenants/{tenant_id}/admin-data-access",
        headers=get_api_headers(),
        json={"admin_data_access": setting, "reason": reason},
        timeout=API_TIMEOUT,
    )
    click.echo(f"Admin data access in '{tenant_id}': {response.json().get('admin_data_access')}")


@tenants_group.command("rotate-key")
@click.argument("tenant_id")
@click.option("--reason", required=True, help="Why: a yearly rotation, a change of who has production access, the "
                                              "customer's request, a suspected leak (kept on the organization's Audit record)")
@click.option("--emergency", is_flag=True, default=False,
              help="Also move the organization's search and workspace authority to the new key: its seats are "
                   "released and its search re-keyed before any starts again (an outage of that organization). "
                   "Run again after a re-key that did not finish, it finishes it and makes no key")
@click.option("--timeout-seconds", type=click.IntRange(min=30, max=3600), default=1800, show_default=True,
              help="Seconds to wait for the rotation")
@api_url_option()
def rotate_key(tenant_id: str, reason: str, emergency: bool, timeout_seconds: int, api_url: str) -> None:
    """Rotate the organization's encryption key (the platform role); the replaced key stays readable."""
    response = api_request(
        "POST",
        f"{_base(api_url)}/api/v1/tenants/{tenant_id}/key/rotate",
        headers=get_api_headers(),
        json={"emergency": emergency, "reason": reason, "timeout_seconds": timeout_seconds},
        timeout=timeout_seconds + 30,
    )
    report = response.json()
    if report.get("resumed"):
        click.echo(f"Finished the re-key of '{tenant_id}' (no new key): key version {report.get('version')}, "
                   f"search on version {report.get('derivation_version')} ({report.get('seconds')} s)")
    else:
        kind = "Emergency rotation" if report.get("emergency") else "Rotated"
        click.echo(f"{kind} of '{tenant_id}': key version {report.get('previous_version')} -> "
                   f"{report.get('version')}, search on version {report.get('derivation_version')} "
                   f"({report.get('seconds')} s)")
    if report.get("rekey_unfinished"):
        click.echo(f"Re-key not finished: {report['rekey_unfinished']}. Run the emergency rotation again to "
                   "finish it.", err=True)
    emit_json(report)


@tenants_group.command("workspace-storage")
@click.argument("tenant_id")
@click.argument("limit_gib", type=click.IntRange(min=0))
@api_url_option()
def set_workspace_storage(tenant_id: str, limit_gib: int, api_url: str) -> None:
    """Limit the GiB the organization's kept workspaces may use, at most its plan (0 for the plan)."""
    response = api_request(
        "PUT",
        f"{_base(api_url)}/api/v1/tenants/{tenant_id}/workspace-storage",
        headers=get_api_headers(),
        json={"limit_gib": limit_gib},
        timeout=API_TIMEOUT,
    )
    domain = response.json()
    limit = domain.get("workspace_storage_limit_gib") or 0
    click.echo(f"Workspace storage in '{tenant_id}': {f'{limit} GiB' if limit else 'the plan'}")


@tenants_group.command("seat-budget")
@click.argument("tenant_id")
@click.argument("limit_gib", type=click.IntRange(min=0), required=False)
@json_option(help="Print raw JSON")
@api_url_option()
def seat_budget(tenant_id: str, limit_gib: Optional[int], as_json: bool, api_url: str) -> None:
    """Show the organization's seat budget and what holds it; with LIMIT_GIB, limit it, at most its plan (0 for the plan)."""
    if limit_gib is not None:
        response = api_request(
            "PUT",
            f"{_base(api_url)}/api/v1/tenants/{tenant_id}/seat-budget",
            headers=get_api_headers(),
            json={"limit_gib": limit_gib},
            timeout=API_TIMEOUT,
        )
        domain = response.json()
        if as_json:
            emit_json(domain)
            return
        limit = domain.get("seat_budget_limit_gib") or 0
        click.echo(f"Seat budget in '{tenant_id}': {f'{limit} GiB' if limit else 'the plan'}")
        return
    view = api_request(
        "GET",
        f"{_base(api_url)}/api/v1/tenants/{tenant_id}/seats/budget",
        headers=get_api_headers(),
        timeout=API_TIMEOUT,
    ).json()
    if as_json:
        emit_json(view)
        return

    def gib(mib: Optional[int]) -> str:
        return "unknown (its Valkey sleeps)" if mib is None else f"{mib / 1024:g} GiB"

    limit = view.get("limit_gib") or 0
    click.echo(f"Seat budget of '{tenant_id}': {gib(view.get('budget_mib'))}"
               + (f" (its admin's limit; the plan is {view.get('plan_gib')} GiB)" if limit else " (the plan)"))
    click.echo(f"  held now:           {gib(view.get('held_mib'))}")
    click.echo(f"  seats always run:   {gib(view.get('fixed_mib'))}")
    click.echo(f"  Valkey class:       {view.get('valkey_class')}")
    for role, mib in sorted((view.get("by_role") or {}).items()):
        click.echo(f"  {role:<19} {gib(mib)}")
    click.echo(f"  refused, last 7 days: {view.get('refusals_7d', 0)}")


@tenants_group.command("plans")
@json_option(help="Print raw JSON")
@api_url_option()
def plans(as_json: bool, api_url: str) -> None:
    """List every organization's plan as it applies; '*' marks its own value over its tier's (the platform role)."""
    listing = api_request(
        "GET",
        f"{_base(api_url)}/api/v1/tenants/plans",
        headers=get_api_headers(),
        timeout=API_TIMEOUT,
    ).json()
    if as_json:
        emit_json(listing)
        return
    rows = listing.get("plans") or []
    if not rows:
        click.echo("No organization has a compute domain.")
        return
    def mark(value: Any, own: Any) -> str:
        return f"{value}{'*' if own else ''}"

    click.echo(f"{'ORGANIZATION':<20} {'TIER':<12} {'SEAT BUDGET':<14} {'LARGEST':<10} {'SEATS/PACKAGE':<14} ADMIN LIMIT")
    for row in rows:
        applies = row.get("applies") or {}
        limit = row.get("seat_budget_limit_gib") or 0
        click.echo(
            f"{row.get('tenant_id', ''):<20} {applies.get('tier', ''):<12} "
            f"{mark(str(applies.get('seat_budget_gib')) + ' GiB', row.get('seat_budget_gib')):<14} "
            f"{mark(applies.get('max_size_class'), row.get('max_size_class')):<10} "
            f"{mark(applies.get('max_package_seats'), row.get('max_package_seats')):<14} "
            f"{f'{limit} GiB' if limit else '-'}"
        )


@tenants_group.command("plan")
@click.argument("tenant_id")
@click.option("--tier", help="The organization's tier, whose plan settings fill every value left at its tier's")
@click.option("--seat-budget-gib", type=click.IntRange(min=0),
              help="GiB its running seats may hold at once (0 = its tier's)")
@click.option("--max-size-class", type=click.Choice(["small", "medium", "large", "xlarge", "default"]),
              help="The largest class it may choose for a package's seats ('default' = its tier's)")
@click.option("--max-package-seats", type=click.IntRange(min=0),
              help="The most seats it may run one package on (0 = its tier's)")
@click.option("--schedules-per-person", type=click.IntRange(min=0),
              help="The most schedules that can still run one person may have (0 = the platform's, 50)")
@click.option("--schedules-per-organization", type=click.IntRange(min=0),
              help="The most schedules that can still run the organization may have (0 = the platform's, 2,000)")
@json_option(help="Print raw JSON")
@api_url_option()
def plan(tenant_id: str, tier: Optional[str], seat_budget_gib: Optional[int], max_size_class: Optional[str],
         max_package_seats: Optional[int], schedules_per_person: Optional[int],
         schedules_per_organization: Optional[int], as_json: bool, api_url: str) -> None:
    """Show the organization's plan; with options, change only those values (the platform role).

    Nothing else on its compute domain moves, unlike ``domain provision``.
    """
    if max_size_class == "default":
        max_size_class = ""
    wanted: Dict[str, Any] = {
        key: value for key, value in (
            ("tier", tier), ("seat_budget_gib", seat_budget_gib), ("max_size_class", max_size_class),
            ("max_package_seats", max_package_seats), ("schedules_per_person", schedules_per_person),
            ("schedules_per_organization", schedules_per_organization),
        ) if value is not None
    }
    response = api_request(
        "PATCH" if wanted else "GET",
        f"{_base(api_url)}/api/v1/tenants/{tenant_id}/plan",
        headers=get_api_headers(),
        timeout=API_TIMEOUT,
        **({"json": wanted} if wanted else {}),
    )
    view = response.json()
    if as_json:
        emit_json(view)
        return
    applies = view.get("applies") or {}

    def own(value: Any, shown: str) -> str:
        return shown if value else "its tier's"

    click.echo(f"Plan of '{tenant_id}': tier {view.get('tier')}")
    click.echo(f"  seat budget:        {applies.get('seat_budget_gib')} GiB ({own(view.get('seat_budget_gib'), 'its own')})")
    click.echo(f"  largest class:      {applies.get('max_size_class')} ({own(view.get('max_size_class'), 'its own')})")
    click.echo(f"  seats per package:  {applies.get('max_package_seats')} ({own(view.get('max_package_seats'), 'its own')})")
    limit = view.get("seat_budget_limit_gib") or 0
    if limit:
        click.echo(f"  its admin's limit:  {limit} GiB")
    click.echo(f"  schedules:          {_caps_line(view.get('schedule_caps') or {})}")
    fixed = view.get("fixed_mib")
    click.echo(f"  seats always run:   {'unknown (its Valkey sleeps)' if fixed is None else f'{fixed / 1024:g} GiB'}")
    for note in view.get("notes") or []:
        click.echo(f"Note: {note}")


def _caps_line(view: Dict[str, Any]) -> str:
    """The schedule caps that apply, with the plan's where the admin's limit is lower."""
    def one(applies: Any, plan_cap: Any, limit: Any) -> str:
        return f"{applies}" + (f" (its admin's limit; the plan's is {plan_cap})" if limit is not None else "")

    return (f"{one(view.get('per_person'), view.get('plan_per_person'), view.get('limit_per_person'))} per person, "
            f"{one(view.get('per_organization'), view.get('plan_per_organization'), view.get('limit_per_organization'))}"
            " in the organization")


@tenants_group.command("schedule-limits")
@click.argument("tenant_id")
@click.option("--per-person", type=click.IntRange(min=0), help="The most schedules a person may have (0 = none)")
@click.option("--per-organization", type=click.IntRange(min=0), help="The most schedules the organization may have")
@json_option(help="Print raw JSON")
@api_url_option()
def schedule_limits(tenant_id: str, per_person: Optional[int], per_organization: Optional[int], as_json: bool,
                    api_url: str) -> None:
    """Limit how many schedules that can still run a person and the organization may have, at most the plan's caps.

    A limit not given is taken off (the plan's cap applies); with neither, both are taken off.
    """
    response = api_request(
        "PUT",
        f"{_base(api_url)}/api/v1/tenants/{tenant_id}/schedule-limits",
        headers=get_api_headers(),
        json={"per_person": per_person, "per_organization": per_organization},
        timeout=API_TIMEOUT,
    )
    view = response.json()
    if as_json:
        emit_json(view)
        return
    click.echo(f"Schedules in '{tenant_id}': {_caps_line(view)}")


@tenants_group.command("workspace-retire-max")
@click.argument("tenant_id")
@click.argument("max_days", type=click.IntRange(min=0))
@api_url_option()
def set_workspace_retire_max(tenant_id: str, max_days: int, api_url: str) -> None:
    """Set the most days a person's own workspace is kept unused, at most the platform's (0 for the platform's)."""
    response = api_request(
        "PUT",
        f"{_base(api_url)}/api/v1/tenants/{tenant_id}/workspace-retire-max",
        headers=get_api_headers(),
        json={"max_days": max_days},
        timeout=API_TIMEOUT,
    )
    days = response.json().get("workspace_retire_max_days") or 0
    click.echo(f"Own workspaces in '{tenant_id}' are kept unused at most {f'{days} days' if days else 'the platform maximum'}")


@tenants_group.command("audit-retention")
@click.argument("tenant_id")
@click.argument("days", type=click.IntRange(min=0))
@api_url_option()
def set_audit_retention(tenant_id: str, days: int, api_url: str) -> None:
    """Set the days the organization's audit rows are kept, 30 to the platform's maximum (0 for the platform's)."""
    response = api_request(
        "PUT",
        f"{_base(api_url)}/api/v1/tenants/{tenant_id}/audit-retention",
        headers=get_api_headers(),
        json={"days": days},
        timeout=API_TIMEOUT,
    )
    kept = response.json().get("audit_retention_days") or 0
    click.echo(f"Audit rows in '{tenant_id}' are kept {f'{kept} days' if kept else 'the platform default'}")


@tenants_group.command("keep-awake")
@click.argument("tenant_id")
@click.option("--on/--off", "enabled", required=True,
              help="Whether people may keep a chat's workspace running while the rest of the organization sleeps")
@click.option("--cap-hours", type=click.IntRange(min=0, max=24), default=0, show_default=True,
              help="The most hours one keep-awake lasts, at most 24; 0 for the default (8)")
@api_url_option()
def set_keep_awake(tenant_id: str, enabled: bool, cap_hours: int, api_url: str) -> None:
    """Set whether people may keep a chat's workspace running, and for at most how many hours."""
    response = api_request(
        "PUT",
        f"{_base(api_url)}/api/v1/tenants/{tenant_id}/keep-awake",
        headers=get_api_headers(),
        json={"enabled": enabled, "cap_hours": cap_hours},
        timeout=API_TIMEOUT,
    )
    body = response.json()
    if not body.get("keep_awake_enabled", True):
        click.echo(f"People in '{tenant_id}' may not keep a workspace running")
        return
    hours = body.get("keep_awake_cap_hours") or 0
    click.echo(f"People in '{tenant_id}' may keep a workspace running for at most "
               f"{f'{hours} hours' if hours else 'the default 8 hours'}")


@tenants_group.command("delete")
@click.argument("tenant_id")
@click.confirmation_option(
    prompt="Delete this disabled tenant everywhere (seats, catalog and vault rows, its encryption key)? This cannot be undone",
)
@api_url_option()
def delete_tenant(tenant_id: str, api_url: str) -> None:
    """Delete a disabled tenant everywhere; its audit record and spend history stay until their retention."""
    response = api_request(
        "DELETE",
        f"{_base(api_url)}/api/v1/tenants/{tenant_id}",
        headers=get_api_headers(),
        timeout=DELETE_TIMEOUT,
    )
    report = response.json()
    click.echo(f"Deleted tenant '{tenant_id}'")
    emit_json(report)
    if report.get("note"):
        click.echo(report["note"])


@tenants_group.command("ensure-defaults")
@api_url_option()
def ensure_defaults(api_url: str) -> None:
    """Idempotently seed platform and acme catalog entries."""
    response = api_request(
        "POST",
        f"{_base(api_url)}/api/v1/tenants/ensure-defaults",
        headers=get_api_headers(),
        timeout=API_TIMEOUT,
    )
    click.echo("Defaults ensured")
    emit_json(response.json())


@tenants_group.group("projects")
def projects_group() -> None:
    """Manage projects under a tenant."""
    pass


@projects_group.command("list")
@click.argument("tenant_id")
@click.option(
    "--status",
    "status_filter",
    type=click.Choice(["active", "disabled"], case_sensitive=False),
)
@json_option(help="Print raw JSON")
@api_url_option()
def list_projects(
    tenant_id: str,
    status_filter: Optional[str],
    as_json: bool,
    api_url: str,
) -> None:
    """List projects for a tenant."""
    params: Dict[str, Any] = {}
    if status_filter:
        params["status"] = status_filter
    response = api_request(
        "GET",
        f"{_base(api_url)}/api/v1/tenants/{tenant_id}/projects",
        headers=get_api_headers(),
        params=params or None,
        timeout=API_TIMEOUT,
    )
    data = response.json()
    if as_json:
        emit_json(data)
        return
    projects = data.get("projects") or []
    click.echo(f"Projects for {tenant_id} ({len(projects)})")
    for project in projects:
        click.echo(
            f"  {project['id']}: {project.get('name')} [{project.get('status')}]"
        )


@projects_group.command("create")
@click.argument("tenant_id")
@click.argument("project_id")
@click.option("--name", help="Display name (defaults to id)")
@click.option("--description", help="Optional description")
@click.option(
    "--status",
    "status_value",
    type=click.Choice(["active", "disabled"], case_sensitive=False),
    default="active",
    show_default=True,
)
@api_url_option()
def create_project(
    tenant_id: str,
    project_id: str,
    name: Optional[str],
    description: Optional[str],
    status_value: str,
    api_url: str,
) -> None:
    """Create a project under a tenant."""
    payload: Dict[str, Any] = {"id": project_id, "status": status_value}
    if name is not None:
        payload["name"] = name
    if description is not None:
        payload["description"] = description
    response = api_request(
        "POST",
        f"{_base(api_url)}/api/v1/tenants/{tenant_id}/projects",
        headers=get_api_headers(),
        json=payload,
        timeout=API_TIMEOUT,
    )
    click.echo(f"Created project '{tenant_id}/{project_id}'")
    emit_json(response.json())


@projects_group.command("get")
@click.argument("tenant_id")
@click.argument("project_id")
@json_flag()
@api_url_option()
def get_project(tenant_id: str, project_id: str, api_url: str) -> None:
    """Get one project."""
    response = api_request(
        "GET",
        f"{_base(api_url)}/api/v1/tenants/{tenant_id}/projects/{project_id}",
        headers=get_api_headers(),
        timeout=API_TIMEOUT,
    )
    emit_json(response.json())


@projects_group.command("update")
@click.argument("tenant_id")
@click.argument("project_id")
@click.option("--name", help="Display name")
@click.option("--description", help="Description")
@click.option(
    "--status",
    "status_value",
    type=click.Choice(["active", "disabled"], case_sensitive=False),
)
@api_url_option()
def update_project(
    tenant_id: str,
    project_id: str,
    name: Optional[str],
    description: Optional[str],
    status_value: Optional[str],
    api_url: str,
) -> None:
    """Update a project catalog entry."""
    payload: Dict[str, Any] = {}
    if name is not None:
        payload["name"] = name
    if description is not None:
        payload["description"] = description
    if status_value is not None:
        payload["status"] = status_value
    if not payload:
        raise click.UsageError("Provide at least one of --name, --description, --status")
    response = api_request(
        "PATCH",
        f"{_base(api_url)}/api/v1/tenants/{tenant_id}/projects/{project_id}",
        headers=get_api_headers(),
        json=payload,
        timeout=API_TIMEOUT,
    )
    click.echo(f"Updated project '{tenant_id}/{project_id}'")
    emit_json(response.json())


@projects_group.command("delete")
@click.argument("tenant_id")
@click.argument("project_id")
@click.confirmation_option(prompt="Delete this disabled project and everything it holds? It cannot be undone")
@json_option(help="Print the report as JSON")
@api_url_option()
def delete_project(tenant_id: str, project_id: str, as_json: bool, api_url: str) -> None:
    """Delete a disabled project and purge what it holds (memory, conversations, files, tokens, settings).

    A step that fails is named and the project stays, disabled: run the command again to finish it.
    """
    report = api_request(
        "DELETE",
        f"{_base(api_url)}/api/v1/tenants/{tenant_id}/projects/{project_id}",
        headers=get_api_headers(),
        timeout=660,
    ).json()
    if as_json:
        emit_json(report)
        return
    if report.get("deleted"):
        click.echo(f"Deleted project '{tenant_id}/{project_id}' and everything it held")
        return
    click.echo(f"Project '{tenant_id}/{project_id}' is not deleted yet; run the command again to finish:", err=True)
    for error in report.get("errors") or []:
        click.echo(f"  {error}", err=True)
    raise SystemExit(1)


@tenants_group.group("domain")
def domain_group() -> None:
    """Tenant compute domains (dedicated worker pools; API: /api/v1/tenants)."""
    pass


def _print_domain_line(domain: Dict[str, Any]) -> None:
    click.echo(
        f"  {domain['tenant_id']}: [{domain.get('status')}] tier={domain.get('tier')} "
        f"workers={domain.get('desired_workers')} slots={domain.get('slots_per_worker')} "
        f"rpm={domain.get('requests_per_minute')}"
    )
    if domain.get("assigned_workers") is not None:
        click.echo(f"    assigned: {', '.join(domain['assigned_workers']) or '(none)'}")


@domain_group.command("list")
@click.option(
    "--include-workers",
    is_flag=True,
    help="Include live assigned worker ids per tenant and the blank pool",
)
@json_option(help="Print raw JSON")
@api_url_option()
def list_domains(include_workers: bool, as_json: bool, api_url: str) -> None:
    """List all provisioned tenant compute domains (admin)."""
    params = {"include_workers": "true"} if include_workers else None
    response = api_request(
        "GET",
        f"{_base(api_url)}/api/v1/tenants/domains",
        headers=get_api_headers(),
        params=params,
        timeout=API_TIMEOUT,
    )
    data = response.json()
    if as_json:
        emit_json(data)
        return
    domains = data.get("domains") or []
    click.echo(f"Tenant compute domains ({data.get('count', len(domains))})")
    for domain in domains:
        _print_domain_line(domain)
    if data.get("blank_pool_workers") is not None:
        click.echo(f"Blank pool: {', '.join(data['blank_pool_workers']) or '(none)'}")


@domain_group.command("get")
@click.argument("tenant_id")
@click.option(
    "--include-workers",
    is_flag=True,
    help="Include live assigned worker ids",
)
@json_flag()
@api_url_option()
def get_domain(tenant_id: str, include_workers: bool, api_url: str) -> None:
    """Get one tenant's compute-domain record."""
    params = {"include_workers": "true"} if include_workers else None
    response = api_request(
        "GET",
        f"{_base(api_url)}/api/v1/tenants/{tenant_id}/domain",
        headers=get_api_headers(),
        params=params,
        timeout=API_TIMEOUT,
    )
    emit_json(response.json())


@domain_group.command("provision")
@click.argument("tenant_id")
@click.option("--tier", default="standard", show_default=True, help="Capacity tier")
@click.option(
    "--desired-workers",
    type=int,
    default=1,
    show_default=True,
    help="Dedicated workers the tenant's pool should run",
)
@click.option(
    "--slots-per-worker",
    type=int,
    default=100,
    show_default=True,
    help="Concurrency slots each tenant worker advertises",
)
@click.option(
    "--requests-per-minute",
    type=int,
    default=0,
    show_default=True,
    help="Tenant-aggregate API request budget per minute (0 disables)",
)
@click.option(
    "--idle-ttl-seconds",
    type=int,
    default=0,
    show_default=True,
    help="Seconds of no commands before the tenant's seats are released (0 = platform default; -1 = never)",
)
@click.option(
    "--audit-retention-days",
    type=click.IntRange(min=0),
    default=None,
    help="Days the tenant's command audit rows are kept (0 = platform default, 365; 30 to the operator maximum; "
         "omitted: unchanged)",
)
@click.option(
    "--seat-log-retention-days",
    type=int,
    default=0,
    show_default=True,
    help="Days the tenant's seat logs are kept (0 = platform default, 14; 3 to 90)",
)
@click.option(
    "--user-grant-mode",
    type=click.Choice(["off", "log", "enforce", "default"]),
    default=None,
    help="User grants for this tenant; 'default' follows the platform's MOTET_USER_GRANT_MODE (omitted: unchanged)",
)
@click.option(
    "--workspace-storage-gib",
    type=click.IntRange(min=0),
    default=None,
    help="GiB the tenant's kept workspaces may use, its plan (0 = platform default, 20; omitted: unchanged)",
)
@click.option(
    "--valkey-keep-awake/--valkey-may-sleep",
    "valkey_keep_awake",
    default=None,
    help="Keep the tenant's own Valkey awake however quiet it is, or let it sleep (omitted: unchanged)",
)
@click.option(
    "--max-size-class",
    type=click.Choice(["small", "medium", "large", "xlarge", "default"]),
    default=None,
    help="The largest size class the tenant may choose for a package's seats; 'default' follows its tier's "
         "(MOTET_PLAN_MAX_SIZE_CLASS; omitted: unchanged)",
)
@click.option(
    "--max-package-seats",
    type=click.IntRange(min=0),
    default=None,
    help="The most seats the tenant may run one package on (0 = its tier's, MOTET_PLAN_MAX_PACKAGE_SEATS; "
         "omitted: unchanged)",
)
@click.option(
    "--seat-budget-gib",
    type=click.IntRange(min=0),
    default=None,
    help="GiB the tenant's running seats may hold at once, its plan (0 = its tier's, MOTET_SEAT_BUDGET_GIB_BY_TIER, "
         "16 by default; omitted: unchanged)",
)
@click.option(
    "--timeout",
    "timeout_seconds",
    type=int,
    default=120,
    show_default=True,
    help="Seconds to wait for provisioning (includes discovery catalog copy)",
)
@api_url_option()
def provision_domain(
    tenant_id: str,
    tier: str,
    desired_workers: int,
    slots_per_worker: int,
    requests_per_minute: int,
    idle_ttl_seconds: int,
    audit_retention_days: Optional[int],
    seat_log_retention_days: int,
    user_grant_mode: Optional[str],
    workspace_storage_gib: Optional[int],
    valkey_keep_awake: Optional[bool],
    max_size_class: Optional[str],
    max_package_seats: Optional[int],
    seat_budget_gib: Optional[int],
    timeout_seconds: int,
    api_url: str,
) -> None:
    """Provision (or refresh) a tenant compute domain (admin).

    Once provisioned, the tenant's commands route fail-closed to its
    assigned workers — claim or start workers for the tenant next
    (motet workers claim).
    """
    payload: Dict[str, Any] = {
        "tier": tier,
        "desired_workers": desired_workers,
        "slots_per_worker": slots_per_worker,
        "requests_per_minute": requests_per_minute,
        "timeout_seconds": timeout_seconds,
    }
    if idle_ttl_seconds:
        payload["idle_ttl_seconds"] = idle_ttl_seconds
    if audit_retention_days is not None:
        payload["audit_retention_days"] = audit_retention_days
    if seat_log_retention_days:
        payload["seat_log_retention_days"] = seat_log_retention_days
    if user_grant_mode is not None:
        payload["user_grant_mode"] = "" if user_grant_mode == "default" else user_grant_mode
    if workspace_storage_gib is not None:
        payload["workspace_storage_gib"] = workspace_storage_gib
    if valkey_keep_awake is not None:
        payload["valkey_keep_awake"] = valkey_keep_awake
    if max_size_class is not None:
        payload["max_size_class"] = "" if max_size_class == "default" else max_size_class
    if max_package_seats is not None:
        payload["max_package_seats"] = max_package_seats
    if seat_budget_gib is not None:
        payload["seat_budget_gib"] = seat_budget_gib
    response = api_request(
        "POST",
        f"{_base(api_url)}/api/v1/tenants/{tenant_id}/domain",
        headers=get_api_headers(),
        json=payload,
        timeout=timeout_seconds + 30,
    )
    click.echo(f"Provisioned compute domain for '{tenant_id}'")
    emit_json(response.json())


@domain_group.command("delete")
@click.argument("tenant_id")
@click.confirmation_option(
    prompt="Delete this compute domain? The tenant returns to shared routing."
)
@api_url_option()
def delete_domain(tenant_id: str, api_url: str) -> None:
    """Delete a tenant's compute-domain record (admin)."""
    api_request(
        "DELETE",
        f"{_base(api_url)}/api/v1/tenants/{tenant_id}/domain",
        headers=get_api_headers(),
        timeout=API_TIMEOUT,
    )
    click.echo(f"Deleted compute domain for '{tenant_id}'")


__all__ = ["tenants_group"]
