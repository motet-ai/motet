"""
Motet - Workers CLI

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-23

Description:
    CLI for worker management — calls /api/v1/workers.
    Readiness, health, claim (blank pool → tenant), ensure-seat (wake or
    claim a tenant seat), terminate, start, stop, restart,
    terminate-unhealthy, termination-history, managers (the
    local-inference managers), skill-workspaces,
    one conversation's workspaces and their reset (the caller's own
    conversation), and the caller's own workspaces, kept beyond any one
    conversation (``own-workspace``: list, create, get, update, reset,
    delete, attach, detach), and keeping one of the caller's conversation's
    workspaces running while the organization sleeps (``keep-awake``:
    start, status, stop; list and end for the organization's admin).

Dependencies:
    - click: CLI framework
    - motet_sdk.cli._auth: get_api_headers
    - motet_sdk.cli._api: api_request, normalize_base_url
    - motet_sdk.cli._output: --json and the failure contract

Usage:
    motet workers readiness
    motet workers health
    motet workers managers
    motet workers skill-workspaces
    motet workers conversation-workspaces <conversation_id>
    motet workers reset-workspace <conversation_id> [--bundle-id B --skill-name S]
    motet workers keep-awake start <conversation_id> 4h [--bundle-id B --skill-name S]
    motet workers keep-awake status <conversation_id>
    motet workers keep-awake stop <conversation_id>
    motet workers keep-awake list [--tenant-id acme]          # the organization's admin
    motet workers keep-awake end <seat_id> [--tenant-id acme] # the organization's admin
    motet workers own-workspace create my-app [--size medium] [--retire-after-days 90] [--default]
    motet workers own-workspace attach <conversation_id> <workspace_id>
    motet workers claim <worker_id> <tenant_id>
    motet workers ensure-seat <tenant_id>
    motet workers terminate <worker_id> [--reason ...] [--method ...]
    motet workers start <worker_id>
    motet workers stop <worker_id>
    motet workers restart <worker_id>
    motet workers terminate-unhealthy
    motet workers termination-history
"""

from __future__ import annotations

from typing import Optional

import click

from ._api import api_request, api_url_option, normalize_base_url
from ._auth import get_api_headers
from ._output import emit_json, json_flag, json_option

API_TIMEOUT = 30


@click.group("workers")
def workers_group() -> None:
    """Manage workers (API: /api/v1/workers). Admin actions require motet-admin role."""
    pass


@workers_group.command("readiness")
@json_flag()
@api_url_option()
def readiness(api_url: str) -> None:
    """Worker readiness status (GET /api/v1/workers/readiness)."""
    base = normalize_base_url(api_url)
    r = api_request("GET", f"{base}/api/v1/workers/readiness", headers=get_api_headers(), timeout=API_TIMEOUT)
    emit_json(r.json())


@workers_group.command("health")
@json_flag()
@api_url_option()
def health(api_url: str) -> None:
    """Worker health status (GET /api/v1/workers/health)."""
    base = normalize_base_url(api_url)
    r = api_request("GET", f"{base}/api/v1/workers/health", headers=get_api_headers(), timeout=API_TIMEOUT)
    emit_json(r.json())


@workers_group.command("managers")
@json_flag()
@api_url_option()
def managers_status(api_url: str) -> None:
    """Local-inference managers and their health (GET /api/v1/workers/managers/status)."""
    base = normalize_base_url(api_url)
    r = api_request("GET", f"{base}/api/v1/workers/managers/status", headers=get_api_headers(), timeout=API_TIMEOUT)
    emit_json(r.json())


@workers_group.command("skill-workspaces")
@click.option("--tenant-id", default=None, help="Optional tenant_id filter")
@json_flag()
@api_url_option()
def skill_workspaces(tenant_id: Optional[str], api_url: str) -> None:
    """Skill workspaces (GET /api/v1/workspaces)."""
    base = normalize_base_url(api_url)
    params = {"tenant_id": tenant_id} if tenant_id else None
    r = api_request(
        "GET",
        f"{base}/api/v1/workspaces",
        headers=get_api_headers(),
        params=params,
        timeout=API_TIMEOUT,
    )
    emit_json(r.json())


