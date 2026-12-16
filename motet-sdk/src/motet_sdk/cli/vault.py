"""
Motet - Vault CLI

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-30

Description:
    CLI for vault credentials and MCP — calls /api/v1/vault.
    List, get, store, retrieve, delete credentials; MCP env/servers; health, stats.
    ``mcp-env`` shows which of an MCP server's variables are set and by
    which credential (your own lockbox entry, your organization's key, the
    platform's), or why one is missing. It prints no value.
    ``store``, ``retrieve`` and ``delete`` need the organization's admin,
    and each leaves an Audit row; ``list`` gives any other member the names
    only. ``store`` and ``retrieve`` act in the caller's organization;
    ``--tenant`` names another, which only a platform admin may (the
    platform's OAuth client for a catalog server lives in ``platform``).

Dependencies:
    - click: CLI framework
    - motet_sdk.cli._auth: get_api_headers
    - motet_sdk.cli._api: api_request, normalize_base_url
    - motet_sdk.cli._output: --json and the failure contract

Usage:
    motet vault list
    motet vault get <credential_id>
    motet vault store --id <id> --data '{"api_key":"val"}' --type api_key --scope principal
    motet vault retrieve --key <credential_key>
    motet vault store --tenant platform --id oauth:client_credentials:google_workspace \
        --type oauth_token --scope global --data '{"client_id":"…","client_secret":"…"}'
    motet vault delete <credential_id>
    motet vault mcp-env --server <mcp_server_id>
    motet vault mcp-servers
    motet vault health
    motet vault stats
"""

from __future__ import annotations

import json
from typing import Any, Dict, Optional

import click

from ._api import api_request, api_url_option, normalize_base_url
from ._auth import get_api_headers
from ._output import emit_json, json_flag, json_option

API_TIMEOUT = 30

CRED_TYPES = ["api_key", "bearer_token", "oauth_token", "database_password", "ssh_key"]
SCOPES = ["global", "project", "tenant", "principal"]


@click.group("vault")
def vault_group() -> None:
    """Manage vault credentials and MCP (API: /api/v1/vault)."""
    pass


@vault_group.command("list")
@click.option("--credential-type", help=f"Filter by type: {', '.join(CRED_TYPES)}")
@json_option()
@api_url_option()
def list_credentials(credential_type: Optional[str], as_json: bool, api_url: str) -> None:
    """List credentials (GET /api/v1/vault/credentials)."""
    base = normalize_base_url(api_url)
    params = {}
    if credential_type:
        params["credential_type"] = credential_type
    r = api_request(
        "GET", f"{base}/api/v1/vault/credentials", headers=get_api_headers(), params=params, timeout=API_TIMEOUT
    )
    data = r.json()
    if data.get("status") == "error":
        raise click.ClickException(data.get("error", "List failed"))
    if as_json:
        emit_json(data)
        return
    creds = data.get("credentials", [])
    click.echo(f"Total: {len(creds)}\n")
    for c in creds:
        # A member's listing carries names only; an admin's the type, scope and description too.
        fields = [c.get("credential_id"), c.get("credential_type"), c.get("scope"), c.get("description")]
        click.echo("  " + "  ".join(str(f) for f in fields if f))


@vault_group.command("get")
@click.argument("credential_id")
@json_flag()
@api_url_option()
def get_credential(credential_id: str, api_url: str) -> None:
    """Get credential metadata (GET /api/v1/vault/credentials/{id}). Does not return secret data."""
    base = normalize_base_url(api_url)
    r = api_request(
        "GET", f"{base}/api/v1/vault/credentials/{credential_id}", headers=get_api_headers(), timeout=API_TIMEOUT
    )
    data = r.json()
    if data.get("status") == "error":
        raise click.ClickException(data.get("error", "Get failed"))
    emit_json(data.get("credential", data))


@vault_group.command("store")
@click.option("--id", "credential_id", required=True, help="Credential ID")
@click.option("--data", required=True, help="JSON credential data (e.g. {\"api_key\": \"xxx\"})")
@click.option("--type", "credential_type", required=True, type=click.Choice(CRED_TYPES), help="Credential type")
@click.option("--scope", required=True, type=click.Choice(SCOPES), help="Scope")
@click.option("--description", default="", help="Description")
@click.option("--tenant", "tenant_id", default=None,
              help="Organization to store in (default: the one the command acts in; another needs a platform admin)")
@api_url_option()
def store_credential(
    credential_id: str,
    data: str,
    credential_type: str,
    scope: str,
    description: str,
    tenant_id: Optional[str],
    api_url: str,
) -> None:
    """Store a credential (POST /api/v1/vault/credentials); the organization's admin only."""
    base = normalize_base_url(api_url)
    payload = {
        "credential_id": credential_id,
        "credential_data": json.loads(data),
        "credential_type": credential_type,
        "scope": scope,
        "description": description,
    }
    if tenant_id:
        payload["tenant_id"] = tenant_id
    r = api_request(
        "POST", f"{base}/api/v1/vault/credentials", headers=get_api_headers(), json=payload, timeout=API_TIMEOUT
    )
    out = r.json()
    if out.get("success"):
        click.echo("✅ Credential stored.")
    else:
        raise click.ClickException(out.get("error_message", "Store failed"))


@vault_group.command("retrieve")
@click.option("--key", "credential_key", required=True, help="Credential key to retrieve")
@click.option("--tenant", "tenant_id", default=None,
              help="Organization to read in (default: the one the command acts in; another needs a platform admin)")
