"""
Motet - Surfaces Catalog CLI

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-08

Description:
    CLI for an organization's conversation surfaces catalog via
    /api/v1/surfaces: the built-ins, the organization's own and those its
    installed bundles declare (``<bundle>.<id>``). List/get for a member of
    the organization; create/update/delete need its admin. ``--tenant-id``
    names another organization (the platform role).

Dependencies:
    - click: CLI framework
    - motet_sdk.cli._api / _auth: HTTP helpers

Usage:
    motet surfaces list
    motet surfaces get demo_chat
    motet surfaces create partner_portal --name "Partner Portal"
    motet surfaces update partner_portal --description "…"
    motet surfaces delete partner_portal
    motet surfaces list --tenant-id acme

Notes:
    - Built-in and bundle surfaces cannot be changed here; a bundle's
      follow its install (config/surfaces.yaml)
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

import click

from ._api import api_request, api_url_option, normalize_base_url
from ._auth import get_api_headers
from ._output import emit_json, json_option

API_TIMEOUT = 30

tenant_option = click.option("--tenant-id", help="Organization (default: your own; another needs the platform role)")


def _params(tenant_id: Optional[str]) -> Dict[str, str]:
    return {"tenant_id": tenant_id} if tenant_id else {}


def _base(api_url: str) -> str:
    return normalize_base_url(api_url)


def _print_json(payload: Any) -> None:
    emit_json(payload)


@click.group("surfaces")
def surfaces_group() -> None:
    """Surfaces catalog (API: /api/v1/surfaces)."""
    pass


@surfaces_group.command("list")
@json_option(help="Print raw JSON")
@tenant_option
@api_url_option()
def list_surfaces(as_json: bool, tenant_id: Optional[str], api_url: str) -> None:
    """List the surfaces in the organization's catalog."""
    response = api_request(
        "GET",
        f"{_base(api_url)}/api/v1/surfaces",
        headers=get_api_headers(),
        params=_params(tenant_id),
        timeout=API_TIMEOUT,
    )
    data = response.json()
    if as_json:
        _print_json(data)
        return

    surfaces: List[Dict[str, Any]] = data.get("surfaces") or []
    can_manage = data.get("can_manage")
    click.echo(f"Surfaces of {data.get('tenant_id')} ({len(surfaces)})  can_manage={can_manage}")
    if not surfaces:
        return
    for surface in surfaces:
        sid = surface.get("id", "N/A")
        name = surface.get("display_name") or sid
        kind = "built-in" if surface.get("builtin") else surface.get("source") or "tenant"
        click.echo(f"  • {sid}: {name} [{kind}]")
        desc = surface.get("description")
        if desc:
            click.echo(f"    {desc}")


@surfaces_group.command("get")
@click.argument("surface_id")
@json_option(help="Print raw JSON")
@tenant_option
@api_url_option()
def get_surface(surface_id: str, as_json: bool, tenant_id: Optional[str], api_url: str) -> None:
    """Get one surface in the organization's catalog."""
    response = api_request(
        "GET",
        f"{_base(api_url)}/api/v1/surfaces/{surface_id}",
        headers=get_api_headers(),
        params=_params(tenant_id),
        timeout=API_TIMEOUT,
    )
    data = response.json()
    if as_json:
        _print_json(data)
        return
    _print_json(data)


@surfaces_group.command("create")
@click.argument("surface_id")
@click.option("--name", "display_name", help="Display name (defaults to id)")
@click.option("--description", help="Optional description")
@tenant_option
@api_url_option()
def create_surface(
    surface_id: str,
    display_name: Optional[str],
    description: Optional[str],
    tenant_id: Optional[str],
    api_url: str,
) -> None:
    """Create one of the organization's own surfaces (its admin)."""
    payload: Dict[str, Any] = {"id": surface_id}
    if display_name is not None:
        payload["display_name"] = display_name
    if description is not None:
        payload["description"] = description
    response = api_request(
        "POST",
        f"{_base(api_url)}/api/v1/surfaces",
        headers=get_api_headers(),
        params=_params(tenant_id),
        json=payload,
        timeout=API_TIMEOUT,
    )
    click.echo(f"Created surface '{surface_id}'")
    _print_json(response.json())


@surfaces_group.command("update")
@click.argument("surface_id")
@click.option("--name", "display_name", help="Display name")
@click.option("--description", help="Description")
@tenant_option
@api_url_option()
def update_surface(
    surface_id: str,
    display_name: Optional[str],
    description: Optional[str],
    tenant_id: Optional[str],
    api_url: str,
) -> None:
    """Update one of the organization's own surfaces' display name / description (its admin)."""
    payload: Dict[str, Any] = {}
    if display_name is not None:
        payload["display_name"] = display_name
    if description is not None:
        payload["description"] = description
    if not payload:
        raise click.UsageError("Provide at least one of --name, --description")
    response = api_request(
        "PATCH",
        f"{_base(api_url)}/api/v1/surfaces/{surface_id}",
        headers=get_api_headers(),
        params=_params(tenant_id),
        json=payload,
        timeout=API_TIMEOUT,
    )
    click.echo(f"Updated surface '{surface_id}'")
    _print_json(response.json())


@surfaces_group.command("delete")
@click.argument("surface_id")
@click.confirmation_option(prompt="Delete this surface from the catalog?")
@tenant_option
@api_url_option()
def delete_surface(surface_id: str, tenant_id: Optional[str], api_url: str) -> None:
    """Delete one of the organization's own surfaces (its admin)."""
    api_request(
        "DELETE",
        f"{_base(api_url)}/api/v1/surfaces/{surface_id}",
        headers=get_api_headers(),
        params=_params(tenant_id),
        timeout=API_TIMEOUT,
    )
    click.echo(f"Deleted surface '{surface_id}'")
