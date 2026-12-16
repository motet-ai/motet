"""
Motet - Action record CLI: what an organization's agents did, and who reviews it

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-08

Description:
    ``motet action-record`` is the action record
    (``/api/v1/action-record``): where it is on and for how long (list,
    turn on for the organization, a project or an agent, turn off), its
    reviewers (list, assign, remove), its entries (metadata, newest first:
    an admin's are the organization's, a reviewer's those they review, a
    member's their own) and opening one with its content (arguments and
    result, or message and reply). Every read but your own is recorded in
    Audit; an admin without a case gives ``--reason``.

Dependencies:
    - click: CLI framework
    - motet_sdk.cli._api / _auth: requests with the saved token
    - motet_sdk.cli._output: --json and the failure contract

Usage:
    motet action-record scopes
    motet action-record on --project default --days 90
    motet action-record off <scope_id>
    motet action-record reviewers | assign <principal_id> [--project p] [--agent a] | unassign <grant_id>
    motet action-record ls [--mine] [--person ada] [--agent core.default] [--limit 50]
    motet action-record open <entry_id> [--reason "Customer complaint 4411"]

Notes:
    - ``--tenant-id`` (platform admins) names the organization.
"""

from __future__ import annotations

import json
from typing import Any, Dict, Optional

import click

from ._api import api_request, api_url_option, normalize_base_url
from ._auth import get_api_headers
from ._output import emit_json, json_option

API_TIMEOUT = 60


def _url(api_url: str, suffix: str = "") -> str:
    return f"{normalize_base_url(api_url)}/api/v1/action-record{suffix}"


def _scope(tenant_id: Optional[str]) -> Dict[str, str]:
    return {"tenant_id": tenant_id} if tenant_id else {}


def _tenant_option(fn: Any) -> Any:
    return click.option("--tenant-id", default=None, help="Organization (platform admins); default your own")(fn)


def _where(row: Dict[str, Any]) -> str:
    where = f"project {row.get('project_id')}" if row.get("project_id") else "every project"
    return where + (f", agent {row.get('agent_id')}" if row.get("agent_id") else "")


def _entry_line(entry: Dict[str, Any]) -> str:
    what = entry.get("tool_name") or "turn"
    approved = "  approved" if entry.get("approval_id") else ""
    kept = "" if entry.get("content_kept") else "  (no content kept)"
    return (f"{entry.get('entry_id')}  {entry.get('created_at')}  {entry.get('principal_id')}  "
            f"{entry.get('agent_id') or '-'}  {what}  {entry.get('status')}{approved}{kept}")


@click.group("action-record")
def action_record_group() -> None:
    """The action record: what the organization's agents did, where it is kept, who reviews it."""


@action_record_group.command("scopes")
@_tenant_option
@json_option(help="Print the raw response")
@api_url_option()
def list_scopes(tenant_id: Optional[str], as_json: bool, api_url: str) -> None:
    """Where the action record is on, and for how long."""
    payload = api_request("GET", _url(api_url, "/scopes"), headers=get_api_headers(), params=_scope(tenant_id),
                          timeout=API_TIMEOUT).json()
    if as_json:
        emit_json(payload)
        return
    click.echo(f"Admin data access: {payload.get('admin_data_access')}")
    scopes = payload.get("scopes") or []
    if not scopes:
        click.echo("Off everywhere.")
    for scope in scopes:
        click.echo(f"{scope.get('scope_id')}  {_where(scope)}  kept {scope.get('retention_days')} days")


@action_record_group.command("on")
@click.option("--project", "project_id", default=None, help="Only in this project")
@click.option("--agent", "agent_id", default=None, help="Only for this agent")
@click.option("--days", "retention_days", type=click.IntRange(7, 365), default=90, show_default=True,
              help="How many days entries are kept")
@_tenant_option
@api_url_option()
def turn_on(project_id: Optional[str], agent_id: Optional[str], retention_days: int, tenant_id: Optional[str],
            api_url: str) -> None:
    """Turn the action record on for the organization, a project or an agent."""
    payload = api_request("POST", _url(api_url, "/scopes"), headers=get_api_headers(), params=_scope(tenant_id),
                          timeout=API_TIMEOUT, json={"project_id": project_id, "agent_id": agent_id,
                                                     "retention_days": retention_days}).json()
    click.echo(f"On in {_where(payload)}, kept {payload.get('retention_days')} days ({payload.get('scope_id')})")


@action_record_group.command("off")
@click.argument("scope_id")
@_tenant_option
@api_url_option()
def turn_off(scope_id: str, tenant_id: Optional[str], api_url: str) -> None:
    """Turn the action record off there; entries already kept stay until their retention."""
    payload = api_request("DELETE", _url(api_url, f"/scopes/{scope_id}"), headers=get_api_headers(),
                          params=_scope(tenant_id), timeout=API_TIMEOUT).json()
    click.echo(f"Off in {_where(payload)}")


