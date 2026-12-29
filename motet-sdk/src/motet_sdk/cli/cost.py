"""
Motet - Cost CLI

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-28

Description:
    CLI for cost tracking — calls /api/v1/cost.
    Summary, by-principal, spend per person over a range of days, usage,
    budget get/set, events, and seat time
    (seat-hours, committed GiB-hours, wakes and cold wakes per day, tenant
    and role, and parked workspaces' held storage in GiB-days per day and
    tenant) as tables.

Dependencies:
    - click: CLI framework
    - motet_sdk.cli._auth: get_api_headers
    - motet_sdk.cli._api: api_request, normalize_base_url
    - motet_sdk.cli._output: --json and the failure contract

Usage:
    motet cost summary [--date YYYY-MM-DD] [--tenant-id ...]
    motet cost summary-by-principal [--date ...] [--tenant-id ...]
    motet cost people [--from YYYY-MM-DD] [--to YYYY-MM-DD] [--provider ID] [--principal-id ID] [--all] [--json]
    motet cost usage [--date ...] [--tenant-id ...]
    motet cost budget
    motet cost budget-set [--daily-limit USD] [--monthly-limit USD] [--alert-threshold PCT]
    motet cost events [--count N] [--before ...] [--tenant-id ...]
    motet cost seats [--days 7] [--start YYYY-MM-DD] [--tenant-id ...] [--json]
"""

from __future__ import annotations

from typing import Any, Dict, Optional

from urllib.parse import quote

import click

from ._api import api_request, api_url_option, normalize_base_url
from ._auth import get_api_headers
from ._output import emit_json, json_flag, json_option

API_TIMEOUT = 30


@click.group("cost")
def cost_group() -> None:
    """Cost tracking and budget (API: /api/v1/cost)."""
    pass


@cost_group.command("summary")
@click.option("--date", help="Date YYYY-MM-DD (default: today)")
@click.option("--tenant-id", help="Tenant ID (default: current). Use 'platform' for the platform's own tenant.")
@json_flag()
@api_url_option()
def summary(date: Optional[str], tenant_id: Optional[str], api_url: str) -> None:
    """Daily cost summary (GET /api/v1/cost/summary)."""
    base = normalize_base_url(api_url)
    params = {}
    if date:
        params["date"] = date
    if tenant_id:
        params["tenant_id"] = tenant_id
    r = api_request(
        "GET", f"{base}/api/v1/cost/summary", headers=get_api_headers(), params=params, timeout=API_TIMEOUT
    )
    emit_json(r.json())


@cost_group.command("summary-by-principal")
@click.option("--date", help="Date YYYY-MM-DD (default: today)")
@click.option("--tenant-id", help="Tenant ID (default: current)")
@json_flag()
@api_url_option()
def summary_by_principal(date: Optional[str], tenant_id: Optional[str], api_url: str) -> None:
    """Daily cost by principal (GET /api/v1/cost/summary/by_principal)."""
    base = normalize_base_url(api_url)
    params = {}
    if date:
        params["date"] = date
    if tenant_id:
        params["tenant_id"] = tenant_id
    r = api_request(
        "GET",
        f"{base}/api/v1/cost/summary/by_principal",
        headers=get_api_headers(),
        params=params,
        timeout=API_TIMEOUT,
    )
    emit_json(r.json())


