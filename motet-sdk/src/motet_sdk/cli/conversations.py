"""
Motet - Conversations CLI

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-08

Description:
    CLI for conversations — calls /api/v1/conversations.
    List, get, clear, rename, delete.

Dependencies:
    - click: CLI framework
    - motet_sdk.cli._auth: get_api_headers
    - motet_sdk.cli._api: api_request, normalize_base_url
    - motet_sdk.cli._output: --json and the failure contract

Usage:
    motet conversations list
    motet conversations get <conversation_id>
    motet conversations clear <conversation_id>
    motet conversations rename <conversation_id> --title "New title"
    motet conversations delete <conversation_id>
    motet conversations people [--owner <id>]                   # admins
    motet conversations admin-open <id> [--reason ...] [--export]  # admins, recorded
    motet conversations admin-delete <id> [--reason ...]          # admins, recorded
"""

from __future__ import annotations

from typing import Optional
from urllib.parse import urlencode

import click

from ._api import api_request, api_url_option, normalize_base_url
from ._auth import get_api_headers
from ._output import emit_json, json_flag, json_option

API_TIMEOUT = 60


@click.group("conversations")
def conversations_group() -> None:
    """Manage conversations (API: /api/v1/conversations)."""
    pass


@conversations_group.command("list")
@click.option("--agent-id", help="Filter by agent (e.g. default, motet_admin). Omitted defaults to core.default.")
@click.option("--surface-id", help="Filter by surface (e.g. demo_chat, ops_dashboard, cli). Omitted returns all surfaces for agent.")
@json_option()
@api_url_option()
def list_conversations(
    as_json: bool, api_url: str,
    agent_id: Optional[str],
    surface_id: Optional[str],
) -> None:
    """List conversations (GET /api/v1/conversations). Optional agent_id and surface_id filters."""
    base = normalize_base_url(api_url)
    url = f"{base}/api/v1/conversations"
    q = {}
    if agent_id:
        q["agent_id"] = agent_id
    if surface_id:
        q["surface_id"] = surface_id
    if q:
        url = f"{url}?{urlencode(q)}"
    r = api_request("GET", url, headers=get_api_headers(), timeout=API_TIMEOUT)
    data = r.json()
    if as_json:
        emit_json(data)
        return
    for c in data.get("conversations", []):
        parts = [c.get("id", ""), c.get("title", ""), f"updated={c.get('updated_at')}"]
        if c.get("agent_id"):
            parts.append(f"agent={c['agent_id']}")
        if c.get("surface_id"):
            parts.append(f"surface={c['surface_id']}")
        click.echo("  " + "  ".join(parts))


@conversations_group.command("get")
@click.argument("conversation_id")
@json_flag()
@api_url_option()
def get_conversation(conversation_id: str, api_url: str) -> None:
    """Get conversation details (GET /api/v1/conversations/{id})."""
    base = normalize_base_url(api_url)
    r = api_request(
        "GET",
        f"{base}/api/v1/conversations/{conversation_id}",
        headers=get_api_headers(),
        timeout=API_TIMEOUT,
    )
    emit_json(r.json())


@conversations_group.command("clear")
@click.argument("conversation_id")
@api_url_option()
def clear_conversation(conversation_id: str, api_url: str) -> None:
    """Clear conversation (POST /api/v1/conversations/{id}/clear)."""
    base = normalize_base_url(api_url)
    r = api_request(
        "POST",
        f"{base}/api/v1/conversations/{conversation_id}/clear",
        headers=get_api_headers(),
        timeout=API_TIMEOUT,
    )
    data = r.json()
    click.echo(f"✅ Cleared: {data.get('cleared', {})}")


@conversations_group.command("rename")
@click.argument("conversation_id")
@click.option("--title", required=True, help="New title")
@api_url_option()
def rename_conversation(conversation_id: str, title: str, api_url: str) -> None:
    """Rename conversation (PATCH /api/v1/conversations/{id})."""
    base = normalize_base_url(api_url)
    api_request(
        "PATCH",
        f"{base}/api/v1/conversations/{conversation_id}",
        headers=get_api_headers(),
        json={"title": title},
        timeout=API_TIMEOUT,
    )
    click.echo("✅ Renamed.")