@action_record_group.command("reviewers")
@_tenant_option
@json_option(help="Print the raw response")
@api_url_option()
def list_reviewers(tenant_id: Optional[str], as_json: bool, api_url: str) -> None:
    """Who reviews the action record, where."""
    payload = api_request("GET", _url(api_url, "/reviewers"), headers=get_api_headers(), params=_scope(tenant_id),
                          timeout=API_TIMEOUT).json()
    if as_json:
        emit_json(payload)
        return
    reviewers = payload.get("reviewers") or []
    if not reviewers:
        click.echo("No reviewers.")
    for reviewer in reviewers:
        click.echo(f"{reviewer.get('grant_id')}  {reviewer.get('principal_id')}  in {_where(reviewer)}")


@action_record_group.command("assign")
@click.argument("principal_id")
@click.option("--project", "project_id", default=None, help="Only in this project")
@click.option("--agent", "agent_id", default=None, help="Only for this agent")
@_tenant_option
@api_url_option()
def assign(principal_id: str, project_id: Optional[str], agent_id: Optional[str], tenant_id: Optional[str],
           api_url: str) -> None:
    """Make a member a reviewer (only while the organization's admin data access is with_reason)."""
    payload = api_request("POST", _url(api_url, "/reviewers"), headers=get_api_headers(), params=_scope(tenant_id),
                          timeout=API_TIMEOUT,
                          json={"principal_id": principal_id, "project_id": project_id, "agent_id": agent_id}).json()
    click.echo(f"{payload.get('principal_id')} reviews in {_where(payload)} ({payload.get('grant_id')})")


@action_record_group.command("unassign")
@click.argument("grant_id")
@_tenant_option
@api_url_option()
def unassign(grant_id: str, tenant_id: Optional[str], api_url: str) -> None:
    """Remove a reviewer."""
    payload = api_request("DELETE", _url(api_url, f"/reviewers/{grant_id}"), headers=get_api_headers(),
                          params=_scope(tenant_id), timeout=API_TIMEOUT).json()
    click.echo(f"{payload.get('principal_id')} no longer reviews in {_where(payload)}")


@action_record_group.command("ls")
@click.option("--mine", is_flag=True, help="Only your own turns' entries")
@click.option("--person", "principal_id", default=None, help="Only this person's (admins and reviewers)")
@click.option("--agent", "agent_id", default=None, help="Only this agent's")
@click.option("--project", "project_id", default=None, help="Only this project's")
@click.option("--before", default=None, help="Entries before this time (the next page)")
@click.option("--limit", type=click.IntRange(1, 200), default=50, show_default=True, help="At most this many")
@_tenant_option
@json_option(help="Print the raw response")
@api_url_option()
def list_entries(mine: bool, principal_id: Optional[str], agent_id: Optional[str], project_id: Optional[str],
                 before: Optional[str], limit: int, tenant_id: Optional[str], as_json: bool, api_url: str) -> None:
    """Entries, newest first: what happened, never what was said."""
    params: Dict[str, Any] = {**_scope(tenant_id), "limit": limit}
    for key, value in (("principal_id", principal_id), ("agent_id", agent_id), ("project_id", project_id),
                       ("before", before)):
        if value:
            params[key] = value
    if mine:
        params["mine"] = "true"
    payload = api_request("GET", _url(api_url, "/entries"), headers=get_api_headers(), params=params,
                          timeout=API_TIMEOUT).json()
    if as_json:
        emit_json(payload)
        return
    entries = payload.get("entries") or []
    if not entries:
        click.echo("No entries.")
    for entry in entries:
        click.echo(_entry_line(entry))


@action_record_group.command("open")
@click.argument("entry_id")
@click.option("--reason", default=None, help="Why (5 to 500 characters), for an admin's read without a case")
@_tenant_option
@json_option(help="Print the raw response")
@api_url_option()
def open_entry(entry_id: str, reason: Optional[str], tenant_id: Optional[str], as_json: bool, api_url: str) -> None:
    """Open an entry with its content; every read but your own is recorded in Audit."""
    payload = api_request("POST", _url(api_url, f"/entries/{entry_id}/open"), headers=get_api_headers(),
                          params=_scope(tenant_id), timeout=API_TIMEOUT, json={"reason": reason}).json()
    if as_json:
        emit_json(payload)
        return
    entry = payload.get("entry") or {}
    click.echo(_entry_line(entry))
    click.echo(f"Read as: {payload.get('basis')}")
    turn = not entry.get("tool_name")
    click.echo(("Message: " if turn else "Arguments: ") + _text(payload.get("data")))
    click.echo(("Reply: " if turn else "Result: ") + _text(payload.get("outcome")))


def _text(value: Any) -> str:
    return value if isinstance(value, str) else json.dumps(value, indent=2, default=str)
