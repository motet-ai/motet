"""
Motet - Audit CLI: the command audit record

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-08

Description:
    ``motet audit`` reads the command audit record (``/api/v1/audit``):
    one row per command with who it ran for, where, when and how it
    ended, newest first and paged with an opaque cursor. ``list`` filters
    by principal, command type, status, conversation, task and time;
    ``principals`` finds the people a page can be filtered by; ``tasks``
    lists recent tasks one row each (``--started-by`` keeps the tasks one
    command type started) and ``task`` prints one task's commands in order
    with what each acted on (tool, workflow, model, loop round). A user
    sees their own commands, a tenant admin their tenant, and a platform
    admin any tenant with ``--tenant-id`` (every tenant without it).

Dependencies:
    - click: CLI framework
    - motet_sdk.cli._api / _auth: requests with the saved token
    - motet_sdk.cli._output: --json and the failure contract

Usage:
    motet audit list [--status failed] [--since 2026-10-18T00:00:00Z] [--limit 50]
    motet audit list --principal-id user-1 --command-type core.agent_turn --json
    motet audit list --cursor <next_cursor from the previous page>
    motet audit principals [acme] [--limit 20]
    motet audit tasks [--since 2026-10-24T00:00:00Z] [--principal-id user-1] [--started-by core.agent_turn]
    motet audit task <task_id> [--json]

Notes:
    - Payloads, results, prompts and credentials are never in the record;
      a row says what ran, for whom, where, and how it ended.
    - The last line of ``list`` prints the cursor for the next page when
      there is one; pass it back with ``--cursor``.
    - A 503 means the API process has no audit read database.
"""

from __future__ import annotations

from typing import Any, Dict, Optional

import click

from ._api import api_request, api_url_option, normalize_base_url
from ._auth import get_api_headers
from ._output import emit_json, json_option

API_TIMEOUT = 60


def _url(api_url: str, suffix: str = "") -> str:
    return f"{normalize_base_url(api_url)}/api/v1/audit{suffix}"


def _who(row: Dict[str, Any], people: Dict[str, Any]) -> str:
    principal_id = row.get("principal_id") or "-"
    label = people.get(principal_id) or {}
    name = label.get("display_name") or label.get("email")
    return f"{principal_id} ({name})" if name else principal_id


def _line(row: Dict[str, Any], people: Dict[str, Any]) -> str:
    duration = row.get("duration_ms")
    took = f"{duration} ms" if duration is not None else "-"
    error = f" {row.get('error_class')}" if row.get("error_class") else ""
    return (
        f"{row.get('created_at')}  {row.get('status', '?'):<10} {row.get('command_type') or '?':<40} "
        f"{_who(row, people)}  {row.get('command_id')}  {took}  {row.get('worker_id') or '-'}{error}"
    )


@click.group("audit")
def audit_group() -> None:
    """Audit: the command audit record (your commands; a tenant's for its admin; any tenant for the platform)."""


@audit_group.command("list")
@click.option("--principal-id", default=None, help="Only this principal's commands (admins)")
@click.option("--command-type", default=None, help="Only this command type, e.g. core.agent_turn")
@click.option("--status", default=None, help="dispatched, started, suspended, completed, failed or cancelled")
@click.option("--conversation-id", default=None, help="Only this conversation")
@click.option("--task-id", default=None, help="Only this task")
@click.option("--since", default=None, help="Created at or after (ISO 8601)")
@click.option("--until", default=None, help="Created before (ISO 8601)")
@click.option("--limit", default=50, type=click.IntRange(1, 200), show_default=True, help="Rows per page")
@click.option("--cursor", default=None, help="next_cursor printed by the previous page")
@click.option("--tenant-id", default=None, help="Tenant (platform admins); default your own, none for every tenant")
@json_option(help="Print the raw page")
@api_url_option()
def list_audit(
    principal_id: Optional[str],
    command_type: Optional[str],
    status: Optional[str],
    conversation_id: Optional[str],
    task_id: Optional[str],
    since: Optional[str],
    until: Optional[str],
    limit: int,
    cursor: Optional[str],
    tenant_id: Optional[str],
    as_json: bool,
    api_url: str,
) -> None:
    """List audit rows, newest first."""
    params: Dict[str, Any] = {"limit": limit}
    for key, value in (
        ("principal_id", principal_id),
        ("command_type", command_type),
        ("status", status),
        ("conversation_id", conversation_id),
        ("task_id", task_id),
        ("since", since),
        ("until", until),
        ("cursor", cursor),
        ("tenant_id", tenant_id),
    ):
        if value:
            params[key] = value
    payload = api_request("GET", _url(api_url), headers=get_api_headers(), params=params, timeout=API_TIMEOUT).json()
    if as_json:
        emit_json(payload)
        return
    rows = payload.get("events") or []
    people = payload.get("principals") or {}
    scope = payload.get("tenant_id") or "every tenant"
    if not rows:
        click.echo(f"No audit rows in {scope}.")
        return
    for row in rows:
        click.echo(_line(row, people))
    click.echo(f"{len(rows)} row(s) in {scope}")
    if payload.get("next_cursor"):
        click.echo(f"Next page: --cursor {payload['next_cursor']}")


