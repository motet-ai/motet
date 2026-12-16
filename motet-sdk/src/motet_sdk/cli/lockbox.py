"""
Motet - Lockbox CLI: the accounts and tokens agents use for you

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-21

Description:
    ``motet lockbox`` manages your lockbox (``/api/v1/lockbox``): the
    accounts you signed in to and the tokens you pasted, which agents and
    tools use for you. ``list`` shows every service you can have an entry
    for in your organization and the entry your project uses, ``show``
    shows one, ``connect`` signs in to a service in your browser and waits
    until the entry is stored, ``add`` saves a token read from standard
    input, ``allow`` lets one MCP server use an entry in your project (or
    switches that off), ``refresh`` renews a sign-in's tokens, and
    ``remove`` deletes an entry. The lockbox never gives a value back: the
    CLI sends a token once and never sees one again.

    ``motet lockbox org`` is the organization's own lockbox, for its
    admins (``/api/v1/lockbox/organization``): ``list`` its entries, the
    servers whose key is their own and what needs an admin; ``add`` a
    token (from standard input, checked first); ``check`` it; ``use`` to
    switch an installed server's use in the current project; ``share`` with
    a service principal an installed bundle declares under ``run_as``; and
    ``remove``. A platform admin names the organization with
    ``--tenant-id``.

    ``motet vault`` is the raw credential store beneath (an organization's
    keys and other rows, by id); the lockbox is a person's own entries
    above it, each with where it is used and what may use it.

Dependencies:
    - click: CLI framework
    - motet_sdk.cli._api / _auth: requests with the saved token
    - motet_sdk.cli._output: --json and the failure contract
    - motet_sdk.cli.auth: opening the browser

Usage:
    motet lockbox list [--json]
    motet lockbox show github [--json]
    motet lockbox connect google_workspace [--this-project] [--no-browser] [--no-wait] [--timeout 300]
    printf '%s' "$TOKEN" | motet lockbox add github [--this-project] [--allow github]
    motet lockbox allow github github [--off]
    motet lockbox refresh google_workspace
    motet lockbox remove github [--scope project|organization] [--yes]
    motet lockbox org list [--tenant-id acme] [--json]
    printf '%s' "$BOT_TOKEN" | motet lockbox org add github [--this-project]
    motet lockbox org share github triage/bot [--stop]
    motet lockbox org use github github [--off]
    motet lockbox org check github
    motet lockbox org remove github [--scope project|organization] [--yes]

Notes:
    - ``add`` reads the token from standard input and never from an
      argument, so it is not left in the shell's history or the process
      list. At a terminal it asks for it without echo. The API checks the
      token with its provider before storing it: one the provider does not
      accept is refused (exit 1) and nothing is stored.
    - An entry made by ``add`` serves every project of your organization
      unless ``--this-project`` makes it your current project's own, which
      is used there in place of the other.
    - ``connect`` asks the API for the authorization URL (``POST
      /api/v1/oauth/{service}/initiate``); the provider sends the browser
      back to the API's callback, which stores the tokens and shows a
      page. The CLI polls ``show`` every 2 s until the entry is connected
      or ``--timeout`` passes (exit 1 with a hint); ``--no-wait`` prints
      the URL and returns. A sign-in serves every project of your
      organization unless ``--this-project`` makes it your current
      project's own; a project that already has its own sign-in replaces
      that one.
    - ``allow`` names an MCP server by its id; the use is allowed in your
      current project only.
    - ``connect_account`` and ``is_connected`` are what ``motet mcp add``
      and ``review`` use to connect the admin's own account to an OAuth
      remote server before its tools are listed.
"""

from __future__ import annotations

import sys
import time
from typing import Any, Dict, Optional
from urllib.parse import quote

import click

from ._api import api_request, api_url_option, normalize_base_url
from ._auth import get_api_headers
from ._output import CliError, emit_json, json_option
from .auth import _open_browser

API_TIMEOUT = 60
CONNECT_WAIT_SECONDS = 300
POLL_SECONDS = 2.0

_STATE_WORDS = {"connected": "connected", "needs_reconnect": "needs reconnect", "needs_connection": "not connected"}


def _entries_url(api_url: str) -> str:
    return f"{normalize_base_url(api_url)}/api/v1/lockbox/entries"


def _entry_url(api_url: str, entry: str) -> str:
    return f"{normalize_base_url(api_url)}/api/v1/lockbox/entries/{quote(entry, safe='')}"


def _use_url(api_url: str, entry: str, consumer: str) -> str:
    return f"{normalize_base_url(api_url)}/api/v1/lockbox/entries/{quote(entry, safe='')}/uses/{quote(consumer, safe='')}"


