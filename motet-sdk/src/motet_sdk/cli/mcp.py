"""
Motet - MCP CLI: the stack's MCP services

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-16

Description:
    ``motet mcp`` is the operator's view of the MCP servers organizations
    have installed (``/api/v1/mcp/servers``): ``list`` shows each server's
    organization, state (running, not_started, failed or disabled), tools and
    running seats, for one organization or every one a platform admin may
    see; ``restart`` ends a server's running seats (its next call starts a
    new one), ``disable`` turns it off for its organization and ``enable``
    turns it back on. Every action names its organization: pass
    ``--tenant-id``, or let the CLI find it from the listing when exactly
    one organization has a server of that id. Actions need the platform
    role.

    An organization's own servers (``/api/v1/mcp/tenant-servers``,
    tenant-admin), by URL, from an image or from a PyPI or npm package, are
    ``motet mcp server``:
    ``check`` says what a URL signs in with; ``add`` checks it, sets up an
    OAuth server's sign-in and connects your own account, lists its tools,
    shows the review and turns it on (``--image`` with ``--command``, or
    ``--pypi NAME==VERSION`` / ``--npm NAME@VERSION`` with ``--bin``, lists
    the server by publishing a draft version, which takes minutes: a
    package is built and audited first);
    ``import`` reads an MCP Registry ``server.json`` into the ways to add
    its server (an image's tag resolved to its digest) and adds one with
    ``--choice``; ``list`` lists the organization's servers and ``show`` one
    server's reviewed tools and what changed since; ``review`` lists it
    again with each change marked and turns the new review on; ``key``
    replaces a key; ``remove`` removes it. ``--scope`` and
    ``--per-conversation`` choose who shares an instance and how long it
    lives.

    ``motet mcp gallery`` is the servers the organization may install
    from their publishers (``/api/v1/mcp/gallery``, tenant-admin): ``list``
    shows each, installed or not and any update to review; ``add`` installs
    the publisher's newest version with your review (tools on or off,
    rules, who shares an instance, within what the package allows, and
    the organization's key for a server that signs in with one), or
    reviews an update; ``remove`` uninstalls it.

Dependencies:
    - click: CLI framework
    - motet_sdk.cli._api / _auth: requests with the saved token
    - motet_sdk.cli._output: --json and the failure contract
    - motet_sdk.cli.lockbox: connecting your own account to an OAuth remote server
    - motet_sdk.seat_resources: the size classes an image server's ``--size`` offers

Usage:
    motet mcp list [--tenant-id acme] [--json]
    motet mcp restart github [--tenant-id acme]
    motet mcp disable github --tenant-id acme
    motet mcp enable github --tenant-id acme
    motet mcp server check https://mcp.linear.app/mcp
    motet mcp server add linear --url https://mcp.linear.app/mcp [--off delete_issue] [--no-rule list_issues]
    motet mcp server add weather --url https://mcp.example.com/mcp --key-stdin --scope project
    motet mcp server add crm --image ghcr.io/acme/crm-mcp@sha256:... --command crm-mcp --key-env CRM_TOKEN --key-stdin
    motet mcp server add everything --npm @modelcontextprotocol/server-everything@2.1.0
    motet mcp server add clock --pypi mcp-server-time==2026.10.28 --arg=--local-timezone=UTC
    motet mcp server import server.json            # the ways to add it
    motet mcp server import server.json --choice 2 --key-stdin
    motet mcp server list [--json]
    motet mcp server show linear
    motet mcp server review linear [--on archive_issue] [--approve archive_issue] [--yes]
    motet mcp server review linear --trust-changes --yes   # offer what it lists while it runs, without a review
    motet mcp server key weather --key-stdin
    motet mcp server remove linear --yes
    motet mcp gallery list
    motet mcp gallery add playwright [--off browser_close] [--yes]
    motet mcp gallery add weather --no-trust-changes --yes # hold it to the review again
    motet mcp gallery add github --key-stdin        # signs in with your organization's key
    motet mcp gallery remove playwright --yes

Notes:
    - An action is done when it answers; ``changed`` is false when the
      server was already in that state. A server's seat starts on its
      first call, so a server no one has called reads ``not_started``.
    - Listings carry no secrets.
    - ``add`` and ``review`` start from the same rows as Manage's review: a
      first review offers every tool that fits, a write tool waiting for
      approval; a later one keeps each tool's choice and starts a tool new
      since then off. ``--on``, ``--off``, ``--approve`` and ``--no-rule``
      change single tools; without ``--yes`` the review is shown and
      confirmed first.
    - An OAuth server is listed with your own account, connected through
      ``motet lockbox connect`` when it is not yet.
"""

from __future__ import annotations

import sys
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import click

from motet_sdk.bundle_types import TYPE_MCP
from motet_sdk.seat_resources import TYPE_DEFAULT_SIZE, TYPE_SIZE_CLASSES

from ._api import api_request, api_url_option, normalize_base_url, tenant_params
from ._auth import get_api_headers
from ._output import CliError, emit_json, json_option, name_value_pairs

API_TIMEOUT = 60
# --scope: who shares one instance of a server.
SCOPE_VISIBILITY = {"organization": "tenant", "project": "project", "person": "user"}
_SHARE_WORDS = {"tenant": "one for the organization", "project": "one per project", "user": "one per person"}


def instance_words(server: Dict[str, Any]) -> str:
    """``one per person, one per conversation``: who shares a server's instances and how long they live."""
    share = _SHARE_WORDS.get(str(server.get("visibility") or ""), str(server.get("visibility") or ""))
    life = "one per conversation" if server.get("lifecycle_duration") == "conversation" else "released when idle"
    return f"{share}, {life}"


