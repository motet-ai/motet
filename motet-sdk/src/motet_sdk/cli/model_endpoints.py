"""
Motet - Model Endpoints CLI

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-23

Description:
    An organization's model endpoints over /api/v1/model-endpoints: list
    them and the platform's, add or change one from a file, remove one. A
    sign-in in the file is written as ${NAME} and read from the environment,
    so it stays out of the file; it is never printed.

Dependencies:
    - click: CLI framework
    - yaml: the endpoint file
    - motet_sdk.cli._api: api_request, api_url_option, normalize_base_url
    - motet_sdk.cli._auth: get_api_headers

Usage:
    motet model-endpoints list [--tenant T] [--json]
    motet model-endpoints set acme-gpu --file gpu.yaml [--tenant T]
    motet model-endpoints remove acme-gpu [--tenant T]

    # gpu.yaml
    base_url: https://llm.acme.example/v1
    protocol: chat_completions          # or responses
    sign_in:
      api_key: ${ACME_GPU_KEY}
    models:
      - name: qwen3                     # as the server names it
        context_window_tokens: 32768

Notes:
    - A file without ``sign_in`` keeps the stored one (the address must be
      unchanged); ``sign_in: {}`` removes it.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Dict, Optional, Tuple
from urllib.parse import quote

import click
import yaml

from ._api import api_request, api_url_option, normalize_base_url
from ._auth import get_api_headers
from ._output import emit_json, json_option

API_TIMEOUT = 60

_VARIABLE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def _url(api_url: str, path: str = "", tenant: Optional[str] = None) -> Tuple[str, Dict[str, str]]:
    return f"{normalize_base_url(api_url)}/api/v1/model-endpoints{path}", ({"tenant_id": tenant} if tenant else {})


def _fill(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _fill(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_fill(item) for item in value]
    if not isinstance(value, str):
        return value

    def _one(match: "re.Match[str]") -> str:
        found = os.environ.get(match.group(1))
        if not found:
            raise click.UsageError(f"the file names ${{{match.group(1)}}}, which is not set")
        return found

    return _VARIABLE.sub(_one, value)


def _signed_in_with(sign_in: Dict[str, Any]) -> str:
    parts = []
    if sign_in.get("api_key_last_four"):
        parts.append(f"key …{sign_in['api_key_last_four']}")
    if sign_in.get("username"):
        parts.append(f"user {sign_in['username']}")
    if sign_in.get("header_names"):
        parts.append("headers " + ", ".join(sign_in["header_names"]))
    return "; ".join(parts) or "no sign-in"


def _echo(body: Dict[str, Any], as_json: bool = False) -> None:
    if as_json:
        emit_json(body)
        return
    click.echo(f"Organization: {body.get('tenant_id')}")
    for row in body.get("endpoints") or []:
        click.echo(f"  {row['name']:<16} {row['base_url']}  {row['protocol']}  ({_signed_in_with(row['sign_in'])})")
        click.echo(f"  {'':<16} models: {', '.join(model['name'] for model in row['models'])}")
        if row.get("not_used_reason"):
            click.echo(f"  {'':<16} not used: {row['not_used_reason']}")
    if not body.get("endpoints"):
        click.echo("  none of its own")
    for row in body.get("platform_endpoints") or []:
        click.echo(f"  platform {row['name']}: {', '.join(model['name'] for model in row['models'])}")
    if not body.get("own_endpoints_allowed", True):
        click.echo("  The platform does not let this organization use endpoints of its own.")


@click.group("model-endpoints")
def model_endpoints_group() -> None:
    """The organization's own model servers (API: /api/v1/model-endpoints)."""


@model_endpoints_group.command("list")
@click.option("--tenant", default=None, help="The organization (a platform admin may name any; default: yours)")
@json_option(help="Print the API's answer as JSON")
@api_url_option()
def list_cmd(tenant: Optional[str], as_json: bool, api_url: str) -> None:
    """The organization's endpoints and models, and the platform's it may use."""
    url, params = _url(api_url, tenant=tenant)
    _echo(api_request("GET", url, headers=get_api_headers(), params=params, timeout=API_TIMEOUT).json(), as_json)


@model_endpoints_group.command("set")
@click.argument("name")
@click.option("--file", "path", required=True, type=click.Path(exists=True, dir_okay=False),
              help="The endpoint, as YAML or JSON: base_url, protocol, sign_in, models")
@click.option("--tenant", default=None, help="The organization (a platform admin may name any; default: yours)")
@api_url_option()
def set_cmd(name: str, path: str, tenant: Optional[str], api_url: str) -> None:
    """Add or replace the endpoint NAME, the provider name its models are picked by."""
    try:
        document = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise click.UsageError(f"{path} is not YAML or JSON: {exc}") from None
    if not isinstance(document, dict):
        raise click.UsageError(f"{path} must hold the endpoint's settings")
    if document.pop("name", name) != name:
        raise click.UsageError(f"{path} names another endpoint than {name!r}")
    url, params = _url(api_url, f"/{quote(name, safe='')}", tenant)
    _echo(api_request("PUT", url, headers=get_api_headers(), params=params, json=_fill(document),
                      timeout=API_TIMEOUT).json())


@model_endpoints_group.command("remove")
@click.argument("name")
@click.option("--tenant", default=None, help="The organization (a platform admin may name any; default: yours)")
@api_url_option()
def remove_cmd(name: str, tenant: Optional[str], api_url: str) -> None:
    """Remove the endpoint NAME and its sign-in."""
    url, params = _url(api_url, f"/{quote(name, safe='')}", tenant)
    _echo(api_request("DELETE", url, headers=get_api_headers(), params=params, timeout=API_TIMEOUT).json())