@cost_group.command("people")
@click.option("--from", "from_date", help="First UTC day YYYY-MM-DD (default: today)")
@click.option("--to", "to_date", help="Last UTC day YYYY-MM-DD, included (default: the first day); 31 days at most")
@click.option("--provider", help="Only the people this identity provider signed in")
@click.option("--principal-id", help="Only this person")
@click.option("--limit", type=click.IntRange(1, 500), default=100, show_default=True, help="People a page")
@click.option("--all", "every", is_flag=True, help="Read every page, not only the first")
@click.option("--tenant-id", help="Tenant ID (default: current)")
@json_option(help="Print raw JSON")
@api_url_option()
def people(from_date: Optional[str], to_date: Optional[str], provider: Optional[str], principal_id: Optional[str],
           limit: int, every: bool, tenant_id: Optional[str], as_json: bool, api_url: str) -> None:
    """Spend per person over a range of days (GET /api/v1/cost/people)."""
    base = normalize_base_url(api_url)
    given = {"from": from_date, "to": to_date, "provider": provider, "principal_id": principal_id,
             "tenant_id": tenant_id}
    params: Dict[str, Any] = {name: value for name, value in given.items() if value}
    params["limit"] = str(limit)
    rows: list = []
    data: Dict[str, Any] = {}
    while True:
        data = api_request("GET", f"{base}/api/v1/cost/people", headers=get_api_headers(), params=dict(params),
                           timeout=API_TIMEOUT).json()
        rows.extend(data.get("people") or [])
        cursor = data.get("next_cursor")
        if not every or not cursor:
            break
        params["cursor"] = cursor
    if as_json:
        emit_json({**data, "people": rows})
        return
    click.echo(f"Spend per person in {data.get('tenant_id')}, {data.get('from')} to {data.get('to')} (UTC): "
               f"{len(rows)} of {data.get('total_people', len(rows))} people, "
               f"${float(data.get('total_cost_usd') or 0):,.4f} in {data.get('total_requests', 0)} calls")
    for row in rows:
        unpriced = f", {row['unpriced_requests']} unpriced" if row.get("unpriced_requests") else ""
        click.echo(f"  • {row.get('principal_id')}: ${float(row.get('cost_usd') or 0):,.4f}, "
                   f"{row.get('requests', 0)} calls{unpriced}, {row.get('total_tokens', 0):,} tokens")
    if data.get("next_cursor"):
        click.echo("More people follow: use --all for every page.")


@cost_group.command("usage")
@click.option("--date", help="Date YYYY-MM-DD (default: today)")
@click.option("--tenant-id", help="Tenant ID (default: current)")
@json_flag()
@api_url_option()
def usage(date: Optional[str], tenant_id: Optional[str], api_url: str) -> None:
    """Usage summary with budget status (GET /api/v1/cost/usage)."""
    base = normalize_base_url(api_url)
    params = {}
    if date:
        params["date"] = date
    if tenant_id:
        params["tenant_id"] = tenant_id
    r = api_request(
        "GET", f"{base}/api/v1/cost/usage", headers=get_api_headers(), params=params, timeout=API_TIMEOUT
    )
    emit_json(r.json())


@cost_group.command("budget")
@json_flag()
@api_url_option()
def budget_get(api_url: str) -> None:
    """Get budget configuration (GET /api/v1/cost/budget)."""
    base = normalize_base_url(api_url)
    r = api_request(
        "GET", f"{base}/api/v1/cost/budget", headers=get_api_headers(), timeout=API_TIMEOUT
    )
    emit_json(r.json())


@cost_group.command("budget-set")
@click.option("--daily-limit", type=float, help="Daily limit USD")
@click.option("--monthly-limit", type=float, help="Monthly limit USD")
@click.option("--alert-threshold", type=float, help="Alert at percent (0-100)")
@api_url_option()
def budget_set(
    daily_limit: Optional[float],
    monthly_limit: Optional[float],
    alert_threshold: Optional[float],
    api_url: str,
) -> None:
    """Update budget (PUT /api/v1/cost/budget). Requires admin role."""
    base = normalize_base_url(api_url)
    payload = {}
    if daily_limit is not None:
        payload["daily_limit_usd"] = daily_limit
    if monthly_limit is not None:
        payload["monthly_limit_usd"] = monthly_limit
    if alert_threshold is not None:
        payload["alert_threshold_pct"] = alert_threshold
    if not payload:
        raise click.UsageError("Specify at least one of --daily-limit, --monthly-limit, --alert-threshold")
    r = api_request(
        "PUT", f"{base}/api/v1/cost/budget", headers=get_api_headers(), json=payload, timeout=API_TIMEOUT
    )
    emit_json(r.json())


@cost_group.command("conversation")
@click.argument("conversation_id")
@click.option("--include-children/--no-include-children", default=True, show_default=True,
              help="Roll up isolated child conversations")
@click.option("--tenant-id", default=None, help="Tenant (platform admins); default your own")
@json_option(help="Print the raw response")
@api_url_option()
def conversation_cost(conversation_id: str, include_children: bool, tenant_id: Optional[str], as_json: bool,
                      api_url: str) -> None:
    """One conversation's cost (GET /api/v1/cost/conversation/{id})."""
    base = normalize_base_url(api_url)
    params: Dict[str, Any] = {"include_children": "true" if include_children else "false"}
    if tenant_id:
        params["tenant_id"] = tenant_id
    payload = api_request("GET", f"{base}/api/v1/cost/conversation/{quote(conversation_id, safe='')}",
                          headers=get_api_headers(), params=params, timeout=API_TIMEOUT).json()
    if as_json:
        emit_json(payload)
        return
    cost = payload.get("cost_usd")
    priced = f"${cost:.4f}" if isinstance(cost, (int, float)) else "unpriced"
    events = payload.get("event_count", 0)
    click.echo(f"{payload.get('conversation_id', conversation_id)}: {priced} over {events} event(s)")


