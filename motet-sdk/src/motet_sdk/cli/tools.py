"""
Motet - Tools CLI

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-08

Description:
    CLI commands for tool listing, description, and execution over the API.
    Every command exits non-zero on failure (an unreachable API, an API
    error, bad ``--params``, a tool that reports an error), and with
    ``--json`` prints its answer, or the failure as ``{"ok": false, "error":
    {...}}``, on stdout.

Dependencies:
    - click: CLI framework
    - motet_sdk.cli._api: API requests and their errors
    - motet_sdk.cli._output: --json and the failure contract

Usage:
    motet tools list [--json]       # List available tools (GET /api/v1/tools)
    motet tools describe [--json]   # Tool descriptions only (GET /api/v1/tools/describe)
    motet tools call --name <tool> --params '{}'  # Execute a tool (POST /api/v1/tools/execute)

Notes:
    - ``tools call`` prints the tool's answer as JSON; an answer with an
      ``error`` and a status other than success exits 1 (``kind: "tool"``,
      the answer in ``details``)
    - ``--params`` must be a JSON object; anything else exits 1 before any
      request (``kind: "input"``)
"""

import json
from typing import Any

import click

from ._api import api_request, api_url_option, normalize_base_url
from ._auth import get_api_headers
from ._output import CliError, emit_json, json_option

_SUCCESS_STATUSES = ("success", "ok", "completed")


@click.group("tools")
def tools_group() -> None:
    """Tools/MCP utilities."""
    pass


@tools_group.command("list")
@json_option()
@api_url_option()
def list_tools(as_json: bool, api_url: str) -> None:
    """List available tools (names and descriptions) from the API."""
    response = api_request("GET", f"{normalize_base_url(api_url)}/api/v1/tools", headers=get_api_headers(), timeout=30)
    data: dict[str, Any] = response.json()
    if as_json:
        emit_json(data)
        return
    if not data:
        click.echo("📭 No tools found")
        return
    click.echo(f"📋 Found {len(data)} tool(s):\n")
    for name, info in sorted(data.items()):
        desc = (info.get("description") or "").strip()
        click.echo(f"  • {name}")
        if desc:
            click.echo(f"    {desc}")


@tools_group.command("describe")
@json_option()
@api_url_option()
def describe_tools(as_json: bool, api_url: str) -> None:
    """Get tool descriptions (simpler format, no schemas) from the API."""
    response = api_request(
        "GET", f"{normalize_base_url(api_url)}/api/v1/tools/describe", headers=get_api_headers(), timeout=30
    )
    data = response.json()
    if as_json or not isinstance(data, list):
        emit_json(data)
        return
    if not data:
        click.echo("📭 No tools found")
        return
    click.echo(f"📋 {len(data)} tool(s):\n")
    for item in data:
        name = item.get("name", "N/A") if isinstance(item, dict) else item
        desc = item.get("description", "") if isinstance(item, dict) else ""
        click.echo(f"  • {name}: {desc}" if desc else f"  • {name}")


def _parse_params(params: str) -> dict:
    try:
        parsed = json.loads(params or "{}")
    except json.JSONDecodeError as exc:
        raise CliError(f"invalid JSON for --params: {exc}", kind="input",
                       hint="Pass a JSON object, e.g. --params '{\"query\": \"motet\"}'.") from exc
    if not isinstance(parsed, dict):
        raise CliError(f"--params must be a JSON object, not {type(parsed).__name__}", kind="input",
                       hint="Pass a JSON object, e.g. --params '{\"query\": \"motet\"}'.")
    return parsed


@tools_group.command("call")
@click.option("--name", required=True, help="Tool name (e.g., mcp.weather.get_current_conditions)")
@click.option("--params", default="{}", help="JSON object of the tool's parameters")
@click.option("--timeout", type=float, default=15.0)
@json_option(help="Accepted for symmetry: the answer is always JSON; a failure prints the error document")
@api_url_option()
def call_tool(name: str, params: str, timeout: float, as_json: bool, api_url: str) -> None:
    """Call a registered tool by name via API and print JSON result."""
    payload = {"name": name, "params": _parse_params(params), "timeout": timeout}
    # API ToolRequest field is ``params`` (not ``parameters``).
    response = api_request(
        "POST", f"{normalize_base_url(api_url)}/api/v1/tools/execute",
        headers=get_api_headers(), json=payload, timeout=int(timeout) + 5,
    )
    result = response.json()
    if isinstance(result, dict) and result.get("error") and str(result.get("status") or "") not in _SUCCESS_STATUSES:
        raise CliError(f"tool {name!r} failed: {result.get('error')}", kind="tool", details=result,
                       hint="motet tools list --json shows the tools and their names.")
    emit_json(result)


__all__ = ["tools_group"]