@audit_group.command("principals")
@click.argument("q", required=False)
@click.option("--limit", default=20, type=click.IntRange(1, 100), show_default=True, help="People to return")
@click.option("--tenant-id", default=None, help="Tenant (platform admins); default your own, none for every tenant")
@json_option(help="Print the raw response")
@api_url_option()
def list_principals(q: Optional[str], limit: int, tenant_id: Optional[str], as_json: bool, api_url: str) -> None:
    """Find people to filter the record by: part of a name or email, or a principal id."""
    params: Dict[str, Any] = {"limit": limit}
    if q:
        params["q"] = q
    if tenant_id:
        params["tenant_id"] = tenant_id
    payload = api_request(
        "GET", _url(api_url, "/principals"), headers=get_api_headers(), params=params, timeout=API_TIMEOUT
    ).json()
    if as_json:
        emit_json(payload)
        return
    people = payload.get("principals") or []
    if not people:
        click.echo("No matching people.")
        return
    for person in people:
        click.echo(
            f"{person.get('principal_id'):<40} {person.get('display_name') or '-':<30} " f"{person.get('email') or '-'}"
        )
    click.echo(f"{len(people)} person(s)")


def _subject(row: Dict[str, Any]) -> str:
    subject = row.get("tool_name") or row.get("workflow_id") or row.get("model_name") or ""
    loop = f" (loop {row['loop_iteration']})" if row.get("loop_iteration") else ""
    return f"{subject}{loop}"


@audit_group.command("tasks")
@click.option("--principal-id", default=None, help="Only this principal's tasks (admins)")
@click.option("--conversation-id", default=None, help="Only this conversation's tasks")
@click.option("--started-by", default=None, help="Only tasks started by this command type, e.g. core.agent_turn")
@click.option("--since", default=None, help="Started at or after (ISO 8601); default 24 hours ago")
@click.option("--until", default=None, help="Started before (ISO 8601)")
@click.option("--limit", default=100, type=click.IntRange(1, 200), show_default=True, help="Tasks to return")
@click.option("--tenant-id", default=None, help="Tenant (platform admins); default your own, none for every tenant")
@json_option(help="Print the raw response")
@api_url_option()
def list_tasks(principal_id: Optional[str], conversation_id: Optional[str], started_by: Optional[str],
               since: Optional[str], until: Optional[str], limit: int, tenant_id: Optional[str], as_json: bool,
               api_url: str) -> None:
    """List recent tasks, newest first: what started each, its status, its command and failure counts."""
    params: Dict[str, Any] = {"limit": limit}
    for key, value in (("principal_id", principal_id), ("conversation_id", conversation_id),
                       ("root_command_type", started_by), ("since", since), ("until", until),
                       ("tenant_id", tenant_id)):
        if value:
            params[key] = value
    payload = api_request("GET", _url(api_url, "/tasks"), headers=get_api_headers(), params=params,
                          timeout=API_TIMEOUT).json()
    if as_json:
        emit_json(payload)
        return
    tasks = payload.get("tasks") or []
    people = payload.get("principals") or {}
    if not tasks:
        click.echo("No tasks in the window.")
        return
    for task in tasks:
        failed = f"  {task['failed_count']} failed" if task.get("failed_count") else ""
        click.echo(f"{task.get('started_at')}  {task.get('status', '?'):<10} {task.get('root_command_type') or '?':<28} "
                   f"{_who(task, people)}  {task.get('task_id')}  {task.get('command_count')} command(s){failed}")
    click.echo(f"{len(tasks)} task(s) since {payload.get('since')}")


@audit_group.command("content")
@click.argument("command_id")
@click.option("--reason", default=None, help="An admin's reason to read another person's command (5-500 characters)")
@click.option("--tenant-id", default=None, help="Tenant (platform admins); default your own")
@api_url_option()
def show_content(command_id: str, reason: Optional[str], tenant_id: Optional[str], api_url: str) -> None:
    """One command's inputs and result (JSON): yours, or another person's inside a case or with --reason."""
    params: Dict[str, str] = {}
    if reason:
        params["reason"] = reason
    if tenant_id:
        params["tenant_id"] = tenant_id
    payload = api_request("GET", _url(api_url, f"/commands/{command_id}/content"), headers=get_api_headers(),
                          params=params or None, timeout=API_TIMEOUT).json()
    emit_json(payload)


@audit_group.command("task")
@click.argument("task_id")
@click.option("--tenant-id", default=None, help="Tenant (platform admins); default your own, none for every tenant")
@json_option(help="Print the raw response (commands, graph and summary)")
@api_url_option()
def show_task(task_id: str, tenant_id: Optional[str], as_json: bool, api_url: str) -> None:
    """One task's commands in order, with what each acted on; metadata only."""
    params = {"tenant_id": tenant_id} if tenant_id else None
    payload = api_request("GET", _url(api_url, f"/tasks/{task_id}"), headers=get_api_headers(), params=params,
                          timeout=API_TIMEOUT).json()
    if as_json:
        emit_json(payload)
        return
    people = payload.get("principals") or {}
    for row in payload.get("commands") or []:
        click.echo(f"{_line(row, people)}  {_subject(row)}".rstrip())
    summary = payload.get("summary") or {}
    took = summary.get("total_duration_ms")
    click.echo(f"{summary.get('total_commands', 0)} command(s)" + (f", {took} ms" if took is not None else "")
               + (" (more than shown)" if payload.get("truncated") else ""))
