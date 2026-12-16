"""
Motet SDK - Live Tasks CLI

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-08

Description:
    CLI for tasks — calls /api/v1/tasks. List in-flight tasks, get a live
    summary, request sticky cancel + push wake for a task tree, watch a
    task's stream to its last frame (``task_end``; a turn's ``end``), or read
    a finished task's result.

Dependencies:
    - click: CLI framework
    - motet_sdk.cli._api: api_request, normalize_base_url
    - motet_sdk.cli._auth: get_api_headers
    - motet_sdk.cli._output: --json and the failure contract

Usage:
    motet tasks live [--conversation-id ...] [--include-cancelled]
    motet tasks get <task_id>
    motet tasks cancel <task_id> [--reason ...]
    motet tasks watch <task_id> [--after <entry id>]
    motet tasks result <task_id>
"""

from __future__ import annotations

from typing import Any, Dict, Optional

import click

from ._api import api_request, api_url_option, normalize_base_url
from ._auth import get_api_headers
from ._output import emit_json, json_flag, json_option, print_sse_frames

API_TIMEOUT = 60


@click.group("tasks")
def tasks_group() -> None:
    """Live orchestration tasks (API: /api/v1/tasks)."""
    pass


def _list_live(
    *,
    conversation_id: Optional[str],
    include_cancelled: bool,
    api_url: str,
    as_json: bool,
) -> None:
    base = normalize_base_url(api_url)
    params: Dict[str, Any] = {}
    if conversation_id:
        params["conversation_id"] = conversation_id
    if include_cancelled:
        params["include_cancelled"] = True
    r = api_request(
        "GET",
        f"{base}/api/v1/tasks/live",
        headers=get_api_headers(),
        params=params or None,
        timeout=API_TIMEOUT,
    )
    data = r.json()
    if as_json:
        emit_json(data)
        return
    tasks = data.get("tasks") or []
    click.echo(f"count={data.get('count', len(tasks))}")
    for task in tasks:
        if not isinstance(task, dict):
            click.echo(f"  {task}")
            continue
        tid = task.get("task_id") or "?"
        status = task.get("status") or ""
        ctype = task.get("command_type") or ""
        conv = task.get("conversation_id") or ""
        click.echo(
            f"  {tid}  status={status}  command_type={ctype}  conversation_id={conv}"
        )


@tasks_group.command("live")
@click.option("--conversation-id", default=None, help="Optional conversation filter.")
@click.option(
    "--include-cancelled",
    is_flag=True,
    help="Include live-index rows marked cancelled (TTL linger).",
)
@json_option(help="Print the full JSON response instead of a summary table")
@api_url_option()
def list_live_tasks(
    conversation_id: Optional[str],
    include_cancelled: bool,
    as_json: bool,
    api_url: str,
) -> None:
    """List in-flight tasks (GET /api/v1/tasks/live)."""
    _list_live(
        conversation_id=conversation_id,
        include_cancelled=include_cancelled,
        api_url=api_url,
        as_json=as_json,
    )


@tasks_group.command("get")
@click.argument("task_id")
@json_flag()
@api_url_option()
def get_task(task_id: str, api_url: str) -> None:
    """Get a live task summary (GET /api/v1/tasks/{task_id})."""
    base = normalize_base_url(api_url)
    r = api_request(
        "GET",
        f"{base}/api/v1/tasks/{task_id}",
        headers=get_api_headers(),
        timeout=API_TIMEOUT,
    )
    emit_json(r.json())


@tasks_group.command("cancel")
@click.argument("task_id")
@click.option("--reason", default=None, help="Optional operator reason.")
@api_url_option()
def cancel_task(task_id: str, reason: Optional[str], api_url: str) -> None:
    """Cancel a live task (POST /api/v1/tasks/{task_id}/cancel)."""
    base = normalize_base_url(api_url)
    payload: Dict[str, Any] = {}
    if reason:
        payload["reason"] = reason
    r = api_request(
        "POST",
        f"{base}/api/v1/tasks/{task_id}/cancel",
        headers=get_api_headers(),
        json=payload,
        timeout=API_TIMEOUT,
    )
    emit_json(r.json())


@tasks_group.command("watch")
@click.argument("task_id")
@click.option("--after", "after", default=None, help="Resume after this stream entry id (SSE Last-Event-ID).")
@api_url_option()
def watch_task(task_id: str, after: Optional[str], api_url: str) -> None:
    """Print a task's frames as they arrive, until its last (GET /api/v1/tasks/{task_id}/events)."""
    base = normalize_base_url(api_url)
    headers = {**get_api_headers(), "Accept": "text/event-stream"}
    if after:
        headers["Last-Event-ID"] = after
    try:
        r = api_request("GET", f"{base}/api/v1/tasks/{task_id}/events", headers=headers, stream=True,
                        timeout=API_TIMEOUT)
        print_sse_frames(r)
    except KeyboardInterrupt:
        click.echo("\nStopped (the task runs on).")


@tasks_group.command("result")
@click.argument("task_id")
@json_flag()
@api_url_option()
def task_result(task_id: str, api_url: str) -> None:
    """A finished task's full result, or the error it ended with (GET /api/v1/tasks/{task_id}/result)."""
    base = normalize_base_url(api_url)
    r = api_request("GET", f"{base}/api/v1/tasks/{task_id}/result", headers=get_api_headers(), timeout=API_TIMEOUT)
    emit_json(r.json())


__all__ = ["tasks_group"]
