"""
Motet - Service Account CLI

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-28

Description:
    CLI commands for managing service account tokens over the public API.
    Service accounts are long-lived tokens for CLI/automation use cases.

    Tokens can also carry OpenAI-compatible facade policy: execution mode, model
    allowlist, force_thinking, and agent_id for clients such as Cursor that cannot
    send Motet extensions.

Dependencies:
    - click: CLI framework
    - motet_sdk.cli._api: API requests and their errors
    - motet_sdk.cli._auth: Authentication helper
    - motet_sdk.cli._output: --json and the failure contract

Usage:
    motet service-account create --name ci-deploy --tenant acme-corp        # deploy scope, 90 days
    motet service-account create --name cursor --scope api \
        --facade-mode agent --allowed-models 'openai/*,deepseek/*' \
        --force-thinking --agent-id cursor.backend
    motet service-account list [--json]
    motet service-account revoke <token>

Notes:
    - ``--scope deploy`` (the default) gives a token that reaches only the
      deploy routes (``motet deploy`` in CI); ``--scope api`` one that
      reaches every route its roles allow; ``--scope cost`` only the cost
      reads; ``--scope erase`` (with ``--roles tenant-admin``) only deleting
      all of a person's data. ``--expires-days`` is 90 by
      default, 365 at most
    - Tokens are prefixed with "sa_" for identification
    - Creating, listing and revoking need ``tenant-admin`` (own tenant, roles
      the caller holds) or a platform admin role (any tenant, any role); the
      API answers 403 otherwise. ``list`` without ``--tenant`` shows every
      tenant's accounts to a platform admin, the caller's own to a tenant admin
    - The project is ``--project``, else the stored credentials'
      ``X-Project-Id``, else ``MOTET_PROJECT_ID``, else ``default``
    - ``create --json`` and ``list --json`` print the API's answer
"""

from __future__ import annotations

import os
from typing import Optional

import click

from ._api import api_request, api_url_option
from ._auth import forget_service_account_token, get_api_headers, stack_key, store_credentials
from ._output import emit_json, json_option

API_TIMEOUT_SECONDS = 30


@click.group("service-account")
def service_account_group() -> None:
    """Manage service account tokens for automation."""
    pass


@service_account_group.command("create")
@click.option("--name", required=True, help="Service account name (e.g., 'ci-pipeline')")
@click.option("--tenant", help="Tenant ID (optional)")
@click.option("--project", help="Project ID (optional)")
@click.option(
    "--roles",
    default="",
    help="Comma-separated roles (e.g. 'ci'). Omit for none. A tenant admin grants only roles it holds.",
)
@click.option("--scope", type=click.Choice(["deploy", "api", "cost", "erase"]), default="deploy", show_default=True,
              help="deploy: only the deploy routes (motet deploy in CI); api: every route its roles allow; "
                   "cost: only the cost reads; erase: only deleting all of a person's data (with --roles tenant-admin)")
@click.option("--expires-days", default=90, type=click.IntRange(1, 365), show_default=True,
              help="Lifetime in days (365 at most)")
