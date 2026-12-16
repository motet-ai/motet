"""
Motet - Traces CLI

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-08

Description:
    CLI commands for the stack's traces, over the API: list recent traces,
    show one trace's events, replay a trace (planned tool names against the
    steps that ran), and watch plan/step/end events live. The stack records
    traces when ``MOTET_TRACE_ENABLED`` is on.

Dependencies:
    - click: CLI framework
    - requests: the event stream
    - motet_sdk.cli._api / _auth: API requests and credentials
    - motet_sdk.cli._output: --json and the failure contract

Usage:
    motet traces list --limit 10 [--json]   # List recent traces
    motet traces show --trace-id <id>       # Show one trace as JSONL
    motet traces replay --trace-id <id>     # Planned tools against the steps that ran
    motet traces watch --duration 10        # Watch live plan/step/end events

Notes:
    - list: ``GET /api/v1/debug/traces.json``; show and replay:
      ``GET /api/v1/debug/traces/{trace_id}.json``; watch:
      ``GET /api/v1/events`` (SSE), filtered to the plan, step and end kinds
    - A trace that does not exist exits 1
"""

from __future__ import annotations

import json
import time
from typing import Any, Dict, List

import click

from ._api import api_request, api_url_option, normalize_base_url
from ._auth import get_api_headers
from ._output import CliError, emit_json, json_option

API_TIMEOUT_SECONDS = 30
WATCH_KINDS = ("plan", "step", "end")


@click.group("traces")
def traces_group() -> None:
    """Trace operations (API: /api/v1/debug/traces)."""
    pass


def _load_trace(api_url: str, trace_id: str) -> List[Dict[str, Any]]:
    response = api_request(
        "GET",
        f"{normalize_base_url(api_url)}/api/v1/debug/traces/{trace_id}.json",
        headers=get_api_headers(),
        timeout=API_TIMEOUT_SECONDS,
    )
    events = response.json()
    if not events:
        raise CliError(f"Trace {trace_id!r} not found", kind="not_found",
                       hint="motet traces list shows the recent ones.")
    return list(events)


@traces_group.command("list")
@click.option("--limit", type=int, default=10, help="Max traces to list")
@json_option()
@api_url_option()
def list_traces(limit: int, as_json: bool, api_url: str) -> None:
    """List recent traces."""
    response = api_request(
        "GET",
        f"{normalize_base_url(api_url)}/api/v1/debug/traces.json",
        headers=get_api_headers(),
        params={"limit": limit},
        timeout=API_TIMEOUT_SECONDS,
    )
    items = response.json()
    if as_json:
        emit_json(items)
        return
    if not items:
        click.echo("No traces found (the stack records them with MOTET_TRACE_ENABLED=true)")
        return
    for it in items:
        click.echo(f"{it['trace_id']}\t{int(it.get('bytes') or 0)}B\t{int(it.get('modified') or 0)}")


@traces_group.command("show")
@click.option("--trace-id", required=True, help="Trace ID to show")
@json_option()
@api_url_option()
def show_trace(trace_id: str, as_json: bool, api_url: str) -> None:
    """Show a specific trace (JSONL; --json prints one array)."""
    events = _load_trace(api_url, trace_id)
    if as_json:
        emit_json(events)
        return
    for ev in events:
        click.echo(json.dumps(ev, default=str))  # JSONL: one event per line


@traces_group.command("watch")
@click.option("--duration", type=float, default=10.0, help="Seconds to watch plan/step/end events")
@api_url_option()
def watch_events(duration: float, api_url: str) -> None:
    """Print plan/step/end events for a short duration (GET /api/v1/events)."""
    import requests

    end = time.monotonic() + duration
    try:
        response = api_request(
            "GET",
            f"{normalize_base_url(api_url)}/api/v1/events",
            headers=get_api_headers(),
            params={"event_kinds": ",".join(WATCH_KINDS)},
            stream=True,
            timeout=max(1, int(duration) + 5),
        )
        for line in response.iter_lines(decode_unicode=True):
            if time.monotonic() >= end:
                break
            if not line or not line.startswith("data:"):
                continue
            try:
                event = json.loads(line[len("data:"):].strip())
            except json.JSONDecodeError:
                continue
            if isinstance(event, dict) and event.get("kind") in WATCH_KINDS:
                click.echo(f"{event['kind']}: {event}")
    except requests.exceptions.ReadTimeout:
        return  # the watch window ended with no further events
    except KeyboardInterrupt:
        click.echo("\nStopped.")


@traces_group.command("replay")
@click.option("--trace-id", required=True, help="Trace ID to replay")
@json_option()
@api_url_option()
def replay_trace(trace_id: str, as_json: bool, api_url: str) -> None:
    """Replay a trace: prints planned tool names and verifies step sequence parity."""
    events = _load_trace(api_url, trace_id)
    plan = next((e for e in events if e.get("kind") == "plan"), None)
    planned = list(plan.get("names") or []) if plan else []
    actual = [e.get("name") for e in events if e.get("kind") == "step"]
    parity = bool(planned) and planned == actual
    if as_json:
        emit_json({"trace_id": trace_id, "planned": planned, "actual": actual, "parity": parity})
        return
    click.echo(f"planned: {planned}")
    click.echo(f"actual:  {actual}")
    click.echo("parity: OK" if parity else "parity: MISMATCH")


__all__ = ["traces_group"]
