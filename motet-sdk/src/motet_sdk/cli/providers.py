"""
Motet - Providers CLI

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-23

Description:
    An organization's model provider keys over /api/v1/providers: list
    whose key each provider's calls use, set or replace a key (checked
    with the provider before it is stored), test it again, remove it. A
    key is read from a file, an environment variable or an unechoed
    prompt, never from the command line, and is never printed.

Dependencies:
    - click: CLI framework
    - motet_sdk.cli._api: api_request, api_url_option, normalize_base_url
    - motet_sdk.cli._auth: get_api_headers

Usage:
    motet providers list [--tenant T] [--json]
    motet providers set openai [--from-file F | --from-env VAR] [--base-url URL] [--organization O]
                                   [--project P] [--price MODEL=IN/OUT ...] [--tenant T]
    motet providers test openai [--tenant T]
    motet providers remove openai [--tenant T]
    motet providers policy show [--tenant-id T] [--json]
    motet providers policy set [--tenant-id T] [--fallback PROVIDER=on|off ...] [--default-fallback on|off]
                                   [--allowance USD --period once|month --on-exhausted refuse|warn|bill_overage]
                                   [--markup PCT] [--own-key-only PROVIDER ...]
    motet providers policy clear --tenant-id T

Notes:
    - ``--price my-llama=0.2/0.6`` declares USD per million input/output
      tokens for a model the catalog does not price as the organization pays.
    - ``policy set`` without ``--tenant-id`` sets the platform default
      (platform admins); with it, the tenant's override. A tenant's admin
      may only pass ``--own-key-only`` for its own tenant. A set replaces
      the whole default or override with what the flags say.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Dict, Optional, Tuple
from urllib.parse import quote

import click

from ._api import api_request, api_url_option, normalize_base_url
from ._auth import get_api_headers
from ._output import emit_json, json_option

API_TIMEOUT = 60

_SOURCE_LABELS = {"tenant": "own key", "principal": "your key", "platform": "platform key", None: "no key"}


def _url(api_url: str, path: str = "", tenant: Optional[str] = None) -> Tuple[str, Dict[str, str]]:
    return f"{normalize_base_url(api_url)}/api/v1/providers{path}", ({"tenant_id": tenant} if tenant else {})


def _echo_row(row: Dict[str, Any]) -> None:
    own = row.get("own_key") or {}
    line = f"{row.get('label', row.get('provider')):<10} {_SOURCE_LABELS.get(row.get('key_source'), 'no key'):<13}"
    if own:
        line += f" …{own.get('last_four', '')}"
        if own.get("base_url"):
            line += f" via {own['base_url']}"
        if own.get("tested_at"):
            line += f"  tested {own['tested_at']}"
    elif row.get("refusal"):
        line += f" ({row['refusal']})"
    if not row.get("platform_fallback"):
        line += "  [own key only]"
    click.echo(line)
    for model in own.get("unpriced_models") or []:
        click.echo(f"{'':<10} warning: {model} has no price; its calls are recorded unpriced")


@click.group("providers")
def providers_group() -> None:
    """The organization's model provider keys (API: /api/v1/providers)."""


@providers_group.command("list")
@click.option("--tenant", default=None, help="The organization (a platform admin may name any; default: yours)")
@json_option(help="Print the API's answer as JSON")
@api_url_option()
def list_cmd(tenant: Optional[str], as_json: bool, api_url: str) -> None:
    """Per provider: whose key a call would use, and the organization's own key (last four, endpoint, tested)."""
    url, params = _url(api_url, tenant=tenant)
    body = api_request("GET", url, headers=get_api_headers(), params=params, timeout=API_TIMEOUT).json()
    if as_json:
        emit_json(body)
        return
    click.echo(f"Organization: {body.get('tenant_id')}")
    for row in body.get("providers") or []:
        _echo_row(row)


def _prices(values: Tuple[str, ...]) -> Dict[str, Dict[str, float]]:
    out: Dict[str, Dict[str, float]] = {}
    for item in values:
        try:
            model, rates = item.split("=", 1)
            per_in, per_out = rates.split("/", 1)
            out[model.strip()] = {"input_per_mtok": float(per_in), "output_per_mtok": float(per_out)}
        except ValueError:
            raise click.UsageError(f"--price {item!r}: expected MODEL=INPUT/OUTPUT in USD per million tokens") from None
    return out


