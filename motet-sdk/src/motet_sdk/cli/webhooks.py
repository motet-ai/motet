"""
Motet - Webhooks CLI: a tenant's webhook sources

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-08

Description:
    ``motet webhooks`` registers the senders whose webhooks a tenant
    receives (``/api/v1/webhooks``): each source's URL, kind and counters;
    ``create`` and ``rotate`` print a generated signing secret once.
    ``send`` signs and posts a body to a generic source, as a sender would
    (``motet_sdk.webhooks.sign_generic``), for a test.

Dependencies:
    - click: CLI framework
    - motet_sdk.cli._api / _auth: requests with the saved token
    - motet_sdk.webhooks: the generic signature, for ``send``

Usage:
    motet webhooks list [--tenant-id acme] [--json]
    motet webhooks create github --kind github
    motet webhooks create orders --kind generic --project sales
    motet webhooks create stripe --kind stripe --secret whsec_...
    motet webhooks rotate github
    motet webhooks disable github ; motet webhooks enable github
    motet webhooks delete github --yes
    motet webhooks send orders --tenant-id acme --secret "$SECRET" --type order.created --data '{"id": 1}'

Notes:
    - A tenant admin manages their own tenant's sources; a platform admin
      names one with ``--tenant-id``.
"""

from __future__ import annotations

import json
import uuid
from typing import Any, Dict, Optional

import click

from ._api import api_request, api_url_option, normalize_base_url
from ._auth import get_api_headers
from ._output import emit_json, json_option

API_TIMEOUT = 60


def _url(api_url: str, suffix: str = "") -> str:
    return f"{normalize_base_url(api_url)}/api/v1/webhooks{suffix}"


def _params(tenant_id: Optional[str]) -> Optional[Dict[str, str]]:
    return {"tenant_id": tenant_id} if tenant_id else None


def _show(source: Dict[str, Any]) -> None:
    state = "enabled" if source.get("enabled") else "disabled"
    click.echo(f"{source.get('name'):<24} {source.get('kind'):<8} {state:<9} accepted={source.get('accepted', 0)} "
               f"refused={source.get('refused', 0)} duplicates={source.get('duplicates', 0)}")
    click.echo(f"  url:    {source.get('url')}")
    click.echo(f"  kinds:  {source.get('event_kinds')}")
    click.echo(f"  project: {source.get('project_id') or 'default'}")
    if source.get("last_refusal"):
        click.echo(f"  last refusal: {source['last_refusal']}")


def _with_secret(payload: Dict[str, Any]) -> None:
    _show(payload)
    if payload.get("secret"):
        click.echo(f"  secret: {payload['secret']}")
        click.echo("  (shown once: give it to the sender now)")


@click.group("webhooks")
def webhooks_group() -> None:
    """Webhooks: the senders whose deliveries reach the tenant's bundle event handlers (tenant or platform admin)."""


@webhooks_group.command("list")
@click.option("--tenant-id", default=None, help="Tenant (platform admins); default your own")
@json_option(help="Print the raw response")
@api_url_option()
def list_sources(tenant_id: Optional[str], as_json: bool, api_url: str) -> None:
    """List the tenant's webhook sources."""
    payload = api_request("GET", _url(api_url), headers=get_api_headers(), params=_params(tenant_id),
                          timeout=API_TIMEOUT).json()
    if as_json:
        emit_json(payload)
        return
    sources = payload.get("sources") or []
    if not sources:
        click.echo(f"No webhook sources in tenant {payload.get('tenant_id')}.")
    for source in sources:
        _show(source)


@webhooks_group.command("create")
@click.argument("name")
@click.option("--kind", type=click.Choice(["github", "stripe", "generic"]), required=True, help="The sender's signature scheme")
@click.option("--project", "project_id", default="default", show_default=True,
              help="The project its deliveries belong to: the handlers that receive them run there")
