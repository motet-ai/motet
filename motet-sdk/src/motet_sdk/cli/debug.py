"""
Motet - Debug CLI

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-08

Description:
    CLI for the debug API (/api/v1/debug), which only a developer stack in
    debug mode serves: one command's decrypted data and result, routing
    statistics, traces. Tasks and their flow are ``motet audit tasks``
    and ``motet audit task``, on every stack.

Dependencies:
    - click: CLI framework
    - motet_sdk.cli._auth: get_api_headers
    - motet_sdk.cli._api: api_request, api_url_option, normalize_base_url
    - motet_sdk.cli._output: --json and the failure contract

Usage:
    motet debug command <command_id>
    motet debug routing-stats [--days 7]
    motet debug traces list [--limit 20] [--q QUERY]
    motet debug trace get <trace_id>
"""

from __future__ import annotations

from typing import Any, Optional

import click

from ._api import api_request, api_url_option, normalize_base_url
from ._auth import get_api_headers
from ._output import emit_json, json_flag

API_TIMEOUT = 30


@click.group("debug")
def debug_group() -> None:
    """Debug API on a developer stack: a command's data and result, routing, traces."""
    pass


@debug_group.command("command")
@click.argument("command_id")
@json_flag()
@api_url_option()
def command_get(command_id: str, api_url: str) -> None:
    """Get full command data for a command ID (GET /api/v1/debug/commands/{id})."""
    base = normalize_base_url(api_url)
    r = api_request(
        "GET",
        f"{base}/api/v1/debug/commands/{command_id}",
        headers=get_api_headers(),
        timeout=API_TIMEOUT,
    )
    emit_json(r.json())


@debug_group.command("routing-stats")
@click.option("--days", type=int, default=7, show_default=True, help="Window in days (1-30)")
@json_flag()
@api_url_option()
def routing_stats(days: int, api_url: str) -> None:
    """Routing analysis decisions over a window (GET /api/v1/debug/routing/stats)."""
    base = normalize_base_url(api_url)
    r = api_request("GET", f"{base}/api/v1/debug/routing/stats", headers=get_api_headers(), params={"days": days},
                    timeout=API_TIMEOUT)
    emit_json(r.json())


@debug_group.group("traces")
def traces_sub() -> None:
    """List or get traces (debug API JSON)."""
    pass


@traces_sub.command("list")
@click.option("--limit", type=int, default=20, help="Max traces (default: 20)")
@click.option("--q", "query", default=None, help="Filter by trace_id search")
@json_flag()
@api_url_option()
def traces_list(limit: int, query: Optional[str], api_url: str) -> None:
    """List recent traces (GET /api/v1/debug/traces.json)."""
    base = normalize_base_url(api_url)
    params: dict[str, Any] = {"limit": limit}
    if query:
        params["q"] = query
    r = api_request(
        "GET",
        f"{base}/api/v1/debug/traces.json",
        headers=get_api_headers(),
        params=params,
        timeout=API_TIMEOUT,
    )
    emit_json(r.json())


@debug_group.command("trace")
@click.argument("trace_id")
@json_flag()
@api_url_option()
def trace_get(trace_id: str, api_url: str) -> None:
    """Get a trace by ID as JSON (GET /api/v1/debug/traces/{trace_id}.json)."""
    base = normalize_base_url(api_url)
    r = api_request(
        "GET",
        f"{base}/api/v1/debug/traces/{trace_id}.json",
        headers=get_api_headers(),
        timeout=API_TIMEOUT,
    )
    emit_json(r.json())


__all__ = ["debug_group"]