def _sign_in_url(api_url: str, service: str, action: str) -> str:
    return f"{normalize_base_url(api_url)}/api/v1/oauth/{quote(service, safe='')}/{action}"


def _show(api_url: str, entry: str) -> Dict[str, Any]:
    return api_request("GET", _entry_url(api_url, entry), headers=get_api_headers(), timeout=API_TIMEOUT).json()


def _connected(row: Dict[str, Any]) -> bool:
    return row.get("state") == "connected"


def _how(row: Dict[str, Any]) -> str:
    """How the stored entry was made, in words: signed in, or a token and its last four characters."""
    if row.get("kind") == "token":
        return f"token ending {row['last4']}" if row.get("last4") else "token"
    return "signed in" if row.get("kind") == "sign_in" else ""


def _entry_line(row: Dict[str, Any]) -> str:
    entry = row.get("entry")
    state = _STATE_WORDS.get(str(row.get("state")), str(row.get("state")))
    if not row.get("kind"):
        return f"{entry}: {state}"
    parts = [state, _how(row)]
    if row.get("account"):
        parts.append(f"as {row['account']}")
    parts.append("every project" if row.get("scope") == "organization" else f"project {row.get('project_id')} only")
    if row.get("reconnect_reason"):
        parts.append(f"reason {row['reconnect_reason']}")
    if row.get("expires_at"):
        parts.append(f"expires {row['expires_at']}")
    if row.get("has_refresh_token") is not None:
        parts.append("refresh token " + ("yes" if row["has_refresh_token"] else "no"))
    line = f"{entry}: {', '.join(p for p in parts if p)}"
    if row.get("scopes"):
        line += "\n  scopes: " + " ".join(row["scopes"])
    for use in row.get("uses") or []:
        switch = "on" if use.get("allowed") and use.get("on") else "off"
        if use.get("stale"):
            # A schedule allowed for something else than it runs now: its runs use no account, whatever its switch.
            switch = "needs your approval again (what the schedule runs has changed)"
        line += f"\n  used by {use.get('consumer')} in {use.get('project_id')}: {switch}"
    return line


def _consumer(server: str) -> str:
    """The consumer id of an MCP server (``mcp:{server}``), from its id or the full consumer id."""
    name = server.strip()
    return name if name.startswith("mcp:") else f"mcp:{name}"


@click.group("lockbox")
def lockbox_group() -> None:
    """Lockbox: the accounts and tokens agents and tools use for you."""


def is_connected(api_url: str, service: str) -> bool:
    """Whether the signed-in person has a working entry for ``service`` in their project."""
    try:
        return _connected(_show(api_url, service))
    except CliError as exc:
        if exc.status == 404:
            return False  # not a service of this organization yet
        raise


def connect_account(api_url: str, service: str, *, no_browser: bool = False, wait: bool = True,
                    wait_seconds: int = CONNECT_WAIT_SECONDS, this_project: bool = False) -> None:
    """Start the sign-in in the browser (or print its URL) and, with ``wait``, wait until the entry is connected.

    ``this_project`` makes it the current project's own entry; otherwise the API decides (every project,
    unless this project already has its own sign-in).
    """
    params: Optional[Dict[str, str]] = {"every_project": "false"} if this_project else None
    started = api_request(
        "POST", _sign_in_url(api_url, service, "initiate"), headers=get_api_headers(), params=params,
        timeout=API_TIMEOUT
    ).json()
    _open_browser(started["authorization_url"], no_browser)
    if not wait:
        return
    click.echo(f"Waiting for {service} to be connected (up to {wait_seconds} s)...")
    deadline = time.monotonic() + wait_seconds
    while True:
        row = _show(api_url, service)
        if _connected(row):
            click.echo(_entry_line(row))
            return
        if time.monotonic() >= deadline:
            raise CliError(
                f"{service} was not connected within {wait_seconds} s",
                kind="error",
                hint=f"Finish the sign-in in the browser, then run motet lockbox show {service}.",
            )
        time.sleep(POLL_SECONDS)


@lockbox_group.command("connect")
@click.argument("service")
@click.option("--this-project", is_flag=True, help="Make it your current project's own sign-in instead of one for "
                                                   "every project.")