@providers_group.command("summary")
@json_option(help="Print the API's answer as JSON")
@api_url_option()
def summary_cmd(as_json: bool, api_url: str) -> None:
    """One line per organization: which providers it brings its own key for (platform admins)."""
    url, params = _url(api_url, "/summary")
    body = api_request("GET", url, headers=get_api_headers(), params=params, timeout=API_TIMEOUT).json()
    if as_json:
        emit_json(body)
        return
    for row in body.get("tenants") or []:
        click.echo(f"{row.get('tenant_id'):<24} {row.get('summary')}")
    click.echo(f"{len(body.get('tenants') or [])} organization(s)")


@providers_group.command("set")
@click.argument("provider")
@click.option("--from-file", "from_file", type=click.Path(exists=True, dir_okay=False),
              help="Read the key from a file (its trailing newline dropped)")
@click.option("--from-env", "from_env", default=None, help="Read the key from this environment variable")
@click.option("--base-url", default=None, help="An OpenAI-compatible endpoint to call instead of the provider's (https)")
@click.option("--organization", default=None, help="Provider organization id")
@click.option("--project", default=None, help="Provider project id")
@click.option("--price", "prices", multiple=True, help="MODEL=INPUT/OUTPUT, USD per million tokens (repeatable)")
@click.option("--tenant", default=None, help="The organization (a platform admin may name any; default: yours)")
@api_url_option()
def set_cmd(provider: str, from_file: Optional[str], from_env: Optional[str], base_url: Optional[str],
            organization: Optional[str], project: Optional[str], prices: Tuple[str, ...], tenant: Optional[str],
            api_url: str) -> None:
    """Set or replace the organization's key for PROVIDER; it is stored only when the provider accepts it."""
    if from_file and from_env:
        raise click.UsageError("Give --from-file or --from-env, not both")
    if from_file:
        key = Path(from_file).read_text(encoding="utf-8").rstrip("\n")
    elif from_env:
        key = os.environ.get(from_env, "")
    else:
        key = click.prompt(f"{provider} API key", hide_input=True)
    if not key.strip():
        raise click.UsageError("The key is empty")
    body: Dict[str, Any] = {"api_key": key.strip(), "base_url": base_url, "organization": organization,
                            "project": project, "models": _prices(prices)}
    url, params = _url(api_url, f"/{quote(provider, safe='')}/key", tenant)
    answer = api_request("PUT", url, headers=get_api_headers(), params=params, json=body, timeout=API_TIMEOUT).json()
    click.echo(("stored: " if answer.get("ok") else "not stored: ") + str(answer.get("message") or ""))
    if answer.get("status"):
        _echo_row(answer["status"])
    if not answer.get("ok"):
        raise SystemExit(1)


@providers_group.command("test")
@click.argument("provider")
@click.option("--tenant", default=None, help="The organization (a platform admin may name any; default: yours)")
@api_url_option()
def test_cmd(provider: str, tenant: Optional[str], api_url: str) -> None:
    """Check the organization's stored key for PROVIDER with the provider again."""
    url, params = _url(api_url, f"/{quote(provider, safe='')}/test", tenant)
    answer = api_request("POST", url, headers=get_api_headers(), params=params, timeout=API_TIMEOUT).json()
    click.echo(("ok: " if answer.get("ok") else "failed: ") + str(answer.get("message") or ""))
    if not answer.get("ok"):
        raise SystemExit(1)


@providers_group.command("remove")
@click.argument("provider")
@click.option("--tenant", default=None, help="The organization (a platform admin may name any; default: yours)")
@api_url_option()
def remove_cmd(provider: str, tenant: Optional[str], api_url: str) -> None:
    """Remove the organization's key for PROVIDER."""
    url, params = _url(api_url, f"/{quote(provider, safe='')}/key", tenant)
    _echo_row(api_request("DELETE", url, headers=get_api_headers(), params=params, timeout=API_TIMEOUT).json())


# --- the provider policy: who may use the platform's keys, and on what terms ---


@providers_group.group("policy")
def policy_group() -> None:
    """Who may use the platform's model keys: fallback per provider, allowance, markup."""


def _echo_policy(body: Dict[str, Any], as_json: bool) -> None:
    if as_json:
        emit_json(body)
        return
    effective = body.get("effective") or {}
    click.echo(f"Organization: {body.get('tenant_id') or '(platform default)'}")
    for provider, allowed in sorted((effective.get("fallback") or {}).items()):
        note = " (own key only, by the organization)" if provider in (effective.get("own_keys_only") or []) else ""
        click.echo(f"  {provider:<10} platform key {'allowed' if allowed else 'not allowed'}{note}")
    allowance = effective.get("allowance")
    if allowance:
        click.echo(f"  allowance  ${allowance['usd']:.2f} per {allowance['period']}, then {allowance['on_exhausted']}"
                   f" (used ${float(body.get('allowance_used_usd') or 0):.2f})")
    else:
        click.echo("  allowance  none")
    click.echo(f"  markup     {float(effective.get('markup_pct') or 0):g}%")
    if not effective.get("own_endpoints", True):
        click.echo("  endpoints  the organization's own model endpoints are not allowed")