@workers_group.command("conversation-workspaces")
@click.argument("conversation_id")
@json_flag()
@api_url_option()
def conversation_workspaces(conversation_id: str, api_url: str) -> None:
    """One of your conversations' workspaces (GET /api/v1/workspaces/conversations/{id})."""
    base = normalize_base_url(api_url)
    r = api_request("GET", f"{base}/api/v1/workspaces/conversations/{conversation_id}", headers=get_api_headers(),
                    timeout=API_TIMEOUT)
    emit_json(r.json())


@workers_group.command("reset-workspace")
@click.argument("conversation_id")
@click.option("--bundle-id", default="", help="The skill's bundle (with --skill-name); omit both for the conversation's own")
@click.option("--skill-name", default="", help="The skill whose workspace to reset")
@json_flag()
@api_url_option()
def reset_workspace(conversation_id: str, bundle_id: str, skill_name: str, api_url: str) -> None:
    """Discard one of your conversation's workspaces; artifacts stay (POST /api/v1/workspaces/conversations/{id}/reset)."""
    base = normalize_base_url(api_url)
    r = api_request("POST", f"{base}/api/v1/workspaces/conversations/{conversation_id}/reset",
                    headers=get_api_headers(), json={"bundle_id": bundle_id, "skill_name": skill_name},
                    timeout=180)
    emit_json(r.json())


@workers_group.group("keep-awake")
def keep_awake_group() -> None:
    """Keep one of your conversation's workspaces running while the rest of the organization sleeps
    (API: /api/v1/workspaces/conversations/{id}/keep-awake; an admin's list: /api/v1/workspaces/keep-awake)."""


def _keep_awake(api_url: str, conversation_id: str) -> str:
    return f"{normalize_base_url(api_url)}/api/v1/workspaces/conversations/{conversation_id}/keep-awake"


@keep_awake_group.command("start")
@click.argument("conversation_id")
@click.argument("choice", type=click.Choice(["1h", "4h", "8h", "until_finished"]))
@click.option("--bundle-id", default="", help="The skill's bundle (with --skill-name); omit both for the conversation's own")
@click.option("--skill-name", default="", help="The skill whose workspace to keep running")
@json_flag()
@api_url_option()
def keep_awake_start(conversation_id: str, choice: str, bundle_id: str, skill_name: str, api_url: str) -> None:
    """Keep a workspace running for CHOICE, held to the organization's cap; refused while no program runs in it."""
    emit_json(api_request("POST", _keep_awake(api_url, conversation_id), headers=get_api_headers(),
                          json={"bundle_id": bundle_id, "skill_name": skill_name, "choice": choice},
                          timeout=API_TIMEOUT).json())


@keep_awake_group.command("status")
@click.argument("conversation_id")
@json_flag()
@api_url_option()
def keep_awake_status(conversation_id: str, api_url: str) -> None:
    """Your conversation's workspaces kept running, and the organization's setting."""
    emit_json(api_request("GET", _keep_awake(api_url, conversation_id), headers=get_api_headers(),
                          timeout=API_TIMEOUT).json())


@keep_awake_group.command("stop")
@click.argument("conversation_id")
@click.option("--bundle-id", default="", help="The skill's bundle (with --skill-name); omit both for the conversation's own")
@click.option("--skill-name", default="", help="The skill whose workspace to stop keeping running")
@json_flag()
@api_url_option()
def keep_awake_stop(conversation_id: str, bundle_id: str, skill_name: str, api_url: str) -> None:
    """Stop keeping a workspace running; it pauses with its programs when the organization is next idle."""
    emit_json(api_request("DELETE", _keep_awake(api_url, conversation_id), headers=get_api_headers(),
                          params={"bundle_id": bundle_id, "skill_name": skill_name}, timeout=API_TIMEOUT).json())