@click.option("--no-browser", is_flag=True, help="Print the authorization URL instead of opening a browser.")
@click.option("--no-wait", is_flag=True, help="Return after printing the URL; do not wait for the callback.")
@click.option(
    "--timeout",
    "wait_seconds",
    type=int,
    default=CONNECT_WAIT_SECONDS,
    show_default=True,
    help="Seconds to wait for the entry to be connected.",
)
@api_url_option()
def connect(service: str, this_project: bool, no_browser: bool, no_wait: bool, wait_seconds: int,
            api_url: str) -> None:
    """Connect an account: sign in to the service in your browser."""
    connect_account(api_url, service, no_browser=no_browser, wait=not no_wait, wait_seconds=wait_seconds,
                    this_project=this_project)


@lockbox_group.command("list")
@json_option(help="Print the raw response")
@api_url_option()
def list_entries(as_json: bool, api_url: str) -> None:
    """The services your lockbox lists (one you have, or one something installed asks for), the entry your
    project uses for each, and the other services you can add."""
    found = api_request("GET", _entries_url(api_url), headers=get_api_headers(), timeout=API_TIMEOUT).json()
    if as_json:
        emit_json(found)
        return
    every = found.get("entries") or []
    if not every:
        click.echo("No services to connect.")
        return
    # Listed: you have an entry, or something your organization installed asks for it. The rest you can add.
    rows = [row for row in every if row.get("listed", True)]
    addable = sorted(str(row.get("entry")) for row in every if not row.get("listed", True))
    if not rows:
        click.echo("Nothing in your organization asks for one of your accounts yet.")
    for row in rows:
        state = _STATE_WORDS.get(str(row.get("state")), str(row.get("state")))
        how = _how(row) or "/".join(str(kind).replace("_", "-") for kind in row.get("kinds") or [])
        account = f"as {row['account']}" if row.get("account") else ""
        source = "  (your organization's)" if row.get("source") == "organization" else ""
        click.echo(f"{row.get('entry'):<28} {state:<16} {how:<20} {account:<24} {row.get('title')}{source}".rstrip())
    if addable:
        click.echo(f"You can also add: {', '.join(addable)} (motet lockbox add <service>)")


@lockbox_group.command("show")
@click.argument("entry")
@json_option(help="Print the raw response")
@api_url_option()
def show(entry: str, as_json: bool, api_url: str) -> None:
    """One entry: its state, the account it acts as, its expiry and what uses it. Never its value."""
    payload = _show(api_url, entry)
    if as_json:
        emit_json(payload)
        return
    click.echo(_entry_line(payload))


def _read_token() -> str:
    """The token from standard input: asked for without echo at a terminal, read whole otherwise."""
    if sys.stdin.isatty():
        return str(click.prompt("Token", hide_input=True)).strip()
    return sys.stdin.read().strip()


@lockbox_group.command("add")
@click.argument("entry")
@click.option("--this-project", is_flag=True, help="Make it your current project's own entry instead of one for "
                                                   "every project.")
@click.option("--allow", "allow_server", default=None, metavar="SERVER",
              help="Also allow this MCP server to use the entry in your current project.")
@json_option(help="Print the raw response")
@api_url_option()
def add(entry: str, this_project: bool, allow_server: Optional[str], as_json: bool, api_url: str) -> None:
    """Save a token as your entry for a service. The token is read from standard input."""
    token = _read_token()
    if not token:
        raise CliError("No token on standard input", kind="input",
                       hint=f"Pipe it in: printf '%s' \"$TOKEN\" | motet lockbox add {entry}")
    body: Dict[str, Any] = {"token": token, "every_project": not this_project}
    if allow_server:
        body["allow"] = _consumer(allow_server)
    payload = api_request("PUT", _entry_url(api_url, entry), headers=get_api_headers(), json=body,
                          timeout=API_TIMEOUT).json()
    if as_json:
        emit_json(payload)
        return
    click.echo(_entry_line(payload))


@lockbox_group.command("allow")
@click.argument("entry")
@click.argument("server")
@click.option("--off", is_flag=True, help="Switch the use off instead of allowing it.")
@api_url_option()
def allow(entry: str, server: str, off: bool, api_url: str) -> None:
    """Let an MCP server use an entry in your current project, or switch that off."""
    payload = api_request("PUT", _use_url(api_url, entry, _consumer(server)), headers=get_api_headers(),
                          json={"on": not off}, timeout=API_TIMEOUT).json()
    use = payload.get("use") or {}
    switch = "on" if use.get("on") else "off"
    click.echo(f"{entry}: used by {use.get('consumer')} in {use.get('project_id')}: {switch}")


