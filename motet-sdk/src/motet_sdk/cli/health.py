"""
Motet - Health CLI: is an organization's work going well

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-08

Description:
    ``motet health`` prints what Manage's Home shows an organization's
    admin (``/api/v1/health``): how its agents are answering, its runs and
    why the failed ones failed, agents that could not start, and approval
    requests waiting. ``health agents`` gives each agent's numbers over a
    longer window; ``health connections`` who must sign in to a service
    again; ``health devices`` the organization's devices (owner, connected,
    sandboxed, rules). A tenant admin reads their own organization; a platform admin
    names one with ``--tenant-id``.

Dependencies:
    - click: CLI framework
    - motet_sdk.cli._api / _auth: requests with the saved token
    - motet_sdk.cli._output: --json and the failure contract

Usage:
    motet health [--hours 24] [--tenant-id acme] [--json]
    motet health agents [--hours 168]
    motet health connections
    motet health devices

Notes:
    - Metadata only: counts and times, never what a run did.
"""

from __future__ import annotations

from typing import Any, Dict, Optional

import click

from ._api import api_request, api_url_option, normalize_base_url
from ._auth import get_api_headers
from ._output import emit_json, json_option

API_TIMEOUT = 60

CAUSE_WORDS = {
    "agents": "an agent failed or could not start",
    "tools": "a tool failed",
    "files": "a file could not be read",
    "handlers": "an event handler failed",
    "other": "something else failed",
}


def _url(api_url: str, suffix: str = "") -> str:
    return f"{normalize_base_url(api_url)}/api/v1/health{suffix}"


def _params(tenant_id: Optional[str], hours: Optional[int]) -> Dict[str, Any]:
    params: Dict[str, Any] = {}
    if tenant_id:
        params["tenant_id"] = tenant_id
    if hours:
        params["hours"] = hours
    return params


def _name(principal_id: str, names: Dict[str, Any]) -> str:
    """A person by name, else email, else id (the API's ``principals`` map)."""
    label = names.get(principal_id) or {}
    return str(label.get("display_name") or label.get("email") or principal_id)


def _attention_line(item: Dict[str, Any]) -> str:
    kind, name = item.get("kind"), item.get("name")
    if kind == "connection":
        count = item.get("count") or 0
        return f"{count} {'person' if count == 1 else 'people'} must reconnect {name}"
    if kind == "mcp_server":
        what = "needs sign-in" if item.get("state") == "auth_required" else "cannot be reached"
        return f"MCP server {name} {what}" + (f": {item['detail']}" if item.get("detail") else "")
    return f"bundle {name} failed to start" + (f": {item['detail']}" if item.get("detail") else "")


def _agent_lines(agents: Any) -> None:
    for agent in agents or []:
        median = agent.get("median_reply_seconds")
        reply = f", median reply {median:.1f} s" if isinstance(median, (int, float)) else ""
        click.echo(f"  {agent.get('agent_id')}: {agent.get('turns')} turns, {agent.get('failed')} failed{reply}")


@click.group("health", invoke_without_command=True)
@click.option("--tenant-id", default=None, help="Organization (platform admins); default your own")
@click.option("--hours", type=int, default=None, help="Window in hours (default 24)")
@json_option(help="Print the raw response")
@api_url_option()
@click.pass_context
def health_group(ctx: click.Context, tenant_id: Optional[str], hours: Optional[int], as_json: bool,
                 api_url: str) -> None:
    """Health: how an organization's agents and runs are doing (its admin, or a platform admin)."""
    if ctx.invoked_subcommand is not None:
        return
    payload = api_request("GET", _url(api_url), headers=get_api_headers(), params=_params(tenant_id, hours),
                          timeout=API_TIMEOUT).json()
    if as_json:
        emit_json(payload)
        return
    runs = payload.get("runs") or {}
    click.echo(f"{payload.get('tenant_id')} since {payload.get('since')}")
    click.echo(f"Runs: {runs.get('total', 0)}, failed {runs.get('failed', 0)}")
    for cause, count in (runs.get("by_cause") or {}).items():
        if count:
            click.echo(f"  {count} because {CAUSE_WORDS.get(cause, cause)}")
    if runs.get("start_failures"):
        click.echo(f"Agents could not start {runs['start_failures']} time(s) of {runs.get('starts', 0)}")
    click.echo(f"Approval requests waiting: {payload.get('approvals_waiting', 0)}")
    for item in payload.get("attention") or []:
        click.echo(f"Needs you: {_attention_line(item)}")
    agents = payload.get("agents") or []
    if agents:
        click.echo("Agents:")
        _agent_lines(agents)


@health_group.command("agents")
@click.option("--tenant-id", default=None, help="Organization (platform admins); default your own")
@click.option("--hours", type=int, default=None, help="Window in hours (default 168, a week)")
@json_option(help="Print the raw response")
@api_url_option()
def agents_health(tenant_id: Optional[str], hours: Optional[int], as_json: bool, api_url: str) -> None:
    """Each agent's turns, failures and median reply over the window."""
    payload = api_request("GET", _url(api_url, "/agents"), headers=get_api_headers(),
                          params=_params(tenant_id, hours), timeout=API_TIMEOUT).json()
    if as_json:
        emit_json(payload)
        return
    agents = payload.get("agents") or []
    if not agents:
        click.echo(f"No agent turns in {payload.get('tenant_id')} since {payload.get('since')}.")
        return
    click.echo(f"{payload.get('tenant_id')} since {payload.get('since')}")
    _agent_lines(agents)


@health_group.command("connections")
@click.option("--tenant-id", default=None, help="Organization (platform admins); default your own")
@json_option(help="Print the raw response")
@api_url_option()
def connections_health(tenant_id: Optional[str], as_json: bool, api_url: str) -> None:
    """Who must sign in to a service again, and since when."""
    payload = api_request("GET", _url(api_url, "/connections"), headers=get_api_headers(),
                          params=_params(tenant_id, None), timeout=API_TIMEOUT).json()
    if as_json:
        emit_json(payload)
        return
    connections = payload.get("connections") or []
    if not connections:
        click.echo(f"Every connection in {payload.get('tenant_id')} works.")
        return
    names = payload.get("principals") or {}
    for c in connections:
        who = _name(c["principal_id"], names)
        click.echo(f"{c['server_id']}: {who} (project {c['project_id']}, {c['reason']})")


@health_group.command("devices")
@click.option("--tenant-id", default=None, help="Organization (platform admins); default your own")
@json_option(help="Print the raw response")
@api_url_option()
def devices_health(tenant_id: Optional[str], as_json: bool, api_url: str) -> None:
    """The organization's devices: owner, connected now, sandboxed, how many rules."""
    payload = api_request("GET", f"{normalize_base_url(api_url)}/api/v1/devices/organization",
                          headers=get_api_headers(), params=_params(tenant_id, None), timeout=API_TIMEOUT).json()
    if as_json:
        emit_json(payload)
        return
    devices = payload.get("devices") or []
    if not devices:
        click.echo(f"No devices in {payload.get('tenant_id')}.")
        return
    names = payload.get("principals") or {}
    for d in devices:
        who = _name(d["principal_id"], names)
        sandbox = {True: "sandboxed", False: "NOT sandboxed", None: "not linked yet"}[d.get("sandboxed")]
        state = "connected" if d.get("connected") else "offline"
        click.echo(f"{d['device_name']} ({who}): {state}, {sandbox}, {d.get('rule_count', 0)} rule(s)")
