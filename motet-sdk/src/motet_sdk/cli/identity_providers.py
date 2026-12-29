"""
Motet - Identity Providers CLI

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-28

Description:
    CLI for the identity providers an organization trusts, via
    /api/v1/identity-providers. A provider is another sign-in (the
    organization's own application, or the service it signs its customers
    in with) whose tokens Motet accepts for that organization: its people
    work in the provider's one project, on its surfaces, with the limited
    role. Every command needs the organization's admin. ``--tenant-id``
    names another organization (the platform role).

Dependencies:
    - click: CLI framework
    - motet_sdk.cli._api / _auth: HTTP helpers

Usage:
    motet identity-providers list
    motet identity-providers add portal --issuer https://login.acme.example \\
        --audience acme-portal --project support --surface partner_portal \\
        --origin https://portal.acme.example
    motet identity-providers add backend --issuer https://api.acme.example \\
        --audience motet --project support --surface partner_portal --public-key-file key.jwk.json
    motet identity-providers update portal --daily-limit-usd 25
    motet identity-providers people portal --all
    motet identity-providers disable portal
    motet identity-providers delete portal

Notes:
    - ``add`` with neither ``--jwks-url`` nor ``--public-key-file`` reads
      the key endpoint from the issuer's OpenID configuration
    - A public key file holds one JWK or a JWKS (``{"keys": [...]}``):
      RSA of 2048 bits or more, P-256 or Ed25519; never a private key
    - ``delete`` needs the provider disabled first
    - ``people`` lists those who have called Motet through the provider,
      most recently seen first: one page (``--limit``, 200 at most), or
      every page with ``--all``
"""

from __future__ import annotations

import json
from typing import Any, Callable, Dict, List, Optional, Tuple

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


def _public_keys(path: Optional[str]) -> Optional[List[Dict[str, Any]]]:
    """The JWKs in a key file: one JWK, or a JWKS's ``keys``."""
    if not path:
        return None
    try:
        with open(path, "r", encoding="utf-8") as handle:
            document = json.load(handle)
    except (OSError, ValueError) as exc:
        raise click.ClickException(f"{path}: not a readable JSON key file ({exc})") from exc
    keys = document.get("keys") if isinstance(document, dict) and "keys" in document else [document]
    if not isinstance(keys, list) or not all(isinstance(key, dict) for key in keys):
        raise click.ClickException(f"{path}: expected one JWK or a JWKS ({{\"keys\": [...]}})")
    return keys


def field_options(command: Callable[..., Any]) -> Callable[..., Any]:
    """The options ``add`` and ``update`` share: one per field of a provider."""
    options = [
        click.option("--issuer", help="The token's iss claim, compared exactly"),
        click.option("--audience", "audiences", multiple=True, help="An audience accepted (repeat; 1 to 5)"),
        click.option("--audience-claim", type=click.Choice(["aud", "azp", "client_id"]),
                     help="The claim that holds the audience (default: aud)"),
        click.option("--jwks-url", help="The https key endpoint (a JWKS document)"),
        click.option("--public-key-file", type=click.Path(exists=True, dir_okay=False),
                     help="A JWK or JWKS file of public keys, for an application that signs its own tokens"),
        click.option("--project", "project_id", help="The one project this provider's people work in"),
        click.option("--surface", "surfaces", multiple=True,
                     help="A surface its people may use (repeat; 1 to 5; the first is the default)"),
        click.option("--origin", "origins", multiple=True,
                     help="A browser origin the application runs on (repeat; up to 10)"),
        click.option("--max-token-seconds", type=int, help="The longest token lifetime accepted (60 to 86400)"),
        click.option("--name-claim", help="The claim shown as the person's name ('none' keeps no name)"),
        click.option("--daily-limit-usd", type=float, help="What its people together may spend in a day (0: no limit)"),
        click.option("--monthly-limit-usd", type=float, help="What its people together may spend in a month (0: no limit)"),
    ]
    for option in reversed(options):
        command = option(command)
    return command


def _fields(issuer: Optional[str], audiences: Tuple[str, ...], audience_claim: Optional[str],
            jwks_url: Optional[str], public_key_file: Optional[str], project_id: Optional[str],
            surfaces: Tuple[str, ...], origins: Tuple[str, ...], max_token_seconds: Optional[int],
            name_claim: Optional[str], daily_limit_usd: Optional[float],
            monthly_limit_usd: Optional[float]) -> Dict[str, Any]:
    """The request body: only the fields the command line gave."""
    given: Dict[str, Any] = {
        "issuer": issuer, "audiences": list(audiences) or None, "audience_claim": audience_claim,
        "jwks_url": jwks_url, "public_keys": _public_keys(public_key_file), "project_id": project_id,
        "surfaces": list(surfaces) or None, "origins": list(origins) or None,
        "max_token_seconds": max_token_seconds, "name_claim": name_claim,
        "daily_limit_usd": daily_limit_usd, "monthly_limit_usd": monthly_limit_usd,
    }
    return {name: value for name, value in given.items() if value is not None}


def _show(provider: Dict[str, Any]) -> None:
    state = "disabled" if provider.get("disabled_at") else "enabled"
    click.echo(f"  • {provider.get('provider_id')}: {provider.get('issuer')} [{state}]")
    click.echo(f"    project {provider.get('project_id')}, surfaces {', '.join(provider.get('surfaces') or [])}")
    keys = provider.get("jwks_url") or f"{len(provider.get('public_keys') or [])} stored public key(s)"
    click.echo(f"    keys: {keys}")
    if provider.get("origins"):
        click.echo(f"    origins: {', '.join(provider['origins'])}")
    limits = [f"{period} ${provider[name]:,.2f}" for period, name in
              (("daily", "daily_limit_usd"), ("monthly", "monthly_limit_usd")) if provider.get(name)]
    if limits:
        click.echo(f"    spend limits: {', '.join(limits)}")