@keep_awake_group.command("list")
@click.option("--tenant-id", default=None, help="The organization (a platform admin); your own when omitted")
@json_flag()
@api_url_option()
def keep_awake_list(tenant_id: Optional[str], api_url: str) -> None:
    """The organization's workspaces kept running (its tenant admin or a platform admin)."""
    emit_json(api_request("GET", f"{normalize_base_url(api_url)}/api/v1/workspaces/keep-awake",
                          headers=get_api_headers(), params={"tenant_id": tenant_id} if tenant_id else None,
                          timeout=API_TIMEOUT).json())


@keep_awake_group.command("end")
@click.argument("seat_id")
@click.option("--tenant-id", default=None, help="The organization (a platform admin); your own when omitted")
@json_flag()
@api_url_option()
def keep_awake_end(seat_id: str, tenant_id: Optional[str], api_url: str) -> None:
    """Stop a workspace one of the organization's people keeps running (its tenant admin or a platform admin)."""
    emit_json(api_request("DELETE", f"{normalize_base_url(api_url)}/api/v1/workspaces/keep-awake/{seat_id}",
                          headers=get_api_headers(), params={"tenant_id": tenant_id} if tenant_id else None,
                          timeout=API_TIMEOUT).json())


@workers_group.group("own-workspace")
def own_workspace_group() -> None:
    """Your own workspaces, kept beyond any one conversation (API: /api/v1/workspaces/own)."""


def _own(api_url: str, suffix: str = "") -> str:
    return f"{normalize_base_url(api_url)}/api/v1/workspaces/own{suffix}"


@own_workspace_group.command("list")
@json_flag()
@api_url_option()
def own_workspace_list(api_url: str) -> None:
    """Your own workspaces, with use, retire time and the conversations each is attached to."""
    emit_json(api_request("GET", _own(api_url), headers=get_api_headers(), timeout=API_TIMEOUT).json())


@own_workspace_group.command("create")
@click.argument("name")
@click.option("--size", "size_class", default="medium", type=click.Choice(["small", "medium", "large"]),
              help="Its size (memory, vCPUs and /scratch)")
@click.option("--retire-after-days", type=click.IntRange(min=1), default=None,
              help="Days kept unused before it is deleted (default 90)")
@click.option("--default", "as_default", is_flag=True, help="Attach it to your new conversations")
@json_flag()
@api_url_option()
def own_workspace_create(name: str, size_class: str, retire_after_days: Optional[int], as_default: bool,
                         api_url: str) -> None:
    """Make a workspace of your own; refused while the organization's workspace storage is full."""
    body = {"name": name, "size_class": size_class, "default": as_default}
    if retire_after_days is not None:
        body["retire_after_days"] = retire_after_days
    emit_json(api_request("POST", _own(api_url), headers=get_api_headers(), json=body, timeout=API_TIMEOUT).json())


@own_workspace_group.command("get")
@click.argument("workspace_id")
@json_flag()
@api_url_option()
def own_workspace_get(workspace_id: str, api_url: str) -> None:
    """One of your own workspaces."""
    emit_json(api_request("GET", _own(api_url, f"/{workspace_id}"), headers=get_api_headers(),
                          timeout=API_TIMEOUT).json())


@own_workspace_group.command("update")
@click.argument("workspace_id")
@click.option("--name", default=None, help="A new name")
@click.option("--retire-after-days", type=click.IntRange(min=1), default=None, help="Days kept unused")
@click.option("--default/--no-default", "as_default", default=None, help="Attach it to your new conversations")
@json_flag()
@api_url_option()
def own_workspace_update(workspace_id: str, name: Optional[str], retire_after_days: Optional[int],
                         as_default: Optional[bool], api_url: str) -> None:
    """Rename one, set its days kept unused, or make it your default."""
    body = {k: v for k, v in (("name", name), ("retire_after_days", retire_after_days), ("default", as_default))
            if v is not None}
    emit_json(api_request("PATCH", _own(api_url, f"/{workspace_id}"), headers=get_api_headers(), json=body,
                          timeout=API_TIMEOUT).json())


@own_workspace_group.command("reset")
@click.argument("workspace_id")
@json_flag()
@api_url_option()
def own_workspace_reset(workspace_id: str, api_url: str) -> None:
    """Empty one: its files, packages and programs go; it stays attached."""
    emit_json(api_request("POST", _own(api_url, f"/{workspace_id}/reset"), headers=get_api_headers(),
                          timeout=180).json())


