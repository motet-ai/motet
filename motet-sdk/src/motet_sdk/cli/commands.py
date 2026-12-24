"""
Motet - Commands CLI

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-17

Description:
    CLI for the commands API (/api/v1/commands): list, info, run. One-to-one
    with the commands API. Commands are always deployed via bundles; use
    motet deploy (cli/deploy.py) for bundle deployment. List/info surface
    discovery ``description``, Pydantic ``data_schema`` and the targeted
    projects (``metadata.targeting.project_ids``) from the API.

    Every subcommand takes ``--json``. A command that raised comes back as
    an API error (``command_failed`` and the command's own type and message),
    so ``run`` exits 1 with the API's error body as ``details``; on success
    it prints the command's ``data`` in text mode.

Dependencies:
    - click: CLI framework
    - motet_sdk.cli._api: API requests and their errors
    - motet_sdk.cli._output: --json and the failure contract

Usage:
    motet command list [--json]                 # GET /api/v1/commands
    motet command info <command_type> [--json]  # GET /api/v1/commands/{command_type}
    motet command run <command_type> --data '{}' [--json]
                                                    # POST /api/v1/commands/{command_type}/execute
"""

import json
from typing import Any, Optional

import click

from ._api import api_request, api_url_option
from ._auth import get_api_headers
from ._output import CliError, emit_json, json_option

_LIST_DESCRIPTION_MAX = 120

# What each ``open_to`` level of a command row means, for ``command info``.
_OPEN_TO_MEANS = {
    "members": "anywhere: the API, a schedule, a workflow step, a turn hook, bundle code",
    "authors": "a workflow step, a turn hook or bundle code",
    "internal": "only Motet itself sends it",
}


def _format_description(description: Any, *, max_len: Optional[int] = None) -> str:
    text = str(description or "").strip()
    if not text:
        return ""
    if max_len is not None and len(text) > max_len:
        return text[: max_len - 1].rstrip() + "…"
    return text


def _targeted_projects(row: Any) -> list[str]:
    """Project ids a command row targets (``metadata.targeting.project_ids``); empty means all."""
    metadata = row.get("metadata") if isinstance(row, dict) else None
    targeting = metadata.get("targeting") if isinstance(metadata, dict) else None
    project_ids = targeting.get("project_ids") if isinstance(targeting, dict) else None
    return [str(m) for m in project_ids] if isinstance(project_ids, list) else []


@click.group("command")
def commands_group() -> None:
    """Commands API: list, info, run (commands are deployed via bundles)."""
    pass


@commands_group.command("list")
@click.option("--bundle-id", help="Filter by bundle_id (manifest name)")
@click.option(
    "--implementation-type",
    type=click.Choice(["CLASS_BASED", "DECORATOR_BASED", "BUNDLE"]),
    help="Filter by implementation type",
)
@json_option()
@api_url_option()
def list_commands(
    bundle_id: Optional[str],
    implementation_type: Optional[str],
    as_json: bool,
    api_url: str
) -> None:
    """List registered command types (core + bundle catalog)."""
    params = {}
    if bundle_id:
        params["bundle_id"] = bundle_id
    if implementation_type:
        params["implementation_type"] = implementation_type
    url = f"{api_url.rstrip('/')}/api/v1/commands"
    headers = get_api_headers()
    response = api_request("GET", url, headers=headers, params=params, timeout=30)
    result = response.json()
    if as_json:
        emit_json(result)
        return
    commands = result.get("commands", [])
    if not commands:
        click.echo("📭 No commands found")
        return
    click.echo(f"📋 Found {len(commands)} command(s):\n")
    for cmd in commands:
        cmd_type = cmd.get("command_type", "N/A")
        version = cmd.get("version", "N/A")
        bundle = cmd.get("bundle_id", "N/A")
        targeted_projects = _targeted_projects(cmd)
        description = _format_description(
            cmd.get("description"), max_len=_LIST_DESCRIPTION_MAX
        )
        has_schema = isinstance(cmd.get("data_schema"), dict)
        click.echo(f"  • {cmd_type}")
        if description:
            click.echo(f"    Description: {description}")
        click.echo(f"    Open to: {cmd.get('open_to', 'N/A')}")
        click.echo(f"    Schema: {'yes' if has_schema else 'no'}")
        click.echo(f"    Version: {version}")
        click.echo(f"    Bundle: {bundle}")
        if targeted_projects:
            click.echo(f"    Projects: {', '.join(targeted_projects)}")
        else:
            click.echo("    Projects: All (no restrictions)")
        click.echo()