@click.group("identity-providers")
def identity_providers_group() -> None:
    """The identity providers an organization trusts (API: /api/v1/identity-providers)."""
    pass


@identity_providers_group.command("list")
@json_option(help="Print raw JSON")
@tenant_option
@api_url_option()
def list_providers(as_json: bool, tenant_id: Optional[str], api_url: str) -> None:
    """List the organization's identity providers."""
    data = api_request("GET", f"{_base(api_url)}/api/v1/identity-providers", headers=get_api_headers(),
                       params=_params(tenant_id), timeout=API_TIMEOUT).json()
    if as_json:
        emit_json(data)
        return
    providers: List[Dict[str, Any]] = data.get("providers") or []
    click.echo(f"Identity providers of {data.get('tenant_id')} ({len(providers)})")
    for provider in providers:
        _show(provider)


@identity_providers_group.command("add")
@click.argument("provider_id")
@field_options
@tenant_option
@api_url_option()
def add_provider(provider_id: str, tenant_id: Optional[str], api_url: str, **fields: Any) -> None:
    """Trust another sign-in for the organization (its admin)."""
    payload = {"provider_id": provider_id, **_fields(**fields)}
    data = api_request("POST", f"{_base(api_url)}/api/v1/identity-providers", headers=get_api_headers(),
                       params=_params(tenant_id), json=payload, timeout=API_TIMEOUT).json()
    click.echo(f"Added identity provider {data.get('provider_id')}")
    _show(data)


@identity_providers_group.command("update")
@click.argument("provider_id")
@field_options
@tenant_option
@api_url_option()
def update_provider(provider_id: str, tenant_id: Optional[str], api_url: str, **fields: Any) -> None:
    """Change a provider's fields; only the options given change."""
    payload = _fields(**fields)
    if not payload:
        raise click.ClickException("Nothing to change: give at least one option")
    data = api_request("PATCH", f"{_base(api_url)}/api/v1/identity-providers/{provider_id}", headers=get_api_headers(),
                       params=_params(tenant_id), json=payload, timeout=API_TIMEOUT).json()
    click.echo(f"Changed identity provider {data.get('provider_id')}")
    _show(data)


def _set_disabled(provider_id: str, disabled: bool, tenant_id: Optional[str], api_url: str) -> None:
    data = api_request("PATCH", f"{_base(api_url)}/api/v1/identity-providers/{provider_id}", headers=get_api_headers(),
                       params=_params(tenant_id), json={"disabled": disabled}, timeout=API_TIMEOUT).json()
    click.echo(f"{'Disabled' if disabled else 'Enabled'} identity provider {data.get('provider_id')}")


@identity_providers_group.command("people")
@click.argument("provider_id")
@click.option("--limit", type=click.IntRange(1, 200), default=50, show_default=True, help="People a page")
@click.option("--all", "every", is_flag=True, help="Read every page, not only the first")
@json_option(help="Print raw JSON")
@tenant_option
@api_url_option()
def provider_people(provider_id: str, limit: int, every: bool, as_json: bool, tenant_id: Optional[str],
                    api_url: str) -> None:
    """List the people a provider has signed in, most recently seen first."""
    people: List[Dict[str, Any]] = []
    data: Dict[str, Any] = {}
    cursor: Optional[str] = None
    while True:
        params = {**_params(tenant_id), "limit": str(limit), **({"cursor": cursor} if cursor else {})}
        data = api_request("GET", f"{_base(api_url)}/api/v1/identity-providers/{provider_id}/people",
                           headers=get_api_headers(), params=params, timeout=API_TIMEOUT).json()
        people.extend(data.get("people") or [])
        cursor = data.get("next_cursor")
        if not every or not cursor:
            break
    total = data.get("total", len(people))
    if as_json:
        emit_json({**data, "people": people})
        return
    click.echo(f"People of {provider_id} in {data.get('tenant_id')} ({len(people)} of {total})")
    for person in people:
        name = f" {person['display_name']}" if person.get("display_name") else ""
        click.echo(f"  • {person.get('principal_id')}{name}  last seen {person.get('last_seen_at') or '-'}")
    if cursor:
        click.echo("More people follow: use --all for every page.")


@identity_providers_group.command("disable")
@click.argument("provider_id")
@tenant_option
@api_url_option()
def disable_provider(provider_id: str, tenant_id: Optional[str], api_url: str) -> None:
    """Stop accepting a provider's tokens."""
    _set_disabled(provider_id, True, tenant_id, api_url)


@identity_providers_group.command("enable")
@click.argument("provider_id")
@tenant_option
@api_url_option()
def enable_provider(provider_id: str, tenant_id: Optional[str], api_url: str) -> None:
    """Accept a disabled provider's tokens again."""
    _set_disabled(provider_id, False, tenant_id, api_url)


@identity_providers_group.command("delete")
@click.argument("provider_id")
@tenant_option
@api_url_option()
def delete_provider(provider_id: str, tenant_id: Optional[str], api_url: str) -> None:
    """Delete a disabled provider."""
    api_request("DELETE", f"{_base(api_url)}/api/v1/identity-providers/{provider_id}", headers=get_api_headers(),
                params=_params(tenant_id), timeout=API_TIMEOUT)
    click.echo(f"Deleted identity provider {provider_id}")
