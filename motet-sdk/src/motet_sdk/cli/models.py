"""
Motet - Models CLI

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-16

Description:
    CLI commands for listing available AI models and their capabilities.

Dependencies:
    - click: CLI framework
    - motet_sdk.cli._api: API requests and their errors
    - motet_sdk.cli._output: --json and the failure contract

Usage:
    motet models                       # List all models
    motet models --provider openai     # Filter by provider
    motet models profile get           # The default model profile
    motet models profile set default --file profile.json

Notes:
    - Aligns with API structure (api/v1/models.py)
    - Uses API for consistency
"""

import json
import sys
from urllib.parse import quote

import click

from ._api import api_request, api_url_option
from ._auth import get_api_headers
from ._output import CliError, emit_json, json_flag, json_option


@click.group("models", invoke_without_command=True)
@click.option("--provider", default=None, help="Filter by provider")
@json_option()
@api_url_option()
@click.pass_context
def models_group(ctx: click.Context, provider: str | None, as_json: bool, api_url: str) -> None:
    """List available models and capabilities (API: /api/v1/models); ``profile`` reads and writes the model profile."""
    if ctx.invoked_subcommand is not None:
        return
    params = {"provider": provider} if provider else {}
    url = f"{api_url.rstrip('/')}/api/v1/models"
    headers = get_api_headers()
    response = api_request("GET", url, headers=headers, params=params, timeout=30)
    result = response.json()
    if as_json:
        emit_json(result)
        return
    for spec in result:  # the route answers a list of models
        caps = ",".join(sorted(spec.get("capabilities", [])))
        provider_name = spec.get("provider", "unknown")
        model_name = spec.get("name", "unknown")
        max_out = spec.get("max_output_tokens", "N/A")
        click.echo(f"{provider_name}:{model_name}\t{caps}\tmax_out={max_out}")


@models_group.group("profile")
def profile_group() -> None:
    """The organization's model profile: per-provider and per-model routing overrides."""


def _profile_url(api_url: str, name: str) -> str:
    return f"{api_url.rstrip('/')}/api/v1/models/profiles/{quote(name, safe='')}"


@profile_group.command("get")
@click.argument("name", default="default")
@json_flag()
@api_url_option()
def profile_get(name: str, api_url: str) -> None:
    """Print a model profile (GET /api/v1/models/profiles/{name})."""
    emit_json(api_request("GET", _profile_url(api_url, name), headers=get_api_headers(), timeout=30).json())


@profile_group.command("set")
@click.argument("name", default="default")
@click.option("--file", "document", required=True,
              help="The profile: a JSON file, - for stdin, or inline JSON with provider_defaults and model_overrides")
@json_flag()
@api_url_option()
def profile_set(name: str, document: str, api_url: str) -> None:
    """Create or replace a model profile, as the organization's admin (PUT /api/v1/models/profiles/{name})."""
    text = document.strip()
    if text == "-":
        text = sys.stdin.read()
    elif not text.startswith(("{", "[")):
        try:
            with open(document, "r", encoding="utf-8") as handle:
                text = handle.read()
        except OSError as e:
            raise CliError(f"cannot read --file {document!r}: {e}", kind="input") from e
    try:
        body = json.loads(text)
    except json.JSONDecodeError as e:
        raise CliError(f"invalid JSON for --file: {e}", kind="input",
                       hint="Pass a file path, - for stdin, or an inline JSON object.") from e
    if not isinstance(body, dict):
        raise CliError("--file must be a JSON object with provider_defaults and model_overrides", kind="input")
    emit_json(api_request("PUT", _profile_url(api_url, name), headers=get_api_headers(), json=body, timeout=30).json())


models_command = models_group
