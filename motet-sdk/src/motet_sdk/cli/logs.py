"""
Motet - Logs CLI: what a tenant's seats printed

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    ``motet logs`` reads seat logs (``GET /api/v1/logs``): a hosted
    bundle's own output, MCP server stderr, workspace command output and the
    seats' lifecycle, oldest first. A user sees their own commands' lines, a
    tenant admin the tenant's, a platform admin any tenant's (``--tenant-id``)
    and the raw consoles (``--channel operator``). ``--follow`` prints the
    window from the store, then asks the seats' hosts for new lines every
    two seconds (``GET /api/v1/logs/live``), a few seconds behind the seats.

Dependencies:
    - click: CLI framework
    - motet_sdk.cli._api / _auth: requests with the saved token

Usage:
    motet logs --since 30m --source bundle
    motet logs --command 5f0c... --json
    motet logs --tenant-id acme --role mcp_server --follow

Notes:
    - ``--since`` / ``--until`` take ``30s``, ``15m``, ``2h``, ``1d`` (ago)
      or an ISO 8601 time; the default is the last hour.
    - The first live read reaches back ``LIVE_OVERLAP_SECONDS`` over what
      the store had not yet received; lines already printed are not
      printed twice. ``--follow --channel operator`` polls the store (the
      live read is the tenant channel only).
"""

from __future__ import annotations

import json
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional, Set, Tuple

import click

from ._api import api_request, api_url_option, normalize_base_url
from ._auth import get_api_headers
from ._output import json_option

API_TIMEOUT = 60
FOLLOW_SECONDS = 5.0
LIVE_SECONDS = 2.0
LIVE_OVERLAP_SECONDS = 120.0
_RELATIVE = re.compile(r"^(\d+(?:\.\d+)?)([smhd])$")
_UNIT = {"s": 1, "m": 60, "h": 3600, "d": 86400}


def parse_when(value: Optional[str], *, now: Optional[datetime] = None) -> Optional[str]:
    """``15m`` (ago) or an ISO time, as ISO 8601 UTC; None stays None."""
    if not value:
        return None
    moment = now or datetime.now(timezone.utc)
    relative = _RELATIVE.match(value.strip())
    if relative:
        return (moment - timedelta(seconds=float(relative.group(1)) * _UNIT[relative.group(2)])).isoformat()
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError as exc:
        raise click.BadParameter(f"{value!r}: use 30s, 15m, 2h, 1d or an ISO 8601 time") from exc
    return (parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)).isoformat()


def _format(line: Dict[str, Any]) -> str:
    clock = str(line.get("time") or "")[11:23]
    where = f"{line.get('seat') or '-'} {line.get('role') or '-'}"
    tag = f"{line.get('source')}/{line.get('stream')}"
    return f"{clock} {where:<34} {tag:<18} {line.get('line', '')}"


@click.command("logs")
@click.option("--since", help="Start: 30s, 15m, 2h, 1d ago, or an ISO time (default: an hour ago)")
@click.option("--until", "until_", help="End: same forms (default: now)")
@click.option("--tenant-id", help="Tenant (platform admins); default your own")
@click.option("--seat", "seat_id", help="Only this seat")
@click.option("--role", help="Only seats of this role (worker, mcp_server, workspace, bundle)")
@click.option("--source", help="Only this source (bundle, mcp, workspace, egress, runtime, host, platform)")
@click.option("--command", "command_id", help="Only lines written under this command id")
@click.option("--reason", help="An admin's reason (5 to 500 characters) to read another person's output of the "
                               "one --command, recorded in Audit")
@click.option("--channel", type=click.Choice(["tenant", "operator"]), default="tenant", show_default=True,
              help="operator: the seats' consoles, Motet's own lines (platform admins)")