@conversations_group.command("delete")
@click.argument("conversation_id")
@api_url_option()
def delete_conversation(conversation_id: str, api_url: str) -> None:
    """Delete conversation (DELETE /api/v1/conversations/{id})."""
    base = normalize_base_url(api_url)
    api_request(
        "DELETE",
        f"{base}/api/v1/conversations/{conversation_id}",
        headers=get_api_headers(),
        timeout=API_TIMEOUT,
    )
    click.echo("✅ Deleted.")


def _scope(tenant_id: Optional[str], project_id: Optional[str]) -> dict:
    return {k: v for k, v in (("tenant_id", tenant_id), ("project_id", project_id)) if v}


def _admin_options(fn):  # type: ignore[no-untyped-def]
    fn = click.option("--project-id", default=None, help="Project; default your own")(fn)
    return click.option("--tenant-id", default=None, help="Organization (platform admins); default your own")(fn)


@conversations_group.command("people")
@click.option("--owner", "owner_id", default=None, help="Only this person's conversations")
@_admin_options
@json_option()
@api_url_option()
def list_people_conversations(owner_id: Optional[str], tenant_id: Optional[str], project_id: Optional[str],
                              as_json: bool, api_url: str) -> None:
    """Admins: every person's conversations in the project, without titles (totals when admin data access is off)."""
    params = _scope(tenant_id, project_id)
    if owner_id:
        params["owner_id"] = owner_id
    data = api_request("GET", f"{normalize_base_url(api_url)}/api/v1/conversations/people", headers=get_api_headers(),
                       params=params, timeout=API_TIMEOUT).json()
    if as_json:
        emit_json(data)
        return
    if data.get("mode") == "totals":
        click.echo("Admin data access is off: per-person totals only.")
        for t in data.get("totals", []):
            click.echo(f"  {t['owner_id']}  {t['conversations']} conversations")
        return
    for c in data.get("conversations", []):
        click.echo(f"  {c['conversation_id']}  {c['owner_id']}  {c.get('agent_id') or ''}")


def _admin_action(action: str, conversation_id: str, reason: Optional[str], tenant_id: Optional[str],
                  project_id: Optional[str], api_url: str) -> dict:
    return api_request("POST", f"{normalize_base_url(api_url)}/api/v1/conversations/{conversation_id}/{action}",
                       headers=get_api_headers(), params=_scope(tenant_id, project_id),
                       json={"reason": reason} if reason else {}, timeout=API_TIMEOUT).json()


@conversations_group.command("admin-open")
@click.argument("conversation_id")
@click.option("--reason", default=None, help="Why (5-500 characters); not needed inside a case covering the owner")
@click.option("--export", "export_", is_flag=True, default=False, help="Record it as an export (the JSON is the file)")
@_admin_options
@api_url_option()
def admin_open_conversation(conversation_id: str, reason: Optional[str], export_: bool, tenant_id: Optional[str],
                            project_id: Optional[str], api_url: str) -> None:
    """Admins: read a person's conversation inside a case or with a reason (recorded); prints its JSON."""
    emit_json(_admin_action("admin-export" if export_ else "admin-open", conversation_id, reason, tenant_id,
                            project_id, api_url))


@conversations_group.command("admin-delete")
@click.argument("conversation_id")
@click.option("--reason", default=None, help="Why (5-500 characters); not needed inside a case covering the owner")
@click.confirmation_option(prompt="Delete this person's conversation? It is recorded and cannot be undone")
@_admin_options
@api_url_option()
def admin_delete_conversation(conversation_id: str, reason: Optional[str], tenant_id: Optional[str],
                              project_id: Optional[str], api_url: str) -> None:
    """Admins: delete a person's conversation inside a case or with a reason (recorded)."""
    _admin_action("admin-delete", conversation_id, reason, tenant_id, project_id, api_url)
    click.echo("✅ Deleted.")


__all__ = ["conversations_group"]