@click.option(
    "--facade-mode",
    type=click.Choice(["passthrough", "hosted_tools", "agent"]),
    help="OpenAI-compatible facade mode bound to this token (also its ceiling)",
)
@click.option(
    "--allowed-models",
    help=(
        "Comma-separated OpenAI facade model allowlist "
        "(e.g. 'openai/gpt-4o-mini,anthropic/*'). Omit to deny all facade models."
    ),
)
@click.option(
    "--force-thinking/--no-force-thinking",
    default=None,
    help=(
        "Enable Motet thinking for CAP_REASONING models even when the client omits "
        "reasoning opt-in (useful for Cursor BYOK). Omit to use server config default."
    ),
)
@click.option(
    "--force-thinking-effort",
    help="Default reasoning effort when --force-thinking applies (e.g. medium).",
)
@click.option(
    "--agent-id",
    help=(
        "Default Motet agent id for facade agent mode when the client omits "
        "motet_agent_id (e.g. cursor.backend)."
    ),
)
@click.option("--store", is_flag=True, help="Store token in ~/.motet/credentials.json")
@json_option()
@api_url_option()
def create_service_account(
    name: str,
    tenant: Optional[str],
    project: Optional[str],
    roles: str,
    scope: str,
    expires_days: int,
    facade_mode: Optional[str],
    allowed_models: Optional[str],
    force_thinking: Optional[bool],
    force_thinking_effort: Optional[str],
    agent_id: Optional[str],
    store: bool,
    as_json: bool,
    api_url: str,
) -> None:
    """Create a new service account token via the API."""
    headers = get_api_headers()
    resolved_tenant = tenant or headers.get("X-Tenant-Id") or os.getenv("MOTET_TENANT_ID")
    resolved_project = project or headers.get("X-Project-Id") or os.getenv("MOTET_PROJECT_ID") or "default"

    if not resolved_tenant:
        raise click.BadParameter("Tenant ID is required (use --tenant or MOTET_TENANT_ID)")
    if not resolved_project:
        raise click.BadParameter("Project ID is required (use --project or MOTET_PROJECT_ID)")

    payload = {
        "name": name,
        "tenant_id": resolved_tenant,
        "project_id": resolved_project,
        "roles": [r.strip() for r in roles.split(",") if r.strip()],
        "scope": scope,
        "expires_days": expires_days,
    }
    if facade_mode:
        payload["facade_mode"] = facade_mode
    if allowed_models:
        payload["allowed_models"] = [m.strip() for m in allowed_models.split(",") if m.strip()]
    if force_thinking is not None:
        payload["force_thinking"] = force_thinking
    if force_thinking_effort:
        payload["force_thinking_effort"] = force_thinking_effort
    if agent_id:
        payload["agent_id"] = agent_id

    response = api_request(
        "POST",
        f"{api_url.rstrip('/')}/api/v1/service-accounts",
        headers=headers,
        json=payload,
        timeout=API_TIMEOUT_SECONDS,
    )
    data = response.json()
    token = data["token"]
    if store:
        store_credentials(sa_token=token, api_url=api_url)
    if as_json:
        emit_json({**data, "stored": bool(store)})
        return

    click.echo(f"✅ Service account '{name}' created successfully!")
    click.echo("\n🔑 Token (save this - it won't be shown again):")
    click.echo(f"   {token}")
    click.echo("\n📋 Usage:")
    click.echo(f"   export MOTET_SERVICE_ACCOUNT_TOKEN='{token}'")
    click.echo("   motet deploy" if data.get("scope") == "deploy" else "   motet command list")
    click.echo(f"\n⏳ Scope {data.get('scope')}; expires {data.get('expires_at')}")

    if store:
        click.echo(f"\n💾 Token stored for {stack_key(api_url)} in ~/.motet/credentials.json")


@service_account_group.command("list")
@click.option("--tenant", help="Filter by tenant ID (omitted: every tenant for a platform admin, your own for a tenant admin)")
@click.option("--project", help="Filter by project ID")
@json_option()
@api_url_option()
def list_service_accounts(tenant: Optional[str], project: Optional[str], as_json: bool, api_url: str) -> None:
    """List service accounts via the API."""
    headers = get_api_headers()
    params = {}
    if tenant:
        params["tenant_id"] = tenant
    if project:
        params["project_id"] = project

    response = api_request(
        "GET",
        f"{api_url.rstrip('/')}/api/v1/service-accounts",
        headers=headers,
        params=params,
        timeout=API_TIMEOUT_SECONDS,
    )
    payload = response.json()
    if as_json:
        emit_json(payload)
        return
    accounts = payload.get("service_accounts", [])

    if not accounts:
        click.echo("No service accounts found.")
        return

    click.echo(f"\n🔑 Service Accounts ({len(accounts)}):")
    for account in accounts:
        click.echo(f"\n  Name: {account['name']}")
        click.echo(f"  Reference: {account['id']}")
        click.echo(f"  Principal: {account['principal_id']}")
        click.echo(f"  Tenant: {account.get('tenant_id') or '(none)'}")
        click.echo(f"  Project: {account.get('project_id') or '(none)'}")
        click.echo(f"  Roles: {', '.join(account.get('roles', []))}")
        click.echo(f"  Scope: {account.get('scope')}")
        click.echo(f"  Created: {account.get('created_at')}")
        click.echo(f"  Expires: {account.get('expires_at')}")
        if account.get("last_used_at"):
            click.echo(f"  Last Used: {account['last_used_at']}")
        if account.get("revoked_at"):
            click.echo(f"  ⚠️  Revoked: {account['revoked_at']}")


def token_reference(token_or_ref: str) -> str:
    """The reference the API names a token by (``sah_`` + 32 hex of its SHA-256); a reference is returned as is."""
    import hashlib

    if token_or_ref.startswith("sa_"):
        return "sah_" + hashlib.sha256(token_or_ref.encode("utf-8")).hexdigest()[:32]
    return token_or_ref


@service_account_group.command("revoke")
@click.argument("token")
@api_url_option()
def revoke_service_account(token: str, api_url: str) -> None:
    """Revoke a service account by its reference (``sah_*`` from ``list``) or its token.

    A token is turned into its reference here, so it never travels in the URL.
    """
    headers = get_api_headers()
    api_request(
        "DELETE",
        f"{api_url.rstrip('/')}/api/v1/service-accounts/{token_reference(token)}",
        headers=headers,
        timeout=API_TIMEOUT_SECONDS,
    )

    click.echo("✅ Service account token revoked successfully!")

    if forget_service_account_token(token, api_url):
        click.echo("💾 Token removed from stored credentials")


__all__ = ["service_account_group"]
