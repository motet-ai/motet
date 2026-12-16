"""
Motet - Privacy CLI: who can see my data

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-07

Description:
    ``motet privacy notice`` prints what a member is told about who can
    see their data in their organization and project
    (``GET /api/v1/privacy/notice``): whether admins may read members'
    private data inside a case or with a reason, and who may share files
    with the project.

Dependencies:
    - click: CLI framework
    - motet_sdk.cli._api / _auth: requests with the saved token
    - motet_sdk.cli._output: --json and the failure contract

Usage:
    motet privacy notice [--json]
    motet privacy retention                                    # admins
    motet privacy delete-person <id> --reason "Account closed"  # admins, recorded

Notes:
    - The organization's setting is changed with
      ``motet tenants admin-data-access``.
"""

from __future__ import annotations

from typing import Optional

import click

from ._api import api_request, api_url_option, normalize_base_url
from ._auth import get_api_headers
from ._output import emit_json, json_option


@click.group("privacy")
def privacy_group() -> None:
    """Privacy: who can see your data in your organization."""


@privacy_group.command("notice")
@json_option(help="Print the raw response")
@api_url_option()
def show_notice(as_json: bool, api_url: str) -> None:
    """Show who can see your data in your organization and project."""
    payload = api_request("GET", f"{normalize_base_url(api_url)}/api/v1/privacy/notice", headers=get_api_headers(),
                          timeout=30).json()
    if as_json:
        emit_json(payload)
        return
    click.echo(f"{payload.get('tenant_id')} / {payload.get('project_id')}")
    click.echo(payload.get("admin_access_text", ""))
    click.echo(payload.get("file_sharing_text", ""))


@privacy_group.command("retention")
@click.option("--tenant-id", default=None, help="Organization (platform admins); default your own")
@click.option("--project-id", default=None, help="Project; default your own")
@json_option(help="Print the raw response")
@api_url_option()
def show_retention(tenant_id: Optional[str], project_id: Optional[str], as_json: bool, api_url: str) -> None:
    """Admins: how long each kind of record is kept, and who sets it."""
    params = {k: v for k, v in (("tenant_id", tenant_id), ("project_id", project_id)) if v}
    payload = api_request("GET", f"{normalize_base_url(api_url)}/api/v1/privacy/retention", headers=get_api_headers(),
                          params=params, timeout=30).json()
    if as_json:
        emit_json(payload)
        return
    for item in payload.get("items", []):
        days = f"{item['days']} days" if item.get("days") else "until deleted"
        click.echo(f"  {item['label']}: {days} (set by {item['set_by']})")


@privacy_group.command("delete-person")
@click.argument("person_id")
@click.option("--reason", required=True, help="Why (5-500 characters), kept on the Audit row")
@click.option("--keep-files", is_flag=True, default=False, help="Keep their files")
@click.option("--keep-conversations", is_flag=True, default=False, help="Keep their conversations")
@click.option("--keep-facts", is_flag=True, default=False, help="Keep their memory facts")
@click.option("--keep-accounts", is_flag=True, default=False,
              help="Keep their connected accounts (by default each one that is this project's own is removed, "
                   "a sign-in revoked at its service)")
@click.option("--keep-audit-ids", is_flag=True, default=False,
              help="Keep their id on the project's Audit rows (by default replaced with a one-way stand-in)")
@click.option("--tenant-id", default=None, help="Organization (platform admins); default your own")
@click.option("--project-id", default=None, help="Project; default your own")
@click.confirmation_option(prompt="Delete this person's data in the project? It is recorded and cannot be undone")
@api_url_option()
def delete_person(person_id: str, reason: str, keep_files: bool, keep_conversations: bool, keep_facts: bool,
                  keep_accounts: bool, keep_audit_ids: bool, tenant_id: Optional[str], project_id: Optional[str],
                  api_url: str) -> None:
    """Admins: delete all of one person's files, conversations, memory facts and connected accounts in the project,
    and redact their id on its Audit rows (recorded)."""
    params = {k: v for k, v in (("tenant_id", tenant_id), ("project_id", project_id)) if v}
    payload = api_request(
        "POST", f"{normalize_base_url(api_url)}/api/v1/privacy/people/{person_id}/delete-all",
        headers=get_api_headers(), params=params, timeout=300,
        json={"reason": reason, "files": not keep_files, "conversations": not keep_conversations,
              "facts": not keep_facts, "accounts": not keep_accounts, "audit": not keep_audit_ids}).json()
    click.echo(f"Deleted for {person_id}: {payload.get('files_deleted')} files, "
               f"{payload.get('conversations_deleted')} conversations, {payload.get('facts_deleted')} facts, "
               f"{payload.get('accounts_removed')} connected accounts")
    if payload.get("accounts_failed"):
        click.echo(f"{payload.get('accounts_failed')} connected accounts could not be removed; run the command again",
                   err=True)
    if payload.get("audit_redacted"):
        click.echo(f"Their id on the project's Audit rows is being replaced with {payload.get('redacted_id')}")
    elif not keep_audit_ids:
        click.echo("Their id on the Audit rows could not be replaced; run the command again", err=True)
