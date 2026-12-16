"""
Motet - Agents CLI

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-08

Description:
    CLI for agent discovery operations via /api/v1/agents.
    Supports listing visible agent configurations for the current principal.

Dependencies:
    - click: CLI framework
    - motet_sdk.cli._api: API request helper and URL option
    - motet_sdk.cli._auth: Auth headers for API requests
    - motet_sdk.cli._output: --json and the failure contract

Usage:
    motet agents list
    motet agents list --json
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from urllib.parse import quote

import click

from ._api import api_request, api_url_option, normalize_base_url
from ._auth import get_api_headers
from ._output import emit_json, json_option

API_TIMEOUT = 30


@click.group("agents")
def agents_group() -> None:
    """Agent discovery commands (API: /api/v1/agents)."""
    pass


@agents_group.command("list")
@json_option()
@api_url_option()
def list_agents(as_json: bool, api_url: str) -> None:
    """List agents visible to the current principal."""
    base = normalize_base_url(api_url)
    response = api_request(
        "GET",
        f"{base}/api/v1/agents",
        headers=get_api_headers(),
        timeout=API_TIMEOUT,
    )
    payload: Dict[str, Any] = response.json()
    agents: List[Dict[str, Any]] = payload.get("agents", [])

    if as_json:
        emit_json(payload)
        return

    if not agents:
        click.echo("📭 No visible agents")
        return

    click.echo(f"📋 Found {len(agents)} agent(s):")
    click.echo("")
    for agent in agents:
        qualified_id = agent.get("qualified_id", "N/A")
        display_name = agent.get("display_name", "") or ""
        bundle_id = agent.get("bundle_id", None)
        allowed_roles = agent.get("allowed_roles", [])
        roles_text = ", ".join(allowed_roles) if allowed_roles else "N/A"
        source = "core" if not bundle_id else str(bundle_id)

        click.echo(f"  • {qualified_id}")
        if display_name:
            click.echo(f"    Name: {display_name}")
        click.echo(f"    Source: {source}")
        click.echo(f"    Roles: {roles_text}")
        click.echo("")


@agents_group.command("surfaces")
@click.argument("qualified_id")
@click.option("--allow", "allowed", multiple=True, help="A surface id the agent may use in the tenant (repeatable)")
@click.option("--all", "every", is_flag=True, help="Every surface in the tenant's catalog (an empty allow-list)")
@click.option("--clear", is_flag=True, help="Remove the override so the agent's configured list applies")
@click.option("--tenant-id", default=None, help="Tenant (platform admins); default your own")
@json_option()
@api_url_option()
def set_agent_surfaces(qualified_id: str, allowed: tuple, every: bool, clear: bool, tenant_id: Optional[str],
                       as_json: bool, api_url: str) -> None:
    """Set an agent's surface allow-list in the tenant: --allow ids, --all, or --clear (tenant admin)."""
    if sum(1 for flag in (bool(allowed), every, clear) if flag) != 1:
        raise click.UsageError("pass exactly one of --allow <id> (repeatable), --all or --clear")
    body: Dict[str, Any] = {"clear": True} if clear else {"allowed_surface_ids": [] if every else list(allowed)}
    base = normalize_base_url(api_url)
    payload = api_request("PUT", f"{base}/api/v1/agents/{quote(qualified_id, safe='')}/surfaces",
                          headers=get_api_headers(), params={"tenant_id": tenant_id} if tenant_id else None,
                          json=body, timeout=API_TIMEOUT).json()
    if as_json:
        emit_json(payload)
        return
    ids = payload.get("allowed_surface_ids")
    source = payload.get("source") or payload.get("origin") or ""
    shown = "every surface" if ids == [] else (", ".join(ids) if ids else "the agent's configured list")
    click.echo(f"{qualified_id}: {shown}" + (f" ({source})" if source else ""))


__all__ = ["agents_group"]