@commands_group.command("info")
@click.argument("command_name")
@json_option()
@api_url_option()
def info_command(command_name: str, as_json: bool, api_url: str) -> None:
    """Get details for a registered command type (core or bundle)."""
    url = f"{api_url.rstrip('/')}/api/v1/commands/{command_name}"
    headers = get_api_headers()
    response = api_request("GET", url, headers=headers, timeout=30)
    result = response.json()
    if as_json:
        emit_json(result)
        return
    click.echo(f"📋 Command: {command_name}\n")
    description = _format_description(result.get("description"))
    if description:
        click.echo(f"  Description: {description}")
    else:
        click.echo("  Description: —")
    open_to = str(result.get("open_to", "N/A"))
    meaning = _OPEN_TO_MEANS.get(open_to)
    click.echo(f"  Open to: {open_to} ({meaning})" if meaning else f"  Open to: {open_to}")
    click.echo(f"  Version: {result.get('version', 'N/A')}")
    click.echo(f"  Bundle: {result.get('bundle_id', 'N/A')}")
    targeted_projects = _targeted_projects(result)
    if targeted_projects:
        click.echo(f"  Projects: {', '.join(targeted_projects)}")
    else:
        click.echo("  Projects: All (no restrictions)")
    cmd_metadata = result.get('metadata', {})
    if cmd_metadata:
        capabilities = cmd_metadata.get('capabilities', [])
        if capabilities:
            click.echo(f"  Capabilities: {', '.join(capabilities)}")
        timeout = cmd_metadata.get('timeout')
        if timeout:
            click.echo(f"  Timeout: {timeout}s")
    created_at = result.get('created_at')
    if created_at:
        click.echo(f"  Created: {created_at}")
    data_schema = result.get("data_schema")
    click.echo("\n  Data schema:")
    if isinstance(data_schema, dict):
        emit_json(data_schema)
    else:
        click.echo("    —")
    click.echo("\n  🚀 Example CLI Command:")
    click.echo(f"    motet command run {command_name} --data '{{\"key\": \"value\"}}'")
    click.echo("\n    # Optional: --conversation-id <id>  --timeout <seconds>")


@commands_group.command("run")
@click.argument("command_name")
@click.option(
    "--data",
    default="{}",
    help="JSON data for command (default: '{}' for commands with no data)"
)
@click.option("--conversation-id", help="Conversation ID to associate with the execution")
@click.option(
    "--timeout",
    type=int,
    default=60,
    help="Execution timeout in seconds (default: 60)"
)
@json_option(help="Print only the API's answer as JSON; a failure prints {\"ok\": false, \"error\": {...}}")
@api_url_option()
def run_command(
    command_name: str,
    data: str,
    conversation_id: Optional[str],
    timeout: int,
    as_json: bool,
    api_url: str
) -> None:
    """Execute a command via POST /api/v1/commands/{command_type}/execute."""
    try:
        data_dict = json.loads(data)
    except json.JSONDecodeError as e:
        raise CliError(f"invalid JSON for --data: {e}", kind="input",
                       hint="Pass a JSON object, e.g. --data '{\"key\": \"value\"}'.") from e
    payload = {"data": data_dict, "timeout_seconds": timeout}
    if conversation_id:
        payload["conversation_id"] = conversation_id
    url = f"{api_url.rstrip('/')}/api/v1/commands/{command_name}/execute"
    if not as_json:
        click.echo(f"🚀 Running command '{command_name}' via {url}")
        click.echo("⏳ Waiting for command to complete...\n")
    response = api_request("POST", url, headers=get_api_headers(), json=payload, timeout=timeout + 10)
    result = response.json()
    if as_json:
        emit_json(result)
        return
    click.echo("✅ Command completed successfully\n")
    click.echo(f"📋 Task ID: {result.get('task_id', 'N/A')}")
    click.echo(f"💬 Conversation ID: {result.get('conversation_id', 'N/A')}")
    click.echo("\n📊 Result:")
    envelope = result.get("result")
    emit_json(envelope.get("data", envelope) if isinstance(envelope, dict) else envelope)


