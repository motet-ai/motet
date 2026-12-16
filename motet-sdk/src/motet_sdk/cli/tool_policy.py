"""
Motet - Tool policy and approvals CLI: an organization's control of its agents' tools

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-08

Description:
    ``motet tool-policy`` is the organization's tool rules
    (``/api/v1/tool-policy``): list them, add one (a tool, a group such as
    ``mcp.github.*`` or every tool ``*``; a project or all; an agent or
    all; allow, approve or deny; on ``core.device_shell``, a command pattern
    with ``--command`` and ``ask`` too), remove one, read what applies in your
    project, and whether agents may use the model provider's own tools
    (denied by default; allowed, they are recorded and checked after they
    run, flag only). ``motet approvals`` is the calls waiting for approval
    (``/api/v1/approvals``): list them (yours with ``--mine``), show one
    (its person and its approvers read the arguments; an approver's read is
    recorded), approve (optionally with edited arguments, or, for a command
    on your own device, ``--always-allow``) or reject, the metrics, and who
    approves.

Dependencies:
    - click: CLI framework
    - motet_sdk.cli._api / _auth: requests with the saved token
    - motet_sdk.cli._output: --json and the failure contract

Usage:
    motet tool-policy ls
    motet tool-policy add "mcp.github.*" approve --project default --note "Writes to GitHub"
    motet tool-policy add core.device_shell ask --command "git push *"
    motet tool-policy rm <rule_id>
    motet tool-policy notice
    motet tool-policy provider-tools [--json]
    motet tool-policy provider-tools-set allowed [--project p] [--agent a]
    motet tool-policy provider-tools-rm <setting_id>
    motet approvals ls [--mine] [--status pending]
    motet approvals show <approval_id>
    motet approvals approve <approval_id> [--edit call_1='{"title": "Fixed"}'] [--always-allow] [--note "..."]
    motet approvals reject <approval_id> [--note "..."]
    motet approvals metrics [--days 30]
    motet approvals approvers | assign <principal_id> [--project p] [--agent a] | unassign <grant_id>

Notes:
    - ``--tenant-id`` (platform admins) names the organization for rules and
      approvers; approvals are always your own organization's.
"""

from __future__ import annotations

import json
from typing import Any, Dict, Optional, Tuple

import click

from ._api import api_request, api_url_option, normalize_base_url
from ._auth import get_api_headers
from ._output import emit_json, json_option

API_TIMEOUT = 60


def _url(api_url: str, resource: str, suffix: str = "") -> str:
    return f"{normalize_base_url(api_url)}/api/v1/{resource}{suffix}"


def _scope(tenant_id: Optional[str]) -> Dict[str, str]:
    return {"tenant_id": tenant_id} if tenant_id else {}


def _tenant_option(fn: Any) -> Any:
    return click.option("--tenant-id", default=None, help="Organization (platform admins); default your own")(fn)


def _rule_line(rule: Dict[str, Any]) -> str:
    where = f"project {rule.get('project_id')}" if rule.get("project_id") else "every project"
    agent = f", agent {rule.get('agent_id')}" if rule.get("agent_id") else ""
    note = f"  ({rule.get('note')})" if rule.get("note") else ""
    command = f" command {rule.get('command')!r}" if rule.get("command") else ""
    return f"{rule.get('rule_id')}  {rule.get('effect'):<7}  {rule.get('tool')}{command}  in {where}{agent}{note}"


@click.group("tool-policy")
def tool_policy_group() -> None:
    """The organization's tool policy: allow, need approval for, or deny its agents' tools."""


@tool_policy_group.command("ls")
@_tenant_option
@json_option(help="Print the raw response")
@api_url_option()
def list_rules(tenant_id: Optional[str], as_json: bool, api_url: str) -> None:
    """List the organization's tool rules."""
    payload = api_request("GET", _url(api_url, "tool-policy", "/rules"), headers=get_api_headers(),
                          params=_scope(tenant_id), timeout=API_TIMEOUT).json()
    if as_json:
        emit_json(payload)
        return
    rules = payload.get("rules") or []
    if not rules:
        click.echo("No rules: every tool the platform offers is allowed.")
    for rule in rules:
        click.echo(_rule_line(rule))


