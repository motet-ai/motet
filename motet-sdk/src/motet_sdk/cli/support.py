"""
Motet - Support CLI: send part of a conversation to your organization's admins

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-08

Description:
    ``motet support`` is Send to support (``/api/v1/support``) from a
    terminal. A person previews a conversation's turns, sends a turn, the
    turns up to it or the whole conversation (with the files those turns
    used that they name) and a message, lists their own requests and
    withdraws one. The organization's own admins list the queue, show a
    request (the first to show it picks it up, and only they read it
    after; each read is recorded in Audit) and close one.

Dependencies:
    - click: CLI framework
    - motet_sdk.cli._api / _auth: requests with the saved token
    - motet_sdk.cli._output: --json and the failure contract

Usage:
    motet support preview <conversation_id>
    motet support send <conversation_id> --turn <turn_at> [--scope upto] [--file <id>] -m "March is missing"
    motet support ls [--mine]
    motet support show <request_id>
    motet support withdraw <request_id>
    motet support close <request_id>

Notes:
    - A request ends after 30 days unless withdrawn or closed earlier.
    - Platform staff are refused the admin commands (403): requests go to
      the organization's own admins.
"""

from __future__ import annotations

from typing import Any, Dict, Optional, Tuple

import click

from ._api import api_request, api_url_option, normalize_base_url
from ._auth import get_api_headers
from ._output import emit_json, json_option

API_TIMEOUT = 60


def _url(api_url: str, suffix: str = "") -> str:
    return f"{normalize_base_url(api_url)}/api/v1/support{suffix}"


def _line(request: Dict[str, Any]) -> str:
    if not request.get("open"):
        state = "ended"
    elif request.get("holder_id"):
        state = f"held by {request['holder_id']}" + (" (you)" if request.get("yours") else "")
    else:
        state = "waiting"
    files = f", {request.get('file_count')} files" if request.get("file_count") else ""
    return (f"{request.get('request_id')}  {(request.get('created_at') or '')[:16]}  from {request.get('person_id')}  "
            f"{request.get('turn_count')} turns{files}  {state}  {request.get('message') or ''}")


@click.group("support")
def support_group() -> None:
    """Send to support: share turns of a conversation with your organization's admins, and their queue."""


@support_group.command("preview")
@click.argument("conversation_id")
@json_option(help="Print the raw response")
@api_url_option()
def preview(conversation_id: str, as_json: bool, api_url: str) -> None:
    """List a conversation's turns and the files each used (nothing is shared)."""
    payload = api_request("GET", _url(api_url, "/preview"), headers=get_api_headers(),
                          params={"conversation_id": conversation_id}, timeout=API_TIMEOUT).json()
    if as_json:
        emit_json(payload)
        return
    for turn in payload.get("turns") or []:
        files = ", ".join(f"{f['artifact_id']} ({f.get('name') or '?'})" for f in turn.get("files") or [])
        click.echo(f"{turn['turn_at']}  {turn.get('question') or ''}")
        if files:
            click.echo(f"    files: {files}")


@support_group.command("send")
@click.argument("conversation_id")
@click.option("--turn", "turn_at", default="", help="The turn's id (from preview); not needed for --scope all")
@click.option("--scope", type=click.Choice(["turn", "upto", "all"]), default="turn", show_default=True,
              help="This turn, the turns up to it, or the whole conversation")
@click.option("--file", "file_ids", multiple=True, help="A file those turns used to share too (repeat for several)")
@click.option("-m", "--message", default="", help="What you need help with")
@json_option(help="Print the raw response")
@api_url_option()
def send(conversation_id: str, turn_at: str, scope: str, file_ids: Tuple[str, ...], message: str, as_json: bool,
         api_url: str) -> None:
    """Share turns of your conversation with your organization's admins."""
    if scope != "all" and not turn_at:
        raise click.UsageError("--turn is needed unless --scope all")
    payload = api_request("POST", _url(api_url, "/requests"), headers=get_api_headers(), timeout=API_TIMEOUT,
                          json={"conversation_id": conversation_id, "turn_at": turn_at, "scope": scope,
                                "file_ids": list(file_ids), "message": message}).json()
    if as_json:
        emit_json(payload)
        return
    click.echo(f"Sent {_line(payload)}")


@support_group.command("ls")
@click.option("--mine", is_flag=True, help="Only the requests you sent")
@json_option(help="Print the raw response")
@api_url_option()
def list_requests(mine: bool, as_json: bool, api_url: str) -> None:
    """List open requests and those ended in the last 30 days (the queue, organization admins)."""
    params: Optional[Dict[str, str]] = {"mine": "true"} if mine else None
    payload = api_request("GET", _url(api_url, "/requests"), headers=get_api_headers(), params=params,
                          timeout=API_TIMEOUT).json()
    if as_json:
        emit_json(payload)
        return
    requests = payload.get("requests") or []
    if not requests:
        click.echo("No support requests.")
    for request in requests:
        click.echo(_line(request))


@support_group.command("show")
@click.argument("request_id")
@json_option(help="Print the raw response")
@api_url_option()
def show(request_id: str, as_json: bool, api_url: str) -> None:
    """Read a request (organization admins): the first to show it picks it up; each read is recorded."""
    payload = api_request("GET", _url(api_url, f"/requests/{request_id}"), headers=get_api_headers(),
                          timeout=API_TIMEOUT).json()
    if as_json:
        emit_json(payload)
        return
    click.echo(_line(payload.get("request") or {}))
    for turn in payload.get("turns") or []:
        for item in turn:
            if str(item.get("content") or "").strip():
                click.echo(f"  [{item.get('role')}] {item.get('content')}")
    for f in payload.get("files") or []:
        click.echo(f"  file {f['artifact_id']}  {f.get('file') if f.get('available') else '(deleted since)'}")
    if payload.get("missing_turns"):
        click.echo(f"{payload['missing_turns']} shared turns are no longer in the conversation.")


@support_group.command("withdraw")
@click.argument("request_id")
@api_url_option()
def withdraw(request_id: str, api_url: str) -> None:
    """Withdraw a request you sent; nobody reads it after."""
    payload = api_request("POST", _url(api_url, f"/requests/{request_id}/withdraw"), headers=get_api_headers(),
                          timeout=API_TIMEOUT).json()
    click.echo(f"Withdrew {_line(payload)}")


@support_group.command("close")
@click.argument("request_id")
@api_url_option()
def close(request_id: str, api_url: str) -> None:
    """Close a request now (organization admins)."""
    payload = api_request("POST", _url(api_url, f"/requests/{request_id}/close"), headers=get_api_headers(),
                          timeout=API_TIMEOUT).json()
    click.echo(f"Closed {_line(payload)}")