@cost_group.command("events")
@click.option("--count", default=100, type=int, help="Max events (default: 100)")
@click.option("--before", default=None, help="Only calls older than this time (ISO 8601): the last event's timestamp of the previous page")
@click.option("--tenant-id", help="Tenant ID (default: current)")
@json_flag()
@api_url_option()
def events(count: int, before: Optional[str], tenant_id: Optional[str], api_url: str) -> None:
    """Cost events, newest first (GET /api/v1/cost/events)."""
    base = normalize_base_url(api_url)
    params = {"count": count}
    if before:
        params["before"] = before
    if tenant_id:
        params["tenant_id"] = tenant_id
    r = api_request(
        "GET", f"{base}/api/v1/cost/events", headers=get_api_headers(), params=params, timeout=API_TIMEOUT
    )
    emit_json(r.json())


@cost_group.command("seats")
@click.option("--days", default=7, type=click.IntRange(1, 92), help="Number of days (default: 7, today included)")
@click.option("--start", help="First UTC day YYYY-MM-DD (default: the last --days days)")
@click.option("--tenant-id", help="Tenant ID (default: current). Use '__all__' for every tenant.")
@json_option(help="Print the raw response")
@api_url_option()
def seats(days: int, start: Optional[str], tenant_id: Optional[str], as_json: bool, api_url: str) -> None:
    """Seat time per day, tenant and role (GET /api/v1/cost/seats).

    Seat-hours are how long seats ran; GiB-hours weigh each by the memory its
    size commits. A cold wake restored a golden instead of the tenant's own
    version. Seats not yet claimed by a tenant count under ``platform``.
    Below it, what parked workspaces held per day, in GiB-days.
    """
    base = normalize_base_url(api_url)
    params: dict = {"days": days}
    if start:
        params["start"] = start
    if tenant_id:
        params["tenant_id"] = tenant_id
    payload = api_request(
        "GET", f"{base}/api/v1/cost/seats", headers=get_api_headers(), params=params, timeout=API_TIMEOUT
    ).json()
    if as_json:
        emit_json(payload)
        return
    rows = payload.get("rows") or []
    click.echo(f"Seat time for {payload.get('tenant_id')}, {payload.get('days')} day(s) from {payload.get('start')}")
    if not rows:
        click.echo("No seat runs.")
        return
    click.echo(f"{'DATE':<11} {'TENANT':<24} {'ROLE':<11} {'SEAT-H':>9} {'GIB-H':>9} {'WAKES':>6} {'COLD':>5}")
    for row in rows:
        click.echo(
            f"{row.get('date'):<11} {row.get('tenant_id'):<24} {row.get('role'):<11} "
            f"{float(row.get('seat_hours') or 0):>9.2f} {float(row.get('seat_gib_hours') or 0):>9.2f} "
            f"{int(row.get('seat_wakes') or 0):>6} {int(row.get('seat_cold_wakes') or 0):>5}"
        )
    totals = payload.get("totals") or {}
    click.echo(
        f"{'TOTAL':<11} {'':<24} {'':<11} {float(totals.get('seat_hours') or 0):>9.2f} "
        f"{float(totals.get('seat_gib_hours') or 0):>9.2f} {int(totals.get('seat_wakes') or 0):>6} "
        f"{int(totals.get('seat_cold_wakes') or 0):>5}"
    )
    storage = payload.get("storage") or []
    if storage:
        click.echo("Parked workspaces' held storage")
        click.echo(f"{'DATE':<11} {'TENANT':<24} {'GIB-DAYS':>9}")
        for row in storage:
            click.echo(f"{row.get('date'):<11} {row.get('tenant_id'):<24} {float(row.get('gib_days') or 0):>9.3f}")
        click.echo(f"{'TOTAL':<11} {'':<24} {float(totals.get('workspace_gib_days') or 0):>9.3f}")


__all__ = ["cost_group"]