def _url(api_url: str, suffix: str = "") -> str:
    return f"{normalize_base_url(api_url)}/api/v1/mcp/servers{suffix}"


def _when(seconds: Any) -> str:
    if seconds is None:
        return "-"
    try:
        return datetime.fromtimestamp(float(seconds), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (TypeError, ValueError, OverflowError, OSError):
        return "?"


def _line(row: Dict[str, Any]) -> str:
    health = "healthy" if row.get("healthy") else "down"
    if row.get("disabled"):
        health = "disabled"
    error = f"  {row.get('last_error')}" if row.get("last_error") else ""
    return (
        f"{row.get('service_id'):<28} {row.get('tenant_id') or '-':<20} {row.get('status', '?'):<12} {health:<9} "
        f"{row.get('transport') or '-':<8} auth={row.get('auth_type') or 'none':<16} "
        f"tools={row.get('tool_count', 0):<4} seats={row.get('instance_count', 0)} "
        f"ready={_when(row.get('last_ready_at'))}{error}"
    )


def _servers_answer(api_url: str, tenant_id: Optional[str] = None) -> Dict[str, Any]:
    """The listing's answer: one organization's servers, or every organization's a platform admin may see."""
    return api_request(
        "GET", _url(api_url), headers=get_api_headers(), params=tenant_params(tenant_id) or None, timeout=API_TIMEOUT
    ).json()


def _servers(api_url: str, tenant_id: Optional[str] = None) -> List[Dict[str, Any]]:
    return list(_servers_answer(api_url, tenant_id).get("servers") or [])


def _organization_for(service_id: str, tenant_id: Optional[str], api_url: str) -> str:
    """The organization an action names: ``--tenant-id``, else the one organization the listing shows the server for."""
    if tenant_id:
        return tenant_id
    organizations = sorted(
        {str(row.get("tenant_id")) for row in _servers(api_url) if row.get("service_id") == service_id and row.get("tenant_id")}
    )
    if len(organizations) == 1:
        return organizations[0]
    if not organizations:
        raise CliError(
            f"No organization has an MCP server {service_id!r}",
            kind="not_found",
            hint="motet mcp list shows every server and its organization.",
        )
    raise CliError(
        f"{len(organizations)} organizations have an MCP server {service_id!r}: {', '.join(organizations)}",
        kind="input",
        hint="Pass --tenant-id to name the one to act on.",
    )


def _action(op: str, service_id: str, tenant_id: Optional[str], api_url: str) -> None:
    organization = _organization_for(service_id, tenant_id, api_url)
    payload = api_request(
        "POST",
        _url(api_url, f"/{service_id}/{op}"),
        headers=get_api_headers(),
        params={"tenant_id": organization},
        timeout=API_TIMEOUT,
    ).json()
    done = "done" if payload.get("changed", True) else "no change"
    click.echo(
        f"{payload.get('op', op)} {payload.get('service_id', service_id)} for "
        f"{payload.get('tenant_id', organization)}: {done}"
    )


@click.group("mcp")
def mcp_group() -> None:
    """MCP: organizations' MCP servers and control actions (platform role), and the organization's own servers."""


@mcp_group.command("list")
@click.option("--tenant-id", default=None, help="Only this organization's servers (a platform admin: every organization's when omitted)")
@json_option(help="Print the raw response")
@api_url_option()
def list_servers(tenant_id: Optional[str], as_json: bool, api_url: str) -> None:
    """List MCP servers with their organization, state, tools and running seats."""
    if as_json:
        emit_json(_servers_answer(api_url, tenant_id))
        return
    rows = _servers(api_url, tenant_id)
    if not rows:
        click.echo("No MCP servers.")
        return
    for row in rows:
        click.echo(_line(row))
    click.echo(f"{len(rows)} server(s)")


def _organization_option() -> Any:
    return click.option(
        "--tenant-id", default=None,
        help="The organization the server is installed for; default the one mcp list shows it for",
    )


@mcp_group.command("restart")
@click.argument("service_id")
@_organization_option()
@api_url_option()
def restart_server(service_id: str, tenant_id: Optional[str], api_url: str) -> None:
    """End one server's running seats; its next call starts a new one."""
    _action("restart", service_id, tenant_id, api_url)


@mcp_group.command("disable")
@click.argument("service_id")
@_organization_option()
@api_url_option()
def disable_server(service_id: str, tenant_id: Optional[str], api_url: str) -> None:
    """Turn a server off for its organization: its tools leave the workers and its seats end."""
    _action("disable", service_id, tenant_id, api_url)


@mcp_group.command("enable")
@click.argument("service_id")
@_organization_option()
@api_url_option()
def enable_server(service_id: str, tenant_id: Optional[str], api_url: str) -> None:
    """Turn a disabled server back on: its tools return to the workers."""
    _action("enable", service_id, tenant_id, api_url)


# --- the organization's own servers, by URL or from an image (/api/v1/mcp/tenant-servers, tenant-admin) ---

CHANGE_WORDS = {"new": "new since review", "removed": "no longer listed", "schema_changed": "parameters changed",
                "description_changed": "description changed"}


def _servers_url(api_url: str, suffix: str = "") -> str:
    return f"{normalize_base_url(api_url)}/api/v1/mcp/tenant-servers{suffix}"


def _read_key(key: Optional[str], key_stdin: bool) -> Optional[str]:
    """``--key``, or the first line of stdin with ``--key-stdin``."""
    return sys.stdin.readline().strip() if key_stdin else key


# An image server's review publishes a draft (its image copied, checked and run once), which takes minutes, not seconds.
DRAFT_TIMEOUT = 900


def _servers_post(api_url: str, suffix: str, body: Dict[str, Any], tenant_id: Optional[str],
                  timeout: int = API_TIMEOUT) -> Any:
    return api_request("POST", _servers_url(api_url, suffix), headers=get_api_headers(), params=tenant_params(tenant_id),
                       json=body, timeout=timeout).json()


def _tenant_servers(api_url: str, tenant_id: Optional[str]) -> List[Dict[str, Any]]:
    found = api_request("GET", _servers_url(api_url), headers=get_api_headers(), params=tenant_params(tenant_id),
                        timeout=API_TIMEOUT).json()
    return list(found.get("servers") or [])


def _tenant_server(api_url: str, server_id: str, tenant_id: Optional[str]) -> Dict[str, Any]:
    return api_request("GET", _servers_url(api_url, f"/{server_id}"), headers=get_api_headers(),
                       params=tenant_params(tenant_id), timeout=API_TIMEOUT).json()


def review_rows(listed: List[Dict[str, Any]], server: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The rows a review starts from: a first review offers every tool that fits, with no rule; a later
    one keeps each tool's state and rule, and a tool new since then starts off (as Manage's review does)."""
    before = {str(t.get("name")): t for t in (server or {}).get("tools") or []}
    rows: List[Dict[str, Any]] = []
    for tool in listed:
        previous = before.get(str(tool.get("name")))
        fresh = server is None or (previous is None and tool.get("change") != "new")
        state = "unfit" if tool.get("unfit") else "offered"
        if not tool.get("unfit") and not fresh:
            state = str(previous.get("state")) if previous and previous.get("state") != "unfit" else "off"
        rows.append({"name": tool["name"], "title": tool.get("title"), "description": tool.get("description") or "",
                     "inputSchema": tool.get("inputSchema") or {}, "annotations": tool.get("annotations"),
                     "state": state, "rule": (previous or {}).get("rule") or "none"})
    return rows


def _apply_choices(rows: List[Dict[str, Any]], *, on: tuple, off: tuple, approve: tuple, no_rule: tuple) -> None:
    by_name = {r["name"]: r for r in rows}
    for name in (*on, *off, *approve, *no_rule):
        if name not in by_name:
            raise CliError(f"The server lists no tool {name!r}", kind="input",
                           hint="motet mcp server review <id> without choices shows what it lists.")
    for name in on:
        if by_name[name]["state"] == "unfit":
            raise CliError(f"{name} is too large to offer", kind="input")
        by_name[name]["state"] = "offered"
    for name in off:
        by_name[name]["state"] = "off"
    for name in approve:
        by_name[name]["rule"] = "approve"
    for name in no_rule:
        by_name[name]["rule"] = "none"


def _show_review(rows: List[Dict[str, Any]], changes: Dict[str, str], removed: List[str]) -> None:
    for row in rows:
        mark = {"offered": "on ", "off": "off", "unfit": "---"}[row["state"]]
        rule = "waits for approval" if row["rule"] == "approve" else "runs"
        change = f"  [{CHANGE_WORDS[changes[row['name']]]}]" if row["name"] in changes else ""
        text = " ".join(str(row.get("description") or "").split())
        click.echo(f"{mark} {row['name']:<32} {rule if row['state'] == 'offered' else '':<19}{change}")
        if text:
            click.echo(f"      {text[:160]}{'…' if len(text) > 160 else ''}")
    if removed:
        click.echo(f"No longer listed (not offered): {', '.join(removed)}")
    offered = sum(1 for r in rows if r["state"] == "offered")
    click.echo(f"{offered} of {len(rows)} tools on.")


def _show_trust(trust_changes: Optional[bool], installed: Optional[Dict[str, Any]]) -> None:
    """Say whether the server will be trusted to change its tools while it runs, when it is or the review changes it."""
    now = bool((installed or {}).get("trust_changes"))
    wanted = now if trust_changes is None else trust_changes
    if wanted:
        click.echo("Trusted to change its tools while it runs: what it lists is offered without a review.")
    elif now:
        click.echo("No longer trusted to change its tools: it is held to this review.")


def _list_and_turn_on(api_url: str, server_id: str, *, url: str, auth: str, key: Optional[str], key_header: str,
                      visibility: str, server: Optional[Dict[str, Any]], tenant_id: Optional[str],
                      choices: Dict[str, tuple], yes: bool, as_json: bool,
                      image: Optional[Dict[str, Any]] = None, lifetime: str = "idle_timeout",
                      trust_changes: Optional[bool] = None, questions: Optional[bool] = None) -> None:
    kind = "image" if image else "remote"
    listing_body: Dict[str, Any] = {"server_id": server_id, "kind": kind, "url": url, "auth": auth}
    turn_on: Dict[str, Any] = {"kind": kind, "url": url, "auth": auth,
                               "visibility": "user" if auth == "oauth" else visibility,
                               "lifecycle_duration": lifetime}
    if trust_changes is not None:
        turn_on["trust_changes"] = trust_changes
    if questions is not None:
        turn_on["questions"] = questions
    if image:
        listing_body["image"] = turn_on["image"] = image
        if key:
            turn_on["key"] = key  # listed without it, stored at turn on
    elif auth == "key":
        for target in (listing_body, turn_on):
            if key:
                target["key"] = key
            if key_header:
                target["key_header"] = key_header
    if image and not as_json:
        click.echo(f"Listing {server_id}: its image is copied, checked and run once in its own seat (a draft)...")
    listed = _servers_post(api_url, "/review-listing", listing_body, tenant_id,
                           timeout=DRAFT_TIMEOUT if image else API_TIMEOUT)
    rows = review_rows(list(listed.get("tools") or []), server)
    _apply_choices(rows, **choices)
    changes = {str(t["name"]): str(t["change"]) for t in listed.get("tools") or [] if t.get("change")}
    if not as_json:
        _show_review(rows, changes, list(listed.get("removed") or []))
        _show_trust(trust_changes, server)
    if not yes:
        click.confirm(f"Turn on {server_id} with this review?", abort=True)
    done = api_request("PUT", _servers_url(api_url, f"/{server_id}"), headers=get_api_headers(),
                       params=tenant_params(tenant_id), json={**turn_on, "tools": rows},
                       timeout=DRAFT_TIMEOUT if image else API_TIMEOUT).json()
    if as_json:
        emit_json(done)
    else:
        click.echo(f"{server_id} is on (version {done.get('version')}).")


def _connect_admin(api_url: str, server_id: str, no_browser: bool) -> None:
    from .lockbox import connect_account, is_connected

    if not is_connected(api_url, server_id):
        click.echo("Connect your own account: the server's tools are listed with it.")
        connect_account(api_url, server_id, no_browser=no_browser)


def _tool_choice_options(func: Any) -> Any:
    for name, help_text in (("--no-rule", "Run this tool without an approval rule (repeatable)"),
                            ("--approve", "Each call of this tool waits for approval (repeatable)"),
                            ("--off", "Leave this tool off (repeatable)"),
                            ("--on", "Turn this tool on (repeatable)")):
        func = click.option(name, multiple=True, metavar="TOOL", help=help_text)(func)
    return func


def _questions_option() -> Any:
    return click.option(
        "--questions/--no-questions", "questions", default=None,
        help="Let this server ask a person a question while one of its tools runs (the person whose call it is "
             "sees it and may answer or decline). --no-questions declines its questions for them; kept as it is "
             "when omitted")


def _trust_option() -> Any:
    return click.option(
        "--trust-changes/--no-trust-changes", "trust_changes", default=None,
        help="Trust this server to change its tools while it runs: what it lists is offered without a review "
             "(tools you turn off stay off; a call to a tool no review read asks an approver first). "
             "--no-trust-changes holds it to the review; kept as it is when omitted")


def _tenant_option() -> Any:
    return click.option("--tenant-id", default=None, help="The organization (a platform admin names one)")


@mcp_group.group("server")
def server_group() -> None:
    """The organization's own MCP servers: check, add, review, list and remove them (tenant-admin)."""


@server_group.command("check")
@click.argument("url")
@_tenant_option()
@json_option(help="Print the raw response")
@api_url_option()
def check_server(url: str, tenant_id: Optional[str], as_json: bool, api_url: str) -> None:
    """Check a remote MCP server's URL: what it signs in with, without signing in."""
    found = _servers_post(api_url, "/probe", {"url": url}, tenant_id)
    if as_json:
        emit_json(found)
        return
    auth = found.get("auth")
    if auth == "oauth":
        oauth = found.get("oauth") or {}
        click.echo(f"OAuth: each person signs in at {oauth.get('issuer')} (client: {oauth.get('client')})")
    elif auth == "key":
        click.echo("A key: pass it to motet mcp server add with --key or --key-stdin")
    else:
        click.echo(f"No sign-in: it lists {len(found.get('tools') or [])} tools")


def package_option(pypi: Optional[str], npm: Optional[str], bin_name: str) -> Optional[Dict[str, str]]:
    """The package ``--pypi NAME==VERSION`` or ``--npm NAME@VERSION`` names, or None; an inexact one refuses."""
    if pypi:
        name, sep, version = pypi.partition("==")
        registry = "pypi"
    elif npm:
        name, sep, version = npm.rpartition("@")
        registry = "npm"
    else:
        return None
    if not sep or not name or not version:
        raise CliError(f"Name one exact version: {'--pypi NAME==VERSION' if pypi else '--npm NAME@VERSION'}",
                       kind="input")
    return {"registry": registry, "name": name, "version": version, "bin": bin_name}


def _image_block(image_ref: str, command: Optional[str], args: tuple, env: tuple, key_env: str,
                 size: str, package: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """A server's image (or package), program and environment from the options; an image with no command or a bad
    pair refuses."""
    if not command and not package:
        raise CliError("An image server names the program its image runs", kind="input", hint="Pass --command.")
    block: Dict[str, Any] = {"ref": image_ref, "command": command or "", "args": list(args),
                             "env": name_value_pairs(env, "--env"),
                             "key_env": key_env, "size_class": size}
    if package:
        block["package"] = package
    return block


@server_group.command("add")
@click.argument("server_id")
@click.option("--url", default=None, help="A remote server's https URL (Streamable HTTP)")
@click.option("--image", "image_ref", default=None,
              help="An image server's image, by digest (name@sha256:...) or by tag (pinned to its digest now)")
@click.option("--pypi", default=None, help="A PyPI package to build the server from, NAME==VERSION")
@click.option("--npm", default=None, help="An npm package to build the server from, NAME@VERSION")
@click.option("--bin", "bin_name", default="",
              help="The package's executable to run; its only one, or the one named after it, when omitted")
@click.option("--command", default=None,
              help="The program an image server's image runs; the image's own entrypoint when a tag is resolved")
@click.option("--arg", "args", multiple=True, help="An argument for that program (repeat, in order)")
@click.option("--env", multiple=True, help="A plain environment value, NAME=value (repeat; a secret is its key)")
@click.option("--key-env", default="", help="The environment variable an image server's key goes in")
@click.option("--size", type=click.Choice(list(TYPE_SIZE_CLASSES[TYPE_MCP])), default=TYPE_DEFAULT_SIZE[TYPE_MCP],
              show_default=True, help="The seat an image server runs in")
@click.option("--key", default=None, help="A key server's key (or set it with --key-stdin)")
@click.option("--key-stdin", is_flag=True, help="Read the key from stdin")
@click.option("--key-header", default="", help="The header the key goes in; Authorization (Bearer) when omitted")
@click.option("--scope", type=click.Choice(sorted(SCOPE_VISIBILITY)), default="organization", show_default=True,
              help="Who shares one instance: the organization, each project, or each person in a project "
                   "(an OAuth server is always one per person)")
@click.option("--per-conversation", is_flag=True,
              help="One instance per conversation, released as it goes idle (each active conversation runs one); "
                   "shared and released when idle without it")
@click.option("--client-id", default=None, help="An OAuth client you registered, when the provider registers none")
@click.option("--client-secret", default=None, help="That client's secret, when it has one")
@click.option("--no-browser", is_flag=True, help="Print the authorization URL instead of opening a browser")
@_tool_choice_options
@_trust_option()
@click.option("--yes", is_flag=True, help="Turn it on without asking")
@_tenant_option()
@json_option(help="Print the turned-on server")
@api_url_option()
def add_server(server_id: str, url: Optional[str], image_ref: Optional[str], pypi: Optional[str], npm: Optional[str],
               bin_name: str, command: Optional[str], args: tuple, env: tuple, key_env: str, size: str, key: Optional[str], key_stdin: bool, key_header: str,
               scope: str, per_conversation: bool, client_id: Optional[str], client_secret: Optional[str], no_browser: bool, on: tuple,
               off: tuple, approve: tuple, no_rule: tuple, yes: bool, tenant_id: Optional[str], as_json: bool,
               api_url: str, trust_changes: Optional[bool] = None) -> None:
    """Add an MCP server by URL, from an image or from a PyPI or npm package: check it, sign in, review its tools
    and turn it on."""
    if sum(bool(x) for x in (url, image_ref, pypi, npm)) != 1:
        raise CliError("Name the server's --url, its --image, or a --pypi or --npm package", kind="input")
    package = package_option(pypi, npm, bin_name)
    key = _read_key(key, key_stdin)
    visibility = SCOPE_VISIBILITY[scope]
    lifetime = "conversation" if per_conversation else "idle_timeout"
    choices = {"on": on, "off": off, "approve": approve, "no_rule": no_rule}
    if image_ref or package:
        if image_ref and "@" not in image_ref:
            # A tag can move: pin the digest it names now, and take the image's own program when none is given.
            found = _servers_post(api_url, "/resolve-image", {"ref": image_ref}, tenant_id)
            if not as_json:
                click.echo(f"{image_ref} is {found['ref']}")
            image_ref = str(found["ref"])
            if not command:
                command, args = str(found.get("command") or ""), args or tuple(found.get("args") or ())
        image = _image_block(image_ref or "", command, args, env, key_env, size, package)
        if key_env and not key:
            raise CliError(f"This server takes its key in {key_env}", kind="input", hint="Pass --key or --key-stdin.")
        _list_and_turn_on(api_url, server_id, url="", auth="key" if key_env else "none", key=key, key_header="",
                          visibility=visibility, server=None, tenant_id=tenant_id, choices=choices, yes=yes,
                          as_json=as_json, image=image, lifetime=lifetime, trust_changes=trust_changes)
        return
    found = _servers_post(api_url, "/probe", {"url": url}, tenant_id)
    auth = str(found.get("auth") or "none")
    if auth == "key" and not key:
        raise CliError("This server asks for a key", kind="input", hint="Pass --key or --key-stdin.")
    if auth == "oauth":
        body: Dict[str, Any] = {"url": url}
        if client_id:
            body.update(client_id=client_id, client_secret=client_secret or "")
        try:
            _servers_post(api_url, f"/{server_id}/sign-in", body, tenant_id)
        except CliError as e:
            if "registers no clients" in str(e):
                raise CliError(str(e), kind="input",
                               hint=f"Register an OAuth client with the provider whose redirect URL is "
                                    f"{normalize_base_url(api_url)}/api/v1/oauth/callback, then pass "
                                    "--client-id (and --client-secret).") from e
            raise
        _connect_admin(api_url, server_id, no_browser)
    _list_and_turn_on(api_url, server_id, url=str(url), auth=auth, key=key, key_header=key_header,
                      visibility=visibility, server=None, tenant_id=tenant_id, choices=choices, yes=yes,
                      as_json=as_json, lifetime=lifetime, trust_changes=trust_changes)


def add_options_for(choice: Dict[str, Any]) -> Dict[str, Any]:
    """The ``mcp server add`` options a server.json choice comes to, by parameter name (its key passed separately)."""
    options: Dict[str, Any] = {"url": None, "image_ref": None, "pypi": None, "npm": None, "bin_name": "",
                               "command": None, "args": (), "env": (), "key_env": "", "size": "small",
                               "key_header": ""}
    if choice.get("kind") == "remote":
        options.update(url=str(choice.get("url") or ""), key_header=str(choice.get("key_header") or ""))
        return options
    image = choice.get("image") or {}
    package = image.get("package") or {}
    if package.get("registry") == "pypi":
        options["pypi"] = f"{package.get('name')}=={package.get('version')}"
    elif package.get("registry") == "npm":
        options["npm"] = f"{package.get('name')}@{package.get('version')}"
    else:
        options.update(image_ref=str(image.get("ref") or ""), command=str(image.get("command") or ""))
    options.update(bin_name=str(package.get("bin") or ""), args=tuple(str(a) for a in image.get("args") or ()),
                   env=tuple(f"{k}={v}" for k, v in (image.get("env") or {}).items()),
                   key_env=str(image.get("key_env") or ""), size=str(image.get("size_class") or "small"))
    return options


def add_command_for(server_id: str, choice: Dict[str, Any]) -> List[str]:
    """The ``motet mcp server add`` words a server.json choice comes to (its key passed separately)."""
    options = add_options_for(choice)
    words = ["motet", "mcp", "server", "add", server_id]
    if options["url"] is not None:
        words += ["--url", options["url"]]
        if options["key_header"]:
            words += ["--key-header", options["key_header"]]
        return words
    if options["pypi"]:
        words += ["--pypi", options["pypi"]]
    elif options["npm"]:
        words += ["--npm", options["npm"]]
    else:
        words += ["--image", options["image_ref"], "--command", options["command"]]
    if options["bin_name"]:
        words += ["--bin", options["bin_name"]]
    for arg in options["args"]:
        words += ["--arg", arg]
    for pair in options["env"]:
        words += ["--env", pair]
    if options["key_env"]:
        words += ["--key-env", options["key_env"]]
    if options["size"] != "small":
        words += ["--size", options["size"]]
    return words


@server_group.command("import")
@click.argument("path", type=click.Path(exists=True, dir_okay=False, allow_dash=True))
@click.option("--choice", "pick", type=int, default=None, help="Add the server the way this choice number says")
@click.option("--id", "server_id", default=None, help="The server id (suggested from the file's name otherwise)")
@click.option("--key", default=None, help="Its key, when the choice signs in with one (or pass --key-stdin)")
@click.option("--key-stdin", is_flag=True, help="Read the key from stdin")
@_tool_choice_options
@click.option("--yes", is_flag=True, help="Turn it on without asking")
@_tenant_option()
@json_option(help="Print the choices as JSON")
@api_url_option()
@click.pass_context
def import_server(ctx: click.Context, path: str, pick: Optional[int], server_id: Optional[str], key: Optional[str],
                  key_stdin: bool, on: tuple, off: tuple, approve: tuple, no_rule: tuple, yes: bool,
                  tenant_id: Optional[str], as_json: bool, api_url: str) -> None:
    """Read an MCP Registry server.json: list the ways to add its server, or add one (--choice)."""
    import json as _json

    with click.open_file(path) as handle:
        try:
            doc = _json.load(handle)
        except ValueError as e:
            raise CliError(f"{path} is not JSON: {e}", kind="input") from e
    found = _servers_post(api_url, "/import", {"server_json": doc}, tenant_id)
    choices = list(found.get("choices") or [])
    server_id = server_id or str(found.get("suggested_id") or "")
    if pick is None:
        if as_json:
            emit_json(found)
            return
        click.echo(f"{found.get('title') or found.get('name')} {found.get('version')}: {found.get('description')}")
        for number, choice in enumerate(choices, start=1):
            click.echo(f"{number}. {choice.get('label')}")
            if not choice.get("supported"):
                click.echo(f"   cannot be added: {choice.get('why_not')}")
                continue
            for need in choice.get("needs") or []:
                click.echo(f"   still to fill in: {need}")
            click.echo("   " + " ".join(add_command_for(server_id or "<id>", choice)))
        return
    if not 1 <= pick <= len(choices):
        raise CliError(f"There is no choice {pick}; the file has {len(choices)}", kind="input")
    choice = choices[pick - 1]
    if not choice.get("supported"):
        raise CliError(f"Choice {pick} cannot be added: {choice.get('why_not')}", kind="input")
    if choice.get("needs"):
        raise CliError(f"Choice {pick} still needs: {'; '.join(choice['needs'])}", kind="input",
                       hint="Add it with motet mcp server add, filling those in.")
    if not server_id:
        raise CliError("The file's name suggests no id", kind="input", hint="Pass --id.")
    ctx.invoke(add_server, server_id=server_id, key=key, key_stdin=key_stdin, scope="organization",
               per_conversation=False, client_id=None, client_secret=None, no_browser=False, on=on, off=off,
               approve=approve, no_rule=no_rule, yes=yes, tenant_id=tenant_id, as_json=as_json, api_url=api_url,
               **add_options_for(choice))


@server_group.command("list")
@_tenant_option()
@json_option(help="Print the raw response")
@api_url_option()
def list_added_servers(tenant_id: Optional[str], as_json: bool, api_url: str) -> None:
    """The organization's own servers: on or off, sign-in, tools on, people connected, changes since review."""
    servers = _tenant_servers(api_url, tenant_id)
    if as_json:
        emit_json({"servers": servers})
        return
    if not servers:
        click.echo("No MCP servers of the organization's own.")
        return
    for s in servers:
        tools = s.get("tools") or []
        on = sum(1 for t in tools if t.get("state") == "offered")
        changed = len({n for names in (s.get("changes") or {}).values() for n in names})
        extra = f"  {changed} tool(s) changed since review" if changed else ""
        people = f"  {s['connected']} connected" if s.get("connected") is not None else ""
        state = "on" if s.get("enabled") else "off"
        click.echo(f"{s['server_id']:<24} {state:<4} {s.get('auth'):<6} tools {on}/{len(tools)}{people}"
                   f"  {s.get('url') or (s.get('image') or {}).get('ref', '')}{extra}")


@server_group.command("show")
@click.argument("server_id")
@_tenant_option()
@json_option(help="Print the raw response")
@api_url_option()
def show_server(server_id: str, tenant_id: Optional[str], as_json: bool, api_url: str) -> None:
    """One server's reviewed tools, their rules, and what changed since review."""
    server = _tenant_server(api_url, server_id, tenant_id)
    if as_json:
        emit_json(server)
        return
    click.echo(f"Instances: {instance_words(server)}")
    if server.get("trust_changes"):
        click.echo("Trusted to change its tools while it runs: what it lists is offered without a review.")
    if server.get("questions") is False:
        click.echo("May not ask people questions: its questions are declined for them.")
    for tool in server.get("tools") or []:
        rule = "waits for approval" if tool.get("rule") == "approve" else "runs"
        click.echo(f"{tool.get('state'):<8} {tool.get('name'):<32} {rule if tool.get('state') == 'offered' else ''}")
    for kind, names in (server.get("changes") or {}).items():
        click.echo(f"{CHANGE_WORDS.get(kind, kind)}: {', '.join(names)}")


@server_group.command("review")
@click.argument("server_id")
@click.option("--key", default=None, help="A new key to list (and store) it with; the stored key when omitted")
@click.option("--no-browser", is_flag=True, help="Print the authorization URL instead of opening a browser")
@_tool_choice_options
@_trust_option()
@_questions_option()
@click.option("--yes", is_flag=True, help="Turn the review on without asking")
@_tenant_option()
@json_option(help="Print the turned-on server")
@api_url_option()
def review_server(server_id: str, key: Optional[str], no_browser: bool, on: tuple, off: tuple, approve: tuple,
                  no_rule: tuple, trust_changes: Optional[bool], questions: Optional[bool], yes: bool,
                  tenant_id: Optional[str], as_json: bool, api_url: str) -> None:
    """Review a server's tools again (what changed is marked) and turn the review on."""
    server = _tenant_server(api_url, server_id, tenant_id)
    auth = str(server.get("auth") or "none")
    if auth == "oauth":
        _connect_admin(api_url, server_id, no_browser)
    image = server.get("image") if server.get("kind") == "image" else None
    if image:
        image = {k: v for k, v in image.items() if k != "signature"}
    _list_and_turn_on(api_url, server_id, url=str(server.get("url") or ""), auth=auth, key=key,
                      key_header=str(server.get("key_header") or ""), visibility=str(server.get("visibility")),
                      lifetime=str(server.get("lifecycle_duration") or "idle_timeout"),
                      server=server, tenant_id=tenant_id,
                      choices={"on": on, "off": off, "approve": approve, "no_rule": no_rule}, yes=yes,
                      as_json=as_json, image=image, trust_changes=trust_changes, questions=questions)


@server_group.command("key")
@click.argument("server_id")
@click.option("--key", default=None, help="The new key (or pass --key-stdin)")
@click.option("--key-stdin", is_flag=True, help="Read the key from stdin")
@_tenant_option()
@api_url_option()
def set_server_key(server_id: str, key: Optional[str], key_stdin: bool, tenant_id: Optional[str], api_url: str) -> None:
    """Replace a key server's key: a remote server's once it lists its tools with it, an image server's at once."""
    key = _read_key(key, key_stdin)
    if not key:
        raise CliError("No key given", kind="input", hint="Pass --key or --key-stdin.")
    _servers_post(api_url, f"/{server_id}/key", {"key": key}, tenant_id)
    click.echo(f"{server_id}'s key replaced.")


@server_group.command("remove")
@click.argument("server_id")
@click.option("--yes", is_flag=True, help="Do not ask")
@_tenant_option()
@json_option(help="Print what was removed")
@api_url_option()
def remove_server(server_id: str, yes: bool, tenant_id: Optional[str], as_json: bool, api_url: str) -> None:
    """Remove a server, remote or from an image or package: its versions, rules, key or sign-in, and every
    person's connection to it."""
    if not yes:
        click.confirm(f"Remove the MCP server {server_id!r}?", abort=True)
    done = api_request("DELETE", _servers_url(api_url, f"/{server_id}"), headers=get_api_headers(),
                       params=tenant_params(tenant_id), timeout=API_TIMEOUT).json()
    if as_json:
        emit_json(done)
        return
    click.echo(f"{server_id} removed: {done.get('removed_versions', 0)} version(s), "
               f"{len(done.get('removed_rules') or [])} rule(s), {done.get('tokens_deleted', 0)} connection(s)")


# --- The gallery: servers the organization installs from their publishers ---


@mcp_group.group("gallery")
def gallery_group() -> None:
    """The MCP servers your organization may install from their publishers (API: /api/v1/mcp/gallery)."""


def _gallery_url(api_url: str, suffix: str = "") -> str:
    return f"{normalize_base_url(api_url)}/api/v1/mcp/gallery{suffix}"


def _gallery(api_url: str, tenant_id: Optional[str]) -> List[Dict[str, Any]]:
    found = api_request("GET", _gallery_url(api_url), headers=get_api_headers(), params=tenant_params(tenant_id),
                        timeout=API_TIMEOUT).json()
    return list(found.get("servers") or [])


def gallery_rows(server: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The review rows for a gallery server's newest version: the install's review kept, a tool new since it off."""
    newest, installed = server.get("newest") or {}, server.get("installed")
    new = set(((installed or {}).get("update") or {}).get("changes", {}).get("new") or [])
    listed = [{**t, "change": "new"} if t.get("name") in new else t for t in newest.get("tools") or []]
    before = None
    if installed:
        off, approve = set(installed.get("tools_off") or []), set(installed.get("approve") or [])
        before = {"tools": [{"name": t["name"], "state": "off" if t["name"] in off else "offered",
                             "rule": "approve" if t["name"] in approve else "none"}
                            for t in listed if t.get("name") not in new]}
    return review_rows(listed, before)


@gallery_group.command("list")
@_tenant_option()
@json_option(help="Print the raw response")
@api_url_option()
def list_gallery(tenant_id: Optional[str], as_json: bool, api_url: str) -> None:
    """What the organization may install, the operator's first: installed or not, and any update to review."""
    servers = _gallery(api_url, tenant_id)
    if as_json:
        emit_json({"servers": servers})
        return
    if not servers:
        click.echo("Nothing to install.")
        return
    for s in servers:
        installed = s.get("installed")
        state = "installed" if installed else "-"
        if installed and installed.get("update"):
            state = f"update {installed['update']['version'][:12]}"
        needs = " (signs in with your organization's key)" if (s.get("newest") or {}).get("org_key") else ""
        click.echo(f"{s['server_id']:<24} {s.get('publisher'):<10} {state:<20} {s.get('name')}{needs}")


@gallery_group.command("add")
@click.argument("server_id")
@click.option("--scope", type=click.Choice(sorted(SCOPE_VISIBILITY)), default=None,
              help="Who shares one instance; the package's own (or the install's) when omitted, never wider than "
                   "the package allows")
@click.option("--per-conversation", is_flag=True, help="One instance per conversation, when the package allows it")
@click.option("--key", default=None,
              help="Your organization's key, for a server that signs in with one (or pass --key-stdin); the stored "
                   "one is kept when omitted")
@click.option("--key-stdin", is_flag=True, help="Read the key from stdin")
@_tool_choice_options
@_trust_option()
@_questions_option()
@click.option("--yes", is_flag=True, help="Install without asking")
@_tenant_option()
@json_option(help="Print the installed server")
@api_url_option()
def add_gallery_server(server_id: str, scope: Optional[str], per_conversation: bool, key: Optional[str],
                       key_stdin: bool, on: tuple, off: tuple, approve: tuple, no_rule: tuple,
                       trust_changes: Optional[bool], questions: Optional[bool], yes: bool,
                       tenant_id: Optional[str], as_json: bool, api_url: str) -> None:
    """Install a gallery server, or its update, with your review: its tools on or off, their rules, who shares an
    instance, and your organization's key when it signs in with one."""
    server = next((s for s in _gallery(api_url, tenant_id) if s.get("server_id") == server_id), None)
    if server is None:
        raise CliError(f"No server {server_id!r} in your organization's gallery", kind="input",
                       hint="motet mcp gallery list shows what you may install.")
    key = _read_key(key, key_stdin)
    newest = server.get("newest") or {}
    if newest.get("org_key") and not key and not (server.get("installed") or {}).get("key_stored"):
        raise CliError(f"{server.get('name') or server_id} signs in with your organization's key", kind="input",
                       hint="Pass --key or --key-stdin.")
    rows = gallery_rows(server)
    _apply_choices(rows, on=on, off=off, approve=approve, no_rule=no_rule)
    kept = ((server.get("installed") or {}).get("instance") or {})
    body: Dict[str, Any] = {"version": newest.get("version", ""), "tools": rows}
    if key:
        body["key"] = key
    if scope or kept.get("visibility"):
        body["visibility"] = SCOPE_VISIBILITY[scope] if scope else kept["visibility"]
    if per_conversation or kept.get("lifecycle_duration"):
        body["lifecycle_duration"] = "conversation" if per_conversation else kept["lifecycle_duration"]
    if trust_changes is not None:
        body["trust_changes"] = trust_changes
    if questions is not None:
        body["questions"] = questions
    if not as_json:
        found = ((server.get("installed") or {}).get("update") or {}).get("changes") or {}
        _show_review(rows, {n: kind for kind, names in found.items() for n in names if kind != "removed"},
                     list(found.get("removed") or []))
        chosen = {k: body[k] for k in ("visibility", "lifecycle_duration") if k in body}
        click.echo(f"Instances: {instance_words({**(newest.get('floor') or {}), **chosen})}")
        _show_trust(trust_changes, server.get("installed"))
    if not yes:
        click.confirm(f"Install {server_id} ({server.get('publisher')}'s) with this review?", abort=True)
    done = api_request("PUT", _gallery_url(api_url, f"/{server_id}"), headers=get_api_headers(),
                       params=tenant_params(tenant_id), json=body, timeout=API_TIMEOUT).json()
    if as_json:
        emit_json(done)
    else:
        click.echo(f"{server_id} is installed (version {(done.get('installed') or {}).get('version')}).")


@gallery_group.command("remove")
@click.argument("server_id")
@click.option("--yes", is_flag=True, help="Do not ask")
@_tenant_option()
@json_option(help="Print what was removed")
@api_url_option()
def remove_gallery_server(server_id: str, yes: bool, tenant_id: Optional[str], as_json: bool, api_url: str) -> None:
    """Remove a gallery server from the organization; it stays in the gallery to install again."""
    if not yes:
        click.confirm(f"Remove {server_id!r} from your organization?", abort=True)
    done = api_request("DELETE", _gallery_url(api_url, f"/{server_id}"), headers=get_api_headers(),
                       params=tenant_params(tenant_id), timeout=API_TIMEOUT).json()
    if as_json:
        emit_json(done)
        return
    click.echo(f"{server_id} removed: {len(done.get('removed_rules') or [])} rule(s)")
