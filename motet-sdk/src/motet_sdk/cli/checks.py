"""
Motet - Machine checks CLI: what an organization checks its agents' content for, and what was found

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-08

Description:
    ``motet checks`` is the organization's machine checks
    (``/api/v1/checks``): each check's mode and the settings by scope
    (list, set a check to off, flag or block for the organization, a
    project or an agent, remove a setting) and what the checks found
    (flags: metadata only, never the content).

Dependencies:
    - click: CLI framework
    - motet_sdk.cli._api / _auth: requests with the saved token
    - motet_sdk.cli._output: --json and the failure contract

Usage:
    motet checks ls
    motet checks set secrets block [--project default] [--agent core.default]
    motet checks rm <setting_id>
    motet checks flags [--person ada] [--check tool_injection] [--limit 50]

Notes:
    - ``--tenant-id`` (platform admins) names the organization.
"""

from __future__ import annotations

from typing import Any, Dict, Optional

import click

from ._api import api_request, api_url_option, normalize_base_url
from ._auth import get_api_headers
from ._output import emit_json, json_option

API_TIMEOUT = 60
CHECKS = ("secrets", "personal_data", "tool_injection")


def _url(api_url: str, suffix: str = "") -> str:
    return f"{normalize_base_url(api_url)}/api/v1/checks{suffix}"


def _scope(tenant_id: Optional[str]) -> Dict[str, str]:
    return {"tenant_id": tenant_id} if tenant_id else {}


def _tenant_option(fn: Any) -> Any:
    return click.option("--tenant-id", default=None, help="Organization (platform admins); default your own")(fn)


def _where(row: Dict[str, Any]) -> str:
    where = f"project {row.get('project_id')}" if row.get("project_id") else "every project"
    return where + (f", agent {row.get('agent_id')}" if row.get("agent_id") else "")


@click.group("checks")
def checks_group() -> None:
    """The organization's machine checks: secrets, personal data, injection in tool results."""


@checks_group.command("ls")
@_tenant_option
@json_option(help="Print the raw response")
@api_url_option()
def list_checks(tenant_id: Optional[str], as_json: bool, api_url: str) -> None:
    """Each check's organization-wide mode, and the settings for projects and agents."""
    payload = api_request("GET", _url(api_url, "/settings"), headers=get_api_headers(), params=_scope(tenant_id),
                          timeout=API_TIMEOUT).json()
    if as_json:
        emit_json(payload)
        return
    for check in payload.get("checks") or []:
        click.echo(f"{check.get('check'):<15} {check.get('mode'):<6} (default {check.get('default_mode')})  "
                   f"{check.get('description')}")
    for setting in payload.get("settings") or []:
        if setting.get("project_id") or setting.get("agent_id"):
            click.echo(f"  {setting.get('setting_id')}  {setting.get('check')} {setting.get('mode')} in {_where(setting)}")


@checks_group.command("set")
@click.argument("check", type=click.Choice(CHECKS))
@click.argument("mode", type=click.Choice(["off", "flag", "block"]))
@click.option("--project", "project_id", default=None, help="Only in this project")
@click.option("--agent", "agent_id", default=None, help="Only for this agent")
@_tenant_option
@api_url_option()
def set_check(check: str, mode: str, project_id: Optional[str], agent_id: Optional[str], tenant_id: Optional[str],
              api_url: str) -> None:
    """Set a check to off, flag or block for the organization, a project or an agent."""
    payload = api_request("PUT", _url(api_url, "/settings"), headers=get_api_headers(), params=_scope(tenant_id),
                          timeout=API_TIMEOUT,
                          json={"check": check, "mode": mode, "project_id": project_id, "agent_id": agent_id}).json()
    click.echo(f"{payload.get('check')} {payload.get('mode')} in {_where(payload)} ({payload.get('setting_id')})")


@checks_group.command("rm")
@click.argument("setting_id")
@_tenant_option
@api_url_option()
def remove(setting_id: str, tenant_id: Optional[str], api_url: str) -> None:
    """Remove a setting; the scope falls back to a wider one or the default."""
    payload = api_request("DELETE", _url(api_url, f"/settings/{setting_id}"), headers=get_api_headers(),
                          params=_scope(tenant_id), timeout=API_TIMEOUT).json()
    click.echo(f"Removed {payload.get('check')} {payload.get('mode')} in {_where(payload)}")


@checks_group.command("flags")
@click.option("--person", "principal_id", default=None, help="Only this person's")
@click.option("--check", default=None, type=click.Choice(CHECKS), help="Only this check's")
@click.option("--conversation", "conversation_id", default=None, help="Only this conversation's")
@click.option("--before", default=None, help="Hits before this time (the next page)")
@click.option("--limit", type=click.IntRange(1, 200), default=50, show_default=True, help="At most this many")
@_tenant_option
@json_option(help="Print the raw response")
@api_url_option()
def flags(principal_id: Optional[str], check: Optional[str], conversation_id: Optional[str], before: Optional[str],
          limit: int, tenant_id: Optional[str], as_json: bool, api_url: str) -> None:
    """What the checks found, newest first: metadata only."""
    params: Dict[str, Any] = {**_scope(tenant_id), "limit": limit}
    for key, value in (("principal_id", principal_id), ("check", check), ("conversation_id", conversation_id),
                       ("before", before)):
        if value:
            params[key] = value
    payload = api_request("GET", _url(api_url, "/flags"), headers=get_api_headers(), params=params,
                          timeout=API_TIMEOUT).json()
    if as_json:
        emit_json(payload)
        return
    rows = payload.get("flags") or []
    if not rows:
        click.echo("Nothing found.")
    for row in rows:
        where = row.get("tool_name") or "reply"
        click.echo(f"{row.get('created_at')}  {row.get('principal_id')}  {row.get('check')} {row.get('verdict')}  "
                   f"{','.join(row.get('categories') or [])}  {row.get('location')} {where}  {row.get('conversation_id')}")
