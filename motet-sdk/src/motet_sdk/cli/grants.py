"""
Motet - Grants CLI: a tenant's user grants

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-11

Description:
    ``motet grants`` is the tenant admin's incident surface for user
    grants (``/api/v1/grants``): disable a principal so no new grant is
    issued and no credential is resolved on their behalf, enable them
    again, list the disabled principals, and revoke one grant by its jti
    before it expires. A tenant admin works on their own tenant; a
    platform admin names one with ``--tenant-id``.

Dependencies:
    - click: CLI framework
    - motet_sdk.cli._api / _auth: requests with the saved token
    - motet_sdk.cli._output: --json and the failure contract

Usage:
    motet grants disable user-1 [--tenant-id acme]
    motet grants enable user-1
    motet grants disabled [--json]
    motet grants revoke <jti>

Notes:
    - Grants a disabled principal already holds stop at their next refresh
      or resolve, within a grant's 15-minute life.
    - A grant's jti is in the audit record (``grant_jti`` on its command
      rows); ``revoke`` denies it for a full grant life.
    - ``disable`` takes any id (someone already removed can be cut off)
      and warns on stderr when the organization's directory has no such
      principal; ``disable`` and ``enable`` say when nothing changed;
      ``revoke`` says the jti was not checked.
    - 404 while user grants are off on the stack.
"""

from __future__ import annotations

from typing import Dict, Optional

import click

from ._api import api_request, api_url_option, normalize_base_url
from ._auth import get_api_headers
from ._output import emit_json, json_option

API_TIMEOUT = 60


def _url(api_url: str, suffix: str = "") -> str:
    return f"{normalize_base_url(api_url)}/api/v1/grants{suffix}"


def _params(tenant_id: Optional[str]) -> Optional[Dict[str, str]]:
    return {"tenant_id": tenant_id} if tenant_id else None


@click.group("grants")
def grants_group() -> None:
    """Grants: disable, enable and revoke a tenant's user grants (tenant or platform admin)."""


def _set_disabled(principal_id: str, tenant_id: Optional[str], api_url: str, disabled: bool) -> None:
    action = "disable" if disabled else "enable"
    payload = api_request(
        "POST",
        _url(api_url, f"/principals/{principal_id}/{action}"),
        headers=get_api_headers(),
        params=_params(tenant_id),
        timeout=API_TIMEOUT,
    ).json()
    who, organization = payload.get("principal_id"), payload.get("tenant_id")
    if payload.get("changed") is False:
        was = "already disabled" if disabled else "not disabled"
        click.echo(f"{who} in {organization}: grants were {was}; nothing changed")
    else:
        click.echo(f"{who} in {organization}: grants {'disabled' if payload.get('disabled') else 'enabled'}")
    if disabled and payload.get("seen") is False:
        click.echo(
            f"Warning: no one with the id {who} has signed in to {organization} or called its API. The id is "
            "disabled all the same; if it was mistyped, enable it again and check the id with 'motet people list'.",
            err=True,
        )


@grants_group.command("disable")
@click.argument("principal_id")
@click.option("--tenant-id", default=None, help="Tenant (platform admins); default your own")
@api_url_option()
def disable_principal(principal_id: str, tenant_id: Optional[str], api_url: str) -> None:
    """Stop issuing grants and resolving credentials for a principal."""
    _set_disabled(principal_id, tenant_id, api_url, True)


@grants_group.command("enable")
@click.argument("principal_id")
@click.option("--tenant-id", default=None, help="Tenant (platform admins); default your own")
@api_url_option()
def enable_principal(principal_id: str, tenant_id: Optional[str], api_url: str) -> None:
    """Let a disabled principal get grants and credential resolves again."""
    _set_disabled(principal_id, tenant_id, api_url, False)


@grants_group.command("disabled")
@click.option("--tenant-id", default=None, help="Tenant (platform admins); default your own")
@json_option(help="Print the raw response")
@api_url_option()
def list_disabled(tenant_id: Optional[str], as_json: bool, api_url: str) -> None:
    """List the tenant's disabled principals."""
    payload = api_request(
        "GET",
        _url(api_url, "/principals/disabled"),
        headers=get_api_headers(),
        params=_params(tenant_id),
        timeout=API_TIMEOUT,
    ).json()
    if as_json:
        emit_json(payload)
        return
    principals = payload.get("principals") or []
    if not principals:
        click.echo(f"No disabled principals in {payload.get('tenant_id')}.")
        return
    for principal_id in principals:
        click.echo(principal_id)
    click.echo(f"{len(principals)} disabled principal(s) in {payload.get('tenant_id')}")


@grants_group.command("revoke")
@click.argument("jti")
@click.option("--tenant-id", default=None, help="Tenant (platform admins); default your own")
@api_url_option()
def revoke_grant(jti: str, tenant_id: Optional[str], api_url: str) -> None:
    """Deny one grant by its jti until it would have expired."""
    payload = api_request(
        "POST",
        _url(api_url, "/revoke"),
        headers=get_api_headers(),
        params=_params(tenant_id),
        json={"jti": jti},
        timeout=API_TIMEOUT,
    ).json()
    click.echo(f"Grant {payload.get('jti')} is denied in {payload.get('tenant_id')} for the next day.")
    click.echo("The id was not checked: grants are not listed when they are issued, so a mistyped jti is denied "
               "like any other and revokes nothing.", err=True)