@click.option("--limit", default=500, type=click.IntRange(1, 1000), show_default=True, help="Lines per request")
@click.option("--follow", "-f", is_flag=True, help="Keep printing new lines, a few seconds behind the seats")
@json_option(help="One JSON object per line")
@api_url_option()
def logs_command(since: Optional[str], until_: Optional[str], tenant_id: Optional[str], seat_id: Optional[str],
                 role: Optional[str], source: Optional[str], command_id: Optional[str], reason: Optional[str],
                 channel: str, limit: int, follow: bool, as_json: bool, api_url: str) -> None:
    """Read seat logs: bundle, MCP server and workspace output, seat lifecycle (GET /api/v1/logs).

    Output of a bundle, MCP server or workspace is the content of the person
    whose command it was: an admin reads other people's inside a case, or
    with --reason for the one --command; the rest is counted as withheld.
    """
    if reason and not command_id:
        raise click.UsageError("--reason reads one command's lines: name it with --command")
    base = normalize_base_url(api_url)
    params: Dict[str, Any] = {"channel": channel, "limit": limit}
    for name, value in (("tenant_id", tenant_id), ("seat_id", seat_id), ("role", role), ("source", source),
                        ("command_id", command_id), ("reason", reason)):
        if value:
            params[name] = value
    start = parse_when(since)
    end = None if follow else parse_when(until_)
    seen: Set[Tuple[float, str, str]] = set()
    last_t: Optional[float] = None

    def _echo(line: Dict[str, Any]) -> None:
        click.echo(json.dumps(line, ensure_ascii=False) if as_json else _format(line))

    if follow and channel == "tenant":
        _read_store(base, params, start, None, seen, _echo)
        _follow_live(base, params, seen, _echo)
        return
    while True:
        query = dict(params)
        if start:
            query["since"] = start
        if end:
            query["until"] = end
        cursor: Optional[str] = None
        while True:
            if cursor:
                query["cursor"] = cursor
            page = api_request("GET", f"{base}/api/v1/logs", headers=get_api_headers(), params=dict(query),
                               timeout=API_TIMEOUT).json()
            for line in page.get("lines") or []:
                key = (float(line.get("t") or 0), str(line.get("seat") or ""), str(line.get("line") or ""))
                if key in seen:
                    continue
                seen.add(key)
                last_t = key[0] if last_t is None else max(last_t, key[0])
                _echo(line)
            _warn_withheld(page, as_json)
            if page.get("truncated") and not as_json:
                click.echo("(the window held more than one read scans: narrow it with --since/--until or --seat)",
                           err=True)
            cursor = page.get("next_cursor")
            if not cursor:
                break
        if not follow:
            return
        time.sleep(FOLLOW_SECONDS)
        if last_t is not None:
            start = datetime.fromtimestamp(last_t, tz=timezone.utc).isoformat()
            seen = {k for k in seen if k[0] >= last_t}


def _warn_withheld(page: Dict[str, Any], as_json: bool) -> None:
    """Say how many of other people's output lines were held back, and what opens them."""
    withheld = int(page.get("withheld") or 0)
    if not withheld or as_json:
        return
    if page.get("withheld_why") == "admin_access_off":
        hint = "this organization's admin data access is off"
    else:
        hint = "open a case covering the person, or pass --command with --reason"
    click.echo(f"({withheld} lines of other people's commands held back: {hint})", err=True)


def _key(line: Dict[str, Any]) -> Tuple[float, str, str]:
    return float(line.get("t") or 0), str(line.get("seat") or ""), str(line.get("line") or "")


def _read_store(base: str, params: Dict[str, Any], start: Optional[str], end: Optional[str],
                seen: Set[Tuple[float, str, str]], echo: Any) -> None:
    """Every page of the window from the store, printing lines not seen yet."""
    query = dict(params)
    if start:
        query["since"] = start
    if end:
        query["until"] = end
    while True:
        page = api_request("GET", f"{base}/api/v1/logs", headers=get_api_headers(), params=dict(query),
                           timeout=API_TIMEOUT).json()
        for line in page.get("lines") or []:
            if _key(line) not in seen:
                seen.add(_key(line))
                echo(line)
        _warn_withheld(page, False)
        if not page.get("next_cursor"):
            return
        query["cursor"] = page["next_cursor"]


def _follow_live(base: str, params: Dict[str, Any], seen: Set[Tuple[float, str, str]], echo: Any,
                 *, polls: Optional[int] = None) -> None:
    """Poll the seats' hosts for new lines until interrupted (``polls`` bounds it in tests)."""
    query = {name: params[name] for name in ("tenant_id", "seat_id", "role", "source", "command_id", "reason")
             if name in params}
    query["limit"] = 2000
    after = time.time() - LIVE_OVERLAP_SECONDS
    warned: Set[str] = set()
    done = 0
    while polls is None or done < polls:
        page = api_request("GET", f"{base}/api/v1/logs/live", headers=get_api_headers(),
                           params={**query, "after": after}, timeout=API_TIMEOUT).json()
        for line in page.get("lines") or []:
            if seen and _key(line) in seen:
                continue  # already printed from the store
            echo(line)
        seen.clear()  # only the first live read overlaps the store: the host stamped everything later after it
        after = float(page.get("last_t") or after)
        if page.get("skipped"):
            click.echo(f"({page['skipped']} lines came faster than the follow reads and were left out)", err=True)
        for host in page.get("unreachable_hosts") or []:
            if host not in warned:
                warned.add(host)
                click.echo(f"(host {host} did not answer; its seats' lines reach the store within a minute)", err=True)
        done += 1
        if polls is None or done < polls:
            time.sleep(LIVE_SECONDS)


__all__ = ["logs_command", "parse_when"]