@tool_policy_group.command("add")
@click.argument("tool")
@click.argument("effect", type=click.Choice(["allow", "ask", "approve", "deny"]))
@click.option("--command", default=None,
              help="With core.device_shell: a command pattern the rule applies to ('git push *'); ask needs one")
@click.option("--project", "project_id", default=None, help="Only in this project")
@click.option("--agent", "agent_id", default=None, help="Only for this agent")
@click.option("--note", default="", help="Why (shown with the rule)")
@_tenant_option
@api_url_option()
def add_rule(tool: str, effect: str, command: Optional[str], project_id: Optional[str], agent_id: Optional[str],
             note: str, tenant_id: Optional[str], api_url: str) -> None:
    """Add a rule for a tool, a group (mcp.github.*), every tool (*), or commands on people's devices."""
    payload = api_request("POST", _url(api_url, "tool-policy", "/rules"), headers=get_api_headers(),
                          params=_scope(tenant_id), timeout=API_TIMEOUT,
                          json={"tool": tool, "effect": effect, "command": command, "project_id": project_id,
                                "agent_id": agent_id, "note": note}).json()
    click.echo(f"Added {_rule_line(payload)}")


@tool_policy_group.command("rm")
@click.argument("rule_id")
@_tenant_option
@api_url_option()
def remove_rule(rule_id: str, tenant_id: Optional[str], api_url: str) -> None:
    """Remove a rule."""
    payload = api_request("DELETE", _url(api_url, "tool-policy", f"/rules/{rule_id}"), headers=get_api_headers(),
                          params=_scope(tenant_id), timeout=API_TIMEOUT).json()
    click.echo(f"Removed {_rule_line(payload)}")


def _provider_line(setting: Dict[str, Any]) -> str:
    where = f"project {setting.get('project_id')}" if setting.get("project_id") else "every project"
    agent = f", agent {setting.get('agent_id')}" if setting.get("agent_id") else ""
    return f"{setting.get('setting_id')}  {setting.get('mode')} in {where}{agent}"


@tool_policy_group.command("provider-tools")
@_tenant_option
@json_option(help="Print the raw response")
@api_url_option()
def provider_tools(tenant_id: Optional[str], as_json: bool, api_url: str) -> None:
    """Whether agents may use the model provider's own tools (its web search), and every setting."""
    payload = api_request("GET", _url(api_url, "tool-policy", "/provider-tools"), headers=get_api_headers(),
                          params=_scope(tenant_id), timeout=API_TIMEOUT).json()
    if as_json:
        emit_json(payload)
        return
    click.echo(f"Organization: {payload.get('mode')} (default {payload.get('default_mode')})")
    for setting in payload.get("settings") or []:
        if setting.get("project_id") or setting.get("agent_id"):
            click.echo(f"  {_provider_line(setting)}")


@tool_policy_group.command("provider-tools-set")
@click.argument("mode", type=click.Choice(["denied", "allowed"]))
@click.option("--project", "project_id", default=None, help="Only in this project")
@click.option("--agent", "agent_id", default=None, help="Only for this agent")
@_tenant_option
@api_url_option()
def provider_tools_set(mode: str, project_id: Optional[str], agent_id: Optional[str], tenant_id: Optional[str],
                       api_url: str) -> None:
    """Deny or allow the provider's own tools for the organization, a project or an agent."""
    payload = api_request("PUT", _url(api_url, "tool-policy", "/provider-tools"), headers=get_api_headers(),
                          params=_scope(tenant_id), timeout=API_TIMEOUT,
                          json={"mode": mode, "project_id": project_id, "agent_id": agent_id}).json()
    click.echo(f"Set {_provider_line(payload)}")


@tool_policy_group.command("provider-tools-rm")
@click.argument("setting_id")
@_tenant_option
@api_url_option()
def provider_tools_rm(setting_id: str, tenant_id: Optional[str], api_url: str) -> None:
    """Remove a provider tools setting; the scope falls back to a wider one, or denied."""
    payload = api_request("DELETE", _url(api_url, "tool-policy", f"/provider-tools/{setting_id}"),
                          headers=get_api_headers(), params=_scope(tenant_id), timeout=API_TIMEOUT).json()
    click.echo(f"Removed {_provider_line(payload)}")


