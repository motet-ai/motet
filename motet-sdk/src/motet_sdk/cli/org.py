"""
Motet - Organization CLI

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-08

Description:
    Which organization CLI commands act in. One sign-in serves every
    organization a person belongs to; each request names one with
    ``X-Motet-Organization``. ``org list`` shows yours (GET
    /api/v1/identity/organizations, which needs no organization), ``org
    use`` stores the default for the stack's stored sign-in, and the root
    ``--org`` (or ``MOTET_ORGANIZATION``) overrides it for one command.

Dependencies:
    - click: CLI framework
    - motet_sdk.cli._auth: get_api_headers, the stored default organization
    - motet_sdk.cli._api: api_request, api_url_option
    - motet_sdk.cli._output: --json and the failure contract

Usage:
    motet org list
    motet org use acme
    motet org use --clear
    motet --org demo-org memories list

Notes:
    - ``org use`` checks the organization against ``org list`` before
      storing it; the default applies only to the stored sign-in, never to
      MOTET_JWT_TOKEN or a service account
    - A service account or API key lists its one organization
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

import click

from ._api import api_request, api_url_option, normalize_base_url
from ._auth import ORGANIZATION_HEADER, default_organization, get_api_headers, requested_organization, set_default_organization
from ._output import CliError, emit_json, json_flag, wants_json

API_TIMEOUT = 30


def list_organizations(base: str, headers: Optional[Dict[str, str]] = None) -> List[Dict[str, Any]]:
    """The organizations the sign-in at ``base`` serves (``[{"id", "name"}]``)."""
    sent = dict(headers if headers is not None else get_api_headers(base))
    sent.pop(ORGANIZATION_HEADER, None)
    r = api_request("GET", f"{base}/api/v1/identity/organizations", headers=sent, timeout=API_TIMEOUT)
    body = r.json() or {}
    return [o for o in body.get("organizations") or [] if isinstance(o, dict) and o.get("id")]


@click.group("org")
def org_group() -> None:
    """The organization commands act in (X-Motet-Organization)."""
    pass


@org_group.command("list")
@json_flag()
@api_url_option()
def list_command(api_url: str) -> None:
    """Your organizations (GET /api/v1/identity/organizations), the default marked."""
    base = normalize_base_url(api_url)
    organizations = list_organizations(base)
    default = default_organization(base)
    current = requested_organization() or default
    if wants_json(click.get_current_context()):
        emit_json({"organizations": organizations, "default": default, "current": current})
        return
    if not organizations:
        click.echo("This sign-in names no organization.")
        return
    for org in organizations:
        mark = "*" if org["id"] == current else " "
        name = f"  {org['name']}" if org.get("name") else ""
        click.echo(f"{mark} {org['id']}{name}")
    if len(organizations) > 1 and not current:
        click.echo("No default: commands need --org, or run 'motet org use <org>'.")


@org_group.command("use")
@click.argument("organization", required=False)
@click.option("--clear", is_flag=True, help="Forget the default organization for this stack.")
@api_url_option()
def use_command(organization: Optional[str], clear: bool, api_url: str) -> None:
    """Store ORGANIZATION as the default for --api-url's stored sign-in."""
    base = normalize_base_url(api_url)
    if clear:
        key = set_default_organization(None, base)
        click.echo(f"Default organization for {key} cleared.")
        return
    if not organization:
        raise click.UsageError("Name an organization, or pass --clear.")
    wanted = organization.strip().lower()
    ids = [o["id"] for o in list_organizations(base)]
    if wanted not in ids:
        raise CliError(f"You are not a member of '{wanted}'.", kind="input",
                       hint=f"Your organizations: {', '.join(ids) or 'none'}.")
    key = set_default_organization(wanted, base)
    click.echo(f"Commands at {key} now act in '{wanted}'.")