@lockbox_group.command("refresh")
@click.argument("service")
@api_url_option()
def refresh(service: str, api_url: str) -> None:
    """Renew a sign-in's tokens with its refresh token."""
    payload = api_request(
        "POST", _sign_in_url(api_url, service, "refresh"), headers=get_api_headers(), timeout=API_TIMEOUT
    ).json()
    expires = f", expires {payload['expires_at']}" if payload.get("expires_at") else ""
    click.echo(f"{service}: {payload.get('message', 'refreshed')}{expires}")


@lockbox_group.command("remove")
@click.argument("entry")
@click.option("--scope", type=click.Choice(["project", "organization"]), default=None,
              help="Which entry: your current project's own, or the one for every project. "
                   "Default: the one your project uses.")
@click.option("--yes", is_flag=True, help="Do not ask")
@api_url_option()
def remove(entry: str, scope: Optional[str], yes: bool, api_url: str) -> None:
    """Remove an entry. A sign-in is revoked at its provider when it can be."""
    if not yes:
        click.confirm(f"Remove your {entry!r} entry?", abort=True)
    params: Optional[Dict[str, str]] = {"scope": scope} if scope else None
    payload = api_request(
        "DELETE", _entry_url(api_url, entry), headers=get_api_headers(), params=params, timeout=API_TIMEOUT
    ).json()
    where = "every project" if payload.get("scope") == "organization" else "this project"
    click.echo(f"{payload.get('entry', entry)}: removed ({where})")


# ------------------------------------------------------------------ the organization's lockbox (its admins)


def _org_url(api_url: str) -> str:
    return f"{normalize_base_url(api_url)}/api/v1/lockbox/organization"


def _org_entry_url(api_url: str, entry: str) -> str:
    return f"{normalize_base_url(api_url)}/api/v1/lockbox/organization/entries/{quote(entry, safe='')}"


def _org_check_url(api_url: str, entry: str) -> str:
    return f"{normalize_base_url(api_url)}/api/v1/lockbox/organization/entries/{quote(entry, safe='')}/check"


def _org_use_url(api_url: str, entry: str, consumer: str) -> str:
    return (f"{normalize_base_url(api_url)}/api/v1/lockbox/organization/entries/{quote(entry, safe='')}"
            f"/uses/{quote(consumer, safe='')}")


def _org_share_url(api_url: str, entry: str) -> str:
    return f"{normalize_base_url(api_url)}/api/v1/lockbox/organization/entries/{quote(entry, safe='')}/shares"


def _org_params(tenant_id: Optional[str]) -> Optional[Dict[str, str]]:
    return {"tenant_id": tenant_id} if tenant_id else None


_TENANT_OPTION = click.option("--tenant-id", default=None, help="Organization (platform admins); default your own")


def _org_line(row: Dict[str, Any]) -> str:
    """One organization entry in words, its uses and shares under it. Never a value."""
    line = _entry_line({**row, "uses": []})
    for use in row.get("used_by") or []:
        acts = "as the organization" if use.get("acts_as") == "organization" else "for a shared service principal"
        line += f"\n  used by {use.get('consumer')} ({acts}): {'on' if use.get('on') else 'off'}"
    for share in row.get("shared_with") or []:
        bundle = f" ({share['bundle']})" if share.get("bundle") else " (no installed bundle declares it now)"
        line += f"\n  shared with {share.get('principal')}{bundle}"
    return line


@lockbox_group.group("org")
def org_group() -> None:
    """The organization's own entries, for its admins: bot or team accounts servers and service principals use."""


@org_group.command("list")
@_TENANT_OPTION
@json_option(help="Print the raw response")
@api_url_option()
def org_list(tenant_id: Optional[str], as_json: bool, api_url: str) -> None:
    """The organization's entries for your project, the servers whose key is their own, and what needs you."""
    found = api_request("GET", _org_url(api_url), headers=get_api_headers(), params=_org_params(tenant_id),
                        timeout=API_TIMEOUT).json()
    if as_json:
        emit_json(found)
        return
    rows = found.get("entries") or []
    if not rows:
        click.echo("The organization has no entries of its own yet.")
    for row in rows:
        click.echo(_org_line(row))
    for key in found.get("server_keys") or []:
        click.echo(f"{key.get('entry')}: the key of {key.get('title')}, used by {key.get('server_id')} alone")
    for need in found.get("needs_you") or []:
        if need.get("what") == "share":
            click.echo(f"needs you: {need.get('principal')} ({need.get('bundle') or 'no bundle'}) called "
                       f"{need.get('consumer')} for {need.get('entry')} in {need.get('project_id')}, and no entry is "
                       f"shared with it (motet lockbox org share {need.get('entry')} {need.get('principal')})")
        else:
            click.echo(f"needs you: {need.get('entry')} needs a new token ({need.get('reason')})")
    addable = [s.get("entry") for s in found.get("services") or []]
    if addable:
        click.echo(f"You can also add: {', '.join(str(a) for a in addable)} (motet lockbox org add <service>)")