@tool_policy_group.command("notice")
@json_option(help="Print the raw response")
@api_url_option()
def notice(as_json: bool, api_url: str) -> None:
    """What the tool policy means in your project: tools needing approval, who approves, tools denied."""
    payload = api_request("GET", _url(api_url, "tool-policy", "/notice"), headers=get_api_headers(),
                          timeout=API_TIMEOUT).json()
    if as_json:
        emit_json(payload)
        return
    click.echo(f"Needs approval: {', '.join(payload.get('approval_tools') or []) or 'nothing'}")
    click.echo(f"Approved by: {payload.get('approvers')}")
    click.echo(f"Denied: {', '.join(payload.get('denied_tools') or []) or 'nothing'}")


def _approval_line(item: Dict[str, Any]) -> str:
    decided = f" by {item.get('decided_by')}" if item.get("decided_by") else ""
    mark = "  (you decide)" if item.get("can_decide") else ""
    if item.get("person_decided_by") and item.get("status") == "pending":
        mark += "  (the person approved; the approvers decide)"
    return (f"{item.get('approval_id')}  {item.get('status'):<8}{decided}  {(item.get('created_at') or '')[:16]}  "
            f"{item.get('principal_id')}  {', '.join(item.get('tool_names') or [])}{mark}")


@click.group("approvals")
def approvals_group() -> None:
    """Calls waiting for approval under the tool policy, and who approves them."""


@approvals_group.command("ls")
@click.option("--mine", is_flag=True, help="Only your own turns' requests")
@click.option("--status", type=click.Choice(["pending", "approved", "rejected", "expired"]), default=None)
@json_option(help="Print the raw response")
@api_url_option()
def list_approvals(mine: bool, status: Optional[str], as_json: bool, api_url: str) -> None:
    """List the requests you decide (an admin: all of the organization's), or your own."""
    params: Dict[str, str] = {}
    if mine:
        params["mine"] = "true"
    if status:
        params["status"] = status
    payload = api_request("GET", _url(api_url, "approvals"), headers=get_api_headers(), params=params,
                          timeout=API_TIMEOUT).json()
    if as_json:
        emit_json(payload)
        return
    items = payload.get("approvals") or []
    if not items:
        click.echo("No approval requests.")
    for item in items:
        click.echo(_approval_line(item))


@approvals_group.command("show")
@click.argument("approval_id")
@json_option(help="Print the raw response")
@api_url_option()
def show_approval(approval_id: str, as_json: bool, api_url: str) -> None:
    """Show a request and its calls (an approver's read is recorded)."""
    payload = api_request("GET", _url(api_url, "approvals", f"/{approval_id}"), headers=get_api_headers(),
                          timeout=API_TIMEOUT).json()
    if as_json:
        emit_json(payload)
        return
    click.echo(_approval_line(payload.get("approval") or {}))
    for call in payload.get("calls") or []:
        waits = "waits" if call.get("gated") else "runs on resume"
        click.echo(f"  {call.get('tool_call_id')}  {call.get('tool_name')}  ({waits})  "
                   f"{json.dumps(call.get('parameters') or {})}")
        shell = call.get("shell") or {}
        for line in shell.get("asks") or []:
            click.echo(f"      asks: {line}")
        if shell.get("reason"):
            click.echo(f"      outside the sandbox: {shell['reason']}")
        if shell.get("suggested_patterns"):
            click.echo(f"      --always-allow saves: {', '.join(shell['suggested_patterns'])}")


def _edits(raw: Tuple[str, ...]) -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    for item in raw:
        call_id, sep, value = item.partition("=")
        if not sep:
            raise click.UsageError("--edit is CALL_ID='{json arguments}'")
        try:
            parsed = json.loads(value)
        except ValueError as exc:
            raise click.UsageError(f"--edit {call_id}: {exc}") from exc
        if not isinstance(parsed, dict):
            raise click.UsageError(f"--edit {call_id}: the arguments are a JSON object")
        out[call_id] = parsed
    return out


@approvals_group.command("approve")
@click.argument("approval_id")
@click.option("--edit", "edits", multiple=True, help="CALL_ID='{json arguments}' to run instead (repeat)")
@click.option("--always-allow", "remember", is_flag=True,
              help="A command on your own device: also allow its pattern there from now on")