@own_workspace_group.command("delete")
@click.argument("workspace_id")
@click.confirmation_option(prompt="Delete this workspace and its files, and detach it from every conversation?")
@json_flag()
@api_url_option()
def own_workspace_delete(workspace_id: str, api_url: str) -> None:
    """Delete one, files included; every conversation it is attached to goes back to its own."""
    emit_json(api_request("DELETE", _own(api_url, f"/{workspace_id}"), headers=get_api_headers(),
                          timeout=180).json())


def _attachment(api_url: str, conversation_id: str) -> str:
    return f"{normalize_base_url(api_url)}/api/v1/workspaces/conversations/{conversation_id}/attachment"


@own_workspace_group.command("attach")
@click.argument("conversation_id")
@click.argument("workspace_id")
@json_flag()
@api_url_option()
def own_workspace_attach(conversation_id: str, workspace_id: str, api_url: str) -> None:
    """Have one of your conversations run its agent's own code in one of your workspaces."""
    emit_json(api_request("PUT", _attachment(api_url, conversation_id), headers=get_api_headers(),
                          json={"workspace_id": workspace_id}, timeout=API_TIMEOUT).json())


@own_workspace_group.command("detach")
@click.argument("conversation_id")
@json_flag()
@api_url_option()
def own_workspace_detach(conversation_id: str, api_url: str) -> None:
    """The conversation works in its own workspace again; your workspace keeps its files."""
    emit_json(api_request("DELETE", _attachment(api_url, conversation_id), headers=get_api_headers(),
                          timeout=API_TIMEOUT).json())


@workers_group.command("image-stacks")
@json_option(help="Print the raw response")
@api_url_option()
def image_stacks(as_json: bool, api_url: str) -> None:
    """Image stacks a bundle's config/exec.yaml may name (GET /api/v1/exec/image-stacks)."""
    base = normalize_base_url(api_url)
    payload = api_request("GET", f"{base}/api/v1/exec/image-stacks", headers=get_api_headers(),
                          timeout=API_TIMEOUT).json()
    if as_json:
        emit_json(payload)
        return
    stacks = payload.get("stacks") or []
    for stack in stacks:
        kind = "builtin" if stack.get("builtin") else "custom"
        pinned = " pinned" if stack.get("is_pinned") else ""
        click.echo(f"{stack.get('name'):<24} {kind:<8}{pinned:<8} {stack.get('oci_image_ref')}  "
                   f"{stack.get('description', '')}")
    click.echo(f"{len(stacks)} stack(s)")


@workers_group.command("terminate")
@click.argument("worker_id")
@click.option("--reason", default="manual_request", help="Termination reason")
@click.option("--method", default="graceful_shutdown", type=click.Choice(["graceful_shutdown", "forced_kill", "docker_restart"]), help="Termination method")
@click.option("--timeout-seconds", default=60, type=int, help="Timeout for graceful shutdown")
@api_url_option()
def terminate_worker(
    worker_id: str,
    reason: str,
    method: str,
    timeout_seconds: int,
    api_url: str,
) -> None:
    """Terminate a worker (POST /api/v1/workers/{id}/terminate). Requires motet-admin."""
    base = normalize_base_url(api_url)
    r = api_request(
        "POST",
        f"{base}/api/v1/workers/{worker_id}/terminate",
        headers=get_api_headers(),
        json={"reason": reason, "method": method, "timeout_seconds": timeout_seconds},
        timeout=API_TIMEOUT,
    )
    emit_json(r.json())