@click.option("--description", default="", help="What the source is for")
@click.option("--secret", default=None, help="The sender's signing secret (Stripe's whsec_...); generated when omitted")
@click.option("--tenant-id", default=None, help="Tenant (platform admins); default your own")
@api_url_option()
def create_source(name: str, kind: str, project_id: str, description: str, secret: Optional[str], tenant_id: Optional[str],
                  api_url: str) -> None:
    """Register a webhook source; prints its URL (and a generated secret, once)."""
    payload = api_request("POST", _url(api_url), headers=get_api_headers(), params=_params(tenant_id),
                          json={"name": name, "kind": kind, "project_id": project_id, "description": description,
                                "secret": secret},
                          timeout=API_TIMEOUT).json()
    _with_secret(payload)


@webhooks_group.command("rotate")
@click.argument("name")
@click.option("--secret", default=None, help="The new secret; generated when omitted")
@click.option("--tenant-id", default=None, help="Tenant (platform admins); default your own")
@api_url_option()
def rotate_secret(name: str, secret: Optional[str], tenant_id: Optional[str], api_url: str) -> None:
    """Set a new signing secret; the old one stops verifying at once."""
    payload = api_request("POST", _url(api_url, f"/{name}/rotate"), headers=get_api_headers(),
                          params=_params(tenant_id), json={"secret": secret}, timeout=API_TIMEOUT).json()
    _with_secret(payload)


def _enable(name: str, tenant_id: Optional[str], api_url: str, enabled: bool) -> None:
    payload = api_request("PATCH", _url(api_url, f"/{name}"), headers=get_api_headers(), params=_params(tenant_id),
                          json={"enabled": enabled}, timeout=API_TIMEOUT).json()
    _show(payload)


@webhooks_group.command("enable")
@click.argument("name")
@click.option("--tenant-id", default=None, help="Tenant (platform admins); default your own")
@api_url_option()
def enable_source(name: str, tenant_id: Optional[str], api_url: str) -> None:
    """Take deliveries again."""
    _enable(name, tenant_id, api_url, True)


@webhooks_group.command("disable")
@click.argument("name")
@click.option("--tenant-id", default=None, help="Tenant (platform admins); default your own")
@api_url_option()
def disable_source(name: str, tenant_id: Optional[str], api_url: str) -> None:
    """Answer 404 to the sender until enabled."""
    _enable(name, tenant_id, api_url, False)


@webhooks_group.command("delete")
@click.argument("name")
@click.option("--yes", is_flag=True, help="Do not ask")
@click.option("--tenant-id", default=None, help="Tenant (platform admins); default your own")
@api_url_option()
def delete_source(name: str, yes: bool, tenant_id: Optional[str], api_url: str) -> None:
    """Remove a source and its signing secret."""
    if not yes:
        click.confirm(f"Delete webhook source {name!r} and its secret?", abort=True)
    api_request("DELETE", _url(api_url, f"/{name}"), headers=get_api_headers(), params=_params(tenant_id),
                timeout=API_TIMEOUT)
    click.echo(f"Deleted {name}")


@webhooks_group.command("send")
@click.argument("name")
@click.option("--tenant-id", required=True, help="The tenant whose source it is")
@click.option("--secret", required=True, help="The source's signing secret")
@click.option("--type", "event_type", default="test", show_default=True, help="The event type")
@click.option("--data", default="{}", show_default=True, help="The JSON body")
@api_url_option()
def send(name: str, tenant_id: str, secret: str, event_type: str, data: str, api_url: str) -> None:
    """Sign and post a body to a generic source, as its sender would."""
    import requests

    from motet_sdk.webhooks import sign_generic

    body = json.dumps(json.loads(data)).encode("utf-8")
    headers = sign_generic(secret, body, event_type=event_type, delivery_id=uuid.uuid4().hex)
    response = requests.post(f"{normalize_base_url(api_url)}/api/v1/events/{name}", params={"tenant_id": tenant_id},
                             data=body, headers=headers, timeout=API_TIMEOUT)
    click.echo(f"{response.status_code} {response.text}")
    if response.status_code >= 400:
        raise SystemExit(1)