@json_flag()
@api_url_option()
def retrieve_credential(credential_key: str, tenant_id: Optional[str], api_url: str) -> None:
    """Retrieve credential data (POST /api/v1/vault/credentials/retrieve); the organization's admin only."""
    base = normalize_base_url(api_url)
    payload: dict = {"credential_key": credential_key}
    if tenant_id:
        payload["tenant_id"] = tenant_id
    r = api_request(
        "POST", f"{base}/api/v1/vault/credentials/retrieve", headers=get_api_headers(), json=payload, timeout=API_TIMEOUT
    )
    out = r.json()
    if not out.get("success"):
        raise click.ClickException(out.get("error_message", "Retrieve failed"))
    # Don't echo raw secret data by default; allow --show for scripts
    emit_json(out.get("credential_data") or {})


@vault_group.command("delete")
@click.argument("credential_id")
@api_url_option()
def delete_credential(credential_id: str, api_url: str) -> None:
    """Delete a credential (DELETE /api/v1/vault/credentials); the organization's admin only."""
    base = normalize_base_url(api_url)
    r = api_request(
        "DELETE", f"{base}/api/v1/vault/credentials", headers=get_api_headers(), json={"credential_id": credential_id}, timeout=API_TIMEOUT
    )
    out = r.json()
    if out.get("success"):
        click.echo("✅ Credential deleted.")
    else:
        raise click.ClickException(out.get("error_message", "Delete failed"))


def _credential_words(credential: Dict[str, Any]) -> str:
    """Which credential fills a variable, in words: whose it is and what the platform keeps beside it."""
    whose, kind = credential.get("whose"), credential.get("kind")
    if whose == "platform":
        return "the platform's"
    if whose != "person":
        return "set by your organization"
    if kind == "sign_in":
        words = "your sign-in"
    elif kind == "token":
        words = "your token" + (f" ending {credential['last4']}" if credential.get("last4") else "")
    else:
        words = "a credential you stored"
    if credential.get("account"):
        words += f", as {credential['account']}"
    if credential.get("scope"):
        words += ", every project" if credential["scope"] == "organization" else ", this project's own"
    return words


def _missing_words(variable: Dict[str, Any], mcp_server_id: str) -> str:
    """Why a variable is missing, and the command that would set it where there is one."""
    credential = variable.get("credential") or {}
    reason, entry = variable.get("reason"), credential.get("entry") or mcp_server_id
    connect = f"motet lockbox {'connect' if credential.get('kind') == 'sign_in' else 'add'} {entry}"
    if reason == "not_connected":
        return f"not connected ({connect})"
    if reason == "not_allowed":
        return f"not allowed: {_credential_words(credential)} (motet lockbox allow {entry} {mcp_server_id})"
    if reason == "needs_reconnect":
        return f"needs reconnecting: {_credential_words(credential)} ({connect})"
    if reason == "not_a_person":
        return "only a signed-in person has an entry for it"
    return "not set up by the platform" if credential.get("whose") == "platform" else "not set up by your organization"


@vault_group.command("mcp-env")
@click.option("--server", "mcp_server_id", required=True, help="MCP server ID")
@json_option(help="Print the variables as JSON")
@api_url_option()
def mcp_env(mcp_server_id: str, as_json: bool, api_url: str) -> None:
    """Show which of an MCP server's variables are set, and by which credential. Never a value.

    One line a variable: its name, set or missing, and which credential
    fills it (your own lockbox entry, your organization's key, the
    platform's) or why it is missing.
    """
    base = normalize_base_url(api_url)
    r = api_request(
        "POST", f"{base}/api/v1/vault/mcp/environment", headers=get_api_headers(), json={"mcp_server_id": mcp_server_id}, timeout=API_TIMEOUT
    )
    data = r.json()
    if not data.get("success"):
        raise click.ClickException(data.get("error_message", "MCP env failed"))
    variables = list(data.get("variables") or [])
    if as_json:
        emit_json(variables)
        return
    if not variables:
        click.echo(f"No credential fills a variable of {mcp_server_id}.")
        return
    width = max(len(str(variable.get("name") or "")) for variable in variables)
    for variable in variables:
        is_set = variable.get("status") == "set"
        words = _credential_words(variable.get("credential") or {}) if is_set else _missing_words(variable, mcp_server_id)
        click.echo(f"{str(variable.get('name') or ''):<{width}}  {'set    ' if is_set else 'missing'}  {words}")


@vault_group.command("mcp-servers")
@json_flag()
@api_url_option()
def mcp_servers(api_url: str) -> None:
    """List supported MCP servers (GET /api/v1/vault/mcp/servers)."""
    base = normalize_base_url(api_url)
    r = api_request("GET", f"{base}/api/v1/vault/mcp/servers", headers=get_api_headers(), timeout=API_TIMEOUT)
    emit_json(r.json())


@vault_group.command("health")
@json_flag()
@api_url_option()
def health(api_url: str) -> None:
    """Vault health check (GET /api/v1/vault/health)."""
    base = normalize_base_url(api_url)
    r = api_request("GET", f"{base}/api/v1/vault/health", headers=get_api_headers(), timeout=API_TIMEOUT)
    emit_json(r.json())


@vault_group.command("stats")
@json_flag()
@api_url_option()
def stats(api_url: str) -> None:
    """Vault stats (GET /api/v1/vault/stats)."""
    base = normalize_base_url(api_url)
    r = api_request("GET", f"{base}/api/v1/vault/stats", headers=get_api_headers(), timeout=API_TIMEOUT)
    emit_json(r.json())


@vault_group.command("metrics")
@json_flag()
@api_url_option()
def metrics(api_url: str) -> None:
    """Vault client metrics (GET /api/v1/vault/metrics)."""
    base = normalize_base_url(api_url)
    r = api_request("GET", f"{base}/api/v1/vault/metrics", headers=get_api_headers(), timeout=API_TIMEOUT)
    emit_json(r.json())


__all__ = ["vault_group"]