@policy_group.command("show")
@click.option("--tenant-id", default=None, help="The organization (default: yours; 'platform' for the default)")
@json_option(help="Print the API's answer as JSON")
@api_url_option()
def policy_show(tenant_id: Optional[str], as_json: bool, api_url: str) -> None:
    """The default, the organization's override and the policy its calls run under."""
    url, params = _url(api_url, "/policy", tenant_id)
    _echo_policy(api_request("GET", url, headers=get_api_headers(), params=params, timeout=API_TIMEOUT).json(),
                 as_json)


def _switch(value: str, flag: str) -> bool:
    if value.lower() in ("on", "true", "yes"):
        return True
    if value.lower() in ("off", "false", "no"):
        return False
    raise click.UsageError(f"{flag}: expected on or off, not {value!r}")


@policy_group.command("set")
@click.option("--tenant-id", default=None, help="The organization's override (default: the platform default)")
@click.option("--fallback", "fallbacks", multiple=True, help="PROVIDER=on|off: may the platform's key be used")
@click.option("--default-fallback", default=None, help="on|off for every provider not named")
@click.option("--allowance", type=float, default=None, help="USD of platform-key spend covered per period")
@click.option("--period", type=click.Choice(["once", "month"]), default="month", show_default=True)
@click.option("--on-exhausted", type=click.Choice(["refuse", "warn", "bill_overage"]), default="refuse",
              show_default=True)
@click.option("--markup", type=float, default=None, help="Percent over cost platform-key spend is billed at")
@click.option("--own-key-only", "own_key_only", multiple=True, help="A provider the organization uses only its own key for")
@click.option("--own-endpoints", type=click.Choice(["on", "off"]), default=None,
              help="Whether organizations (or the one named) may use model endpoints of their own")
@json_option(help="Print the API's answer as JSON")
@api_url_option()
def policy_set(tenant_id: Optional[str], fallbacks: Tuple[str, ...], default_fallback: Optional[str],
               allowance: Optional[float], period: str, on_exhausted: str, markup: Optional[float],
               own_key_only: Tuple[str, ...], own_endpoints: Optional[str], as_json: bool, api_url: str) -> None:
    """Replace the platform default (no --tenant-id) or an organization's override with what the flags say."""
    body: Dict[str, Any] = {"providers": {}, "own_keys_only": list(own_key_only)}
    for item in fallbacks:
        provider, _, value = item.partition("=")
        if not provider or not value:
            raise click.UsageError(f"--fallback {item!r}: expected PROVIDER=on|off")
        body["providers"][provider.strip().lower()] = {"platform_fallback": _switch(value, "--fallback")}
    if default_fallback is not None:
        body["default"] = {"platform_fallback": _switch(default_fallback, "--default-fallback")}
    if allowance is not None:
        body["allowance"] = {"usd": allowance, "period": period, "on_exhausted": on_exhausted}
    if markup is not None:
        body["markup_pct"] = markup
    if own_endpoints is not None:
        body["own_endpoints"] = own_endpoints == "on"
    if tenant_id and tenant_id.strip().lower() != "platform":
        url = f"{normalize_base_url(api_url)}/api/v1/tenants/{quote(tenant_id, safe='')}/provider-policy"
    else:
        url = f"{normalize_base_url(api_url)}/api/v1/providers/policy"
    _echo_policy(api_request("PUT", url, headers=get_api_headers(), json=body, timeout=API_TIMEOUT).json(), as_json)


@policy_group.command("clear")
@click.option("--tenant-id", required=True, help="The organization whose override to drop")
@json_option(help="Print the API's answer as JSON")
@api_url_option()
def policy_clear(tenant_id: str, as_json: bool, api_url: str) -> None:
    """Drop an organization's override so it inherits the default again (its own choices kept)."""
    url = f"{normalize_base_url(api_url)}/api/v1/tenants/{quote(tenant_id, safe='')}/provider-policy"
    _echo_policy(api_request("DELETE", url, headers=get_api_headers(), timeout=API_TIMEOUT).json(), as_json)