@workers_group.command("claim")
@click.argument("worker_id")
@click.argument("tenant_id")
@click.option(
    "--timeout-seconds",
    default=300,
    type=int,
    show_default=True,
    help="Seconds to wait for the claim (discovery adoption and bundle load included)",
)
@api_url_option()
def claim_worker(worker_id: str, tenant_id: str, timeout_seconds: int, api_url: str) -> None:
    """Claim a blank checkout-pool worker for a tenant (POST /api/v1/workers/{id}/claim).

    One-way checkout: the worker re-registers with the tenant assignment and
    can never return to the blank pool. The tenant must have a provisioned
    compute domain (motet tenants domain provision). Requires motet-admin.
    """
    base = normalize_base_url(api_url)
    r = api_request(
        "POST",
        f"{base}/api/v1/workers/{worker_id}/claim",
        headers=get_api_headers(),
        json={"tenant_id": tenant_id, "timeout_seconds": timeout_seconds},
        timeout=timeout_seconds + 30,
    )
    emit_json(r.json())


@workers_group.command("ensure-seat")
@click.argument("tenant_id")
@click.option(
    "--worker-id",
    default=None,
    help="Seat id to wake or claim (Firecracker mints core_{uuid8} when omitted)",
)
@click.option(
    "--timeout-seconds",
    default=360,
    type=int,
    show_default=True,
    help="Seconds to wait for restore plus claim",
)
@api_url_option()
def ensure_seat(
    tenant_id: str,
    worker_id: Optional[str],
    timeout_seconds: int,
    api_url: str,
) -> None:
    """Wake or claim a tenant worker seat (POST /api/v1/workers/ensure-seat).

    Firecracker restores a tenant snapshot or a blank golden (then claims).
    Docker claims an already-running blank worker. Requires motet-admin.
    """
    base = normalize_base_url(api_url)
    body: dict = {
        "tenant_id": tenant_id,
        "timeout_seconds": timeout_seconds,
    }
    if worker_id:
        body["worker_id"] = worker_id
    r = api_request(
        "POST",
        f"{base}/api/v1/workers/ensure-seat",
        headers=get_api_headers(),
        json=body,
        timeout=timeout_seconds + 30,
    )
    emit_json(r.json())


@workers_group.command("start")
@click.argument("worker_id")
@api_url_option()
def start_worker(worker_id: str, api_url: str) -> None:
    """Start a worker (POST /api/v1/workers/{id}/start)."""
    base = normalize_base_url(api_url)
    r = api_request(
        "POST", f"{base}/api/v1/workers/{worker_id}/start", headers=get_api_headers(), timeout=API_TIMEOUT
    )
    emit_json(r.json())


@workers_group.command("stop")
@click.argument("worker_id")
@api_url_option()
def stop_worker(worker_id: str, api_url: str) -> None:
    """Stop a worker (POST /api/v1/workers/{id}/stop)."""
    base = normalize_base_url(api_url)
    r = api_request(
        "POST", f"{base}/api/v1/workers/{worker_id}/stop", headers=get_api_headers(), timeout=API_TIMEOUT
    )
    emit_json(r.json())


@workers_group.command("restart")
@click.argument("worker_id")
@api_url_option()
def restart_worker(worker_id: str, api_url: str) -> None:
    """Restart a worker (POST /api/v1/workers/{id}/restart)."""
    base = normalize_base_url(api_url)
    r = api_request(
        "POST", f"{base}/api/v1/workers/{worker_id}/restart", headers=get_api_headers(), timeout=API_TIMEOUT
    )
    emit_json(r.json())


@workers_group.command("terminate-unhealthy")
@click.confirmation_option(prompt="Terminate ALL unhealthy workers?")
@api_url_option()
def terminate_unhealthy(api_url: str) -> None:
    """Terminate all unhealthy workers (POST /api/v1/workers/terminate-unhealthy)."""
    base = normalize_base_url(api_url)
    r = api_request(
        "POST", f"{base}/api/v1/workers/terminate-unhealthy", headers=get_api_headers(), timeout=API_TIMEOUT
    )
    emit_json(r.json())


@workers_group.command("termination-history")
@json_flag()
@api_url_option()
def termination_history(api_url: str) -> None:
    """Worker termination history (GET /api/v1/workers/termination-history)."""
    base = normalize_base_url(api_url)
    r = api_request(
        "GET", f"{base}/api/v1/workers/termination-history", headers=get_api_headers(), timeout=API_TIMEOUT
    )
    emit_json(r.json())


__all__ = ["workers_group"]
