"""
Motet - Handlers CLI: a tenant's bundle event handlers

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-08

Description:
    ``motet handlers`` lists the handlers of a tenant's
    installed bundles' event handlers (``@motet.on``) with their delivery
    state, shows one with its dead letter, pauses and resumes one, and
    replays its dead batches (``/api/v1/handlers``). A tenant admin works
    on their own tenant; a platform admin names one with ``--tenant-id``.

Dependencies:
    - click: CLI framework
    - motet_sdk.cli._api / _auth: requests with the saved token
    - motet_sdk.cli._output: --json and the failure contract

Usage:
    motet handlers list [--tenant-id acme] [--json]
    motet handlers get shop:review
    motet handlers pause shop:review
    motet handlers resume shop:review
    motet handlers replay shop:review [--batch <id> ...]

Notes:
    - A paused handler's events wait in its queue; ``resume``
      delivers them. A replayed batch gets a fresh set of tries.
    - ``list`` shows why a handler's batches waited (``held_waking``: its
      bundle's seat was waking; ``held_invoke_rate``: past the invocation
      rate) and the handlers that left the tenant whose counters and dead
      letter are still kept.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, Optional, Tuple

import click

from ._api import api_request, api_url_option, normalize_base_url
from ._auth import get_api_headers
from ._output import emit_json, json_flag, json_option

API_TIMEOUT = 60


def _url(api_url: str, suffix: str = "") -> str:
    return f"{normalize_base_url(api_url)}/api/v1/handlers{suffix}"


def _params(tenant_id: Optional[str]) -> Optional[Dict[str, str]]:
    return {"tenant_id": tenant_id} if tenant_id else None


def _line(row: Dict[str, Any]) -> str:
    state = "paused" if row.get("paused") else "active"
    waiting = f"queued={row.get('queued', 0)} retrying={row.get('retrying', 0)} in_flight={row.get('in_flight', 0)}"
    held = f"held_waking={row.get('held_waking', 0)} held_invoke_rate={row.get('held_invoke_rate', 0)}"
    if row.get("last_held_reason"):
        held += f" last_held={row['last_held_reason']}@{_when(row.get('last_held_at'))}"
    return (f"{row.get('id'):<32} {state:<7} {','.join(row.get('kinds') or []):<40} run_as={row.get('run_as')} "
            f"delivered={row.get('delivered', 0)} failed_tries={row.get('failed_tries', 0)} "
            f"dead={row.get('dead_letter', 0)} {waiting} {held}")


def _when(seconds: Any) -> str:
    try:
        return datetime.fromtimestamp(float(seconds), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (TypeError, ValueError, OverflowError, OSError):
        return "?"


def _removed_line(row: Dict[str, Any]) -> str:
    return (f"{row.get('id'):<32} removed {_when(row.get('removed_at'))} kept_until={_when(row.get('kept_until'))} "
            f"delivered={row.get('delivered', 0)} dead={row.get('dead_letter', 0)} "
            f"dropped_removed={row.get('dropped_removed', 0)}")


@click.group("handlers")
def handlers_group() -> None:
    """Handlers: the tenant's bundle event handlers and their deliveries (tenant or platform admin)."""


@handlers_group.command("list")
@click.option("--tenant-id", default=None, help="Tenant (platform admins); default your own")
@json_option(help="Print the raw response")
@api_url_option()
def list_handlers(tenant_id: Optional[str], as_json: bool, api_url: str) -> None:
    """List the tenant's handlers."""
    payload = api_request("GET", _url(api_url), headers=get_api_headers(), params=_params(tenant_id),
                          timeout=API_TIMEOUT).json()
    if as_json:
        emit_json(payload)
        return
    rows = payload.get("handlers") or []
    if not rows:
        click.echo(f"No handlers in tenant {payload.get('tenant_id')}.")
    for row in rows:
        click.echo(_line(row))
    click.echo(f"{len(rows)} handler(s); stream backlog {payload.get('stream_backlog', 0)}, "
               f"dropped past depth {payload.get('dropped_depth', 0)}, "
               f"held by a publish rate {payload.get('held_publish_rate', 0)}")
    removed = payload.get("removed") or []
    if removed:
        click.echo(f"Removed, counters and dead letter kept ({len(removed)}):")
        for row in removed:
            click.echo(_removed_line(row))


@handlers_group.command("get")
@click.argument("handler_id")
@click.option("--tenant-id", default=None, help="Tenant (platform admins); default your own")
@json_flag()
@api_url_option()
def get_handler(handler_id: str, tenant_id: Optional[str], api_url: str) -> None:
    """Show one handler and its dead letter."""
    payload = api_request("GET", _url(api_url, f"/{handler_id}"), headers=get_api_headers(),
                          params=_params(tenant_id), timeout=API_TIMEOUT).json()
    emit_json(payload)


def _set_paused(handler_id: str, tenant_id: Optional[str], api_url: str, paused: bool) -> None:
    payload = api_request("PATCH", _url(api_url, f"/{handler_id}"), headers=get_api_headers(),
                          params=_params(tenant_id), json={"paused": paused}, timeout=API_TIMEOUT).json()
    click.echo(_line(payload))


@handlers_group.command("pause")
@click.argument("handler_id")
@click.option("--tenant-id", default=None, help="Tenant (platform admins); default your own")
@api_url_option()
def pause_handler(handler_id: str, tenant_id: Optional[str], api_url: str) -> None:
    """Pause a handler: its events wait in its queue."""
    _set_paused(handler_id, tenant_id, api_url, True)


@handlers_group.command("resume")
@click.argument("handler_id")
@click.option("--tenant-id", default=None, help="Tenant (platform admins); default your own")
@api_url_option()
def resume_handler(handler_id: str, tenant_id: Optional[str], api_url: str) -> None:
    """Resume a handler: what waited is delivered."""
    _set_paused(handler_id, tenant_id, api_url, False)


@handlers_group.command("replay")
@click.argument("handler_id")
@click.option("--batch", "batch_ids", multiple=True, help="Only this dead batch (repeatable); default every one")
@click.option("--tenant-id", default=None, help="Tenant (platform admins); default your own")
@api_url_option()
def replay_handler(handler_id: str, batch_ids: Tuple[str, ...], tenant_id: Optional[str], api_url: str) -> None:
    """Put dead batches back on the handler's queue for a fresh set of tries."""
    payload = api_request("POST", _url(api_url, f"/{handler_id}/replay"), headers=get_api_headers(),
                          params=_params(tenant_id), json={"batch_ids": list(batch_ids) or None},
                          timeout=API_TIMEOUT).json()
    click.echo(f"{payload.get('replayed', 0)} batch(es) of {handler_id} back on the queue")