@click.option("--note", default="", help="A note kept with the decision")
@api_url_option()
def approve(approval_id: str, edits: Tuple[str, ...], remember: bool, note: str, api_url: str) -> None:
    """Approve the waiting calls; the turn resumes and they run."""
    payload = api_request("POST", _url(api_url, "approvals", f"/{approval_id}/approve"), headers=get_api_headers(),
                          json={"edits": _edits(edits), "note": note, "remember": remember}, timeout=API_TIMEOUT).json()
    click.echo(f"Approved {_approval_line(payload)}")


@approvals_group.command("reject")
@click.argument("approval_id")
@click.option("--note", default="", help="Why; the agent reads it")
@api_url_option()
def reject(approval_id: str, note: str, api_url: str) -> None:
    """Reject the waiting calls; the turn resumes without them."""
    payload = api_request("POST", _url(api_url, "approvals", f"/{approval_id}/reject"), headers=get_api_headers(),
                          json={"note": note}, timeout=API_TIMEOUT).json()
    click.echo(f"Rejected {_approval_line(payload)}")


@approvals_group.command("metrics")
@click.option("--days", type=int, default=30, show_default=True)
@json_option(help="Print the raw response")
@api_url_option()
def metrics(days: int, as_json: bool, api_url: str) -> None:
    """Approved, rejected and expired requests, and how long a decision took."""
    payload = api_request("GET", _url(api_url, "approvals", "/metrics"), headers=get_api_headers(),
                          params={"days": str(days)}, timeout=API_TIMEOUT).json()
    if as_json:
        emit_json(payload)
        return
    rate = payload.get("approval_rate")
    median = payload.get("median_seconds")
    click.echo(f"Last {days} days: {payload.get('approved')} approved, {payload.get('rejected')} rejected, "
               f"{payload.get('expired')} expired, {payload.get('pending')} waiting")
    click.echo(f"Approval rate: {f'{rate:.0%}' if rate is not None else '-'}; "
               f"median decision: {f'{median:.0f}s' if median is not None else '-'}")


@approvals_group.command("approvers")
@_tenant_option
@json_option(help="Print the raw response")
@api_url_option()
def list_approvers(tenant_id: Optional[str], as_json: bool, api_url: str) -> None:
    """List who approves, and where."""
    payload = api_request("GET", _url(api_url, "approvals", "/approvers"), headers=get_api_headers(),
                          params=_scope(tenant_id), timeout=API_TIMEOUT).json()
    if as_json:
        emit_json(payload)
        return
    items = payload.get("approvers") or []
    if not items:
        click.echo("No approvers: the organization's admins approve.")
    for item in items:
        where = f"project {item.get('project_id')}" if item.get("project_id") else "every project"
        agent = f", agent {item.get('agent_id')}" if item.get("agent_id") else ""
        click.echo(f"{item.get('grant_id')}  {item.get('principal_id')}  in {where}{agent}")


@approvals_group.command("assign")
@click.argument("principal_id")
@click.option("--project", "project_id", default=None, help="Only in this project")
@click.option("--agent", "agent_id", default=None, help="Only for this agent")
@_tenant_option
@api_url_option()
def assign(principal_id: str, project_id: Optional[str], agent_id: Optional[str], tenant_id: Optional[str],
           api_url: str) -> None:
    """Make a member an approver."""
    payload = api_request("POST", _url(api_url, "approvals", "/approvers"), headers=get_api_headers(),
                          params=_scope(tenant_id), timeout=API_TIMEOUT,
                          json={"principal_id": principal_id, "project_id": project_id, "agent_id": agent_id}).json()
    click.echo(f"Assigned {payload.get('principal_id')} ({payload.get('grant_id')})")


@approvals_group.command("unassign")
@click.argument("grant_id")
@_tenant_option
@api_url_option()
def unassign(grant_id: str, tenant_id: Optional[str], api_url: str) -> None:
    """Remove an approver."""
    payload = api_request("DELETE", _url(api_url, "approvals", f"/approvers/{grant_id}"), headers=get_api_headers(),
                          params=_scope(tenant_id), timeout=API_TIMEOUT).json()
    click.echo(f"Removed {payload.get('principal_id')} ({payload.get('grant_id')})")