@org_group.command("add")
@click.argument("entry")
@click.option("--this-project", is_flag=True, help="Make it your current project's own entry instead of one for "
                                                   "every project.")
@_TENANT_OPTION
@json_option(help="Print the raw response")
@api_url_option()
def org_add(entry: str, this_project: bool, tenant_id: Optional[str], as_json: bool, api_url: str) -> None:
    """Save a token as the organization's entry for a service. The token is read from standard input and checked
    with the service first; it is never shown again, to you included."""
    token = _read_token()
    if not token:
        raise CliError("No token on standard input", kind="input",
                       hint=f"Pipe it in: printf '%s' \"$TOKEN\" | motet lockbox org add {entry}")
    payload = api_request("PUT", _org_entry_url(api_url, entry), headers=get_api_headers(),
                          params=_org_params(tenant_id), json={"token": token, "every_project": not this_project},
                          timeout=API_TIMEOUT).json()
    if as_json:
        emit_json(payload)
        return
    click.echo(_org_line(payload))


@org_group.command("check")
@click.argument("entry")
@_TENANT_OPTION
@api_url_option()
def org_check(entry: str, tenant_id: Optional[str], api_url: str) -> None:
    """Ask the service whether the organization's token still works."""
    payload = api_request("POST", _org_check_url(api_url, entry), headers=get_api_headers(),
                          params=_org_params(tenant_id), timeout=API_TIMEOUT).json()
    account = f", as {payload['account']}" if payload.get("account") else ""
    detail = f" ({payload['detail']})" if payload.get("detail") else ""
    click.echo(f"{entry}: {payload.get('outcome')}{account}{detail}")


@org_group.command("use")
@click.argument("entry")
@click.argument("server")
@click.option("--off", is_flag=True, help="Switch the use off instead of allowing it.")
@_TENANT_OPTION
@api_url_option()
def org_use(entry: str, server: str, off: bool, tenant_id: Optional[str], api_url: str) -> None:
    """Let an installed MCP server use the organization's entry in your current project, or switch that off."""
    payload = api_request("PUT", _org_use_url(api_url, entry, _consumer(server)),
                          headers=get_api_headers(), params=_org_params(tenant_id), json={"on": not off},
                          timeout=API_TIMEOUT).json()
    click.echo(_org_line(payload))


@org_group.command("share")
@click.argument("entry")
@click.argument("principal")
@click.option("--stop", is_flag=True, help="Stop sharing instead.")
@_TENANT_OPTION
@api_url_option()
def org_share(entry: str, principal: str, stop: bool, tenant_id: Optional[str], api_url: str) -> None:
    """Let work that runs as a service principal (one an installed bundle declares under run_as) use the
    organization's entry in your current project, or stop it."""
    payload = api_request("PUT", _org_share_url(api_url, entry), headers=get_api_headers(),
                          params=_org_params(tenant_id), json={"principal": principal, "shared": not stop},
                          timeout=API_TIMEOUT).json()
    if not payload.get("shared"):
        click.echo(f"{entry}: no longer used as {principal}")
        return
    click.echo(f"{entry}: used as {principal} in this project, through each server switched on for it "
               f"(motet lockbox org use {entry} <server>)")


@org_group.command("remove")
@click.argument("entry")
@click.option("--scope", type=click.Choice(["project", "organization"]), default=None,
              help="Which entry: your current project's own, or the one for every project. "
                   "Default: the one your project uses.")
@click.option("--yes", is_flag=True, help="Do not ask")
@_TENANT_OPTION
@api_url_option()
def org_remove(entry: str, scope: Optional[str], yes: bool, tenant_id: Optional[str], api_url: str) -> None:
    """Remove the organization's entry. Servers that used it stop, and what it served is forgotten."""
    if not yes:
        click.confirm(f"Remove the organization's {entry!r} entry?", abort=True)
    params: Dict[str, str] = dict(_org_params(tenant_id) or {})
    if scope:
        params["scope"] = scope
    payload = api_request("DELETE", _org_entry_url(api_url, entry), headers=get_api_headers(),
                          params=params or None, timeout=API_TIMEOUT).json()
    where = "every project" if payload.get("scope") == "organization" else "this project"
    click.echo(f"{payload.get('entry', entry)}: removed ({where})")
