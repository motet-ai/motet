"""
Motet - Workspaces API

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-16


Description:
    Workspaces for the operator and for the person. A workspace is a seat
    with ``/scratch`` on its own volume: one per conversation (the
    conversation workspace), one per conversation and skill (a skill
    workspace), one per call (a fresh workspace), or a person's own
    workspace, kept beyond any one conversation and attached by them to
    the conversations they choose, on either substrate (a microVM restored
    with its volume on a Firecracker host; a container from the exec image
    with a named volume on a Docker host).

    Endpoints:
    - GET /api/v1/workspaces
        The seat registry's workspace records, running and released (hibernated or stopped),
        with the retirement TTL, per-row ``idle_seconds`` so the dashboard
        can age rows, the disk use the workspace last reported
        (``used_bytes`` of ``limit_bytes``), its ``last_call_at`` and when
        the idle pass discards it (``retires_at``).
    - GET /api/v1/workspaces/conversations/{conversation_id}
        The kept workspaces of one of the caller's conversations: its own
        and each skill's, with the same use, last call and retire time,
        the managed processes running at the last call, and the
        conversation workspace's open previews.
    - POST /api/v1/workspaces/conversations/{conversation_id}/reset
        Discard one of them, seat and volume (Chat Explorer's reset); the
        next call starts with an empty ``/scratch``. Artifacts stay.
    - GET / POST / DELETE /api/v1/workspaces/conversations/{conversation_id}/keep-awake
        Which of the caller's conversation's workspaces are kept running
        while the rest of the organization sleeps; keep one running for a
        choice (1h, 4h, 8h, until it finishes, each held to the
        organization's cap) or a number of seconds within the cap; stop
        it. The conversation's owner only; each start and stop writes an
        Audit row first. The read also says how each of its workspaces'
        last keep-awake ended (``ended``), which the chat shows the person
        in one line on their return.
    - GET /api/v1/workspaces/keep-awake, DELETE /api/v1/workspaces/keep-awake/{seat_id}
        The organization's admin: its workspaces kept running (with the
        names of the people who keep them), and stop one.
    - PUT / DELETE /api/v1/workspaces/conversations/{conversation_id}/attachment
        Attach one of the caller's own workspaces to one of their
        conversations, or detach it.
    - GET / POST /api/v1/workspaces/own
        The caller's own workspaces (state, use, retire time, attached
        conversations); make one, refused while the organization's
        workspaces use all of its storage.
    - GET / PATCH / DELETE /api/v1/workspaces/own/{workspace_id}, POST …/reset
        Read, rename, set the days kept unused or the default, delete
        (detached everywhere, seat and volume discarded), or reset one.

    Authentication:
    JWT or service account. The list is an admin's: a tenant admin sees
    its own tenant, a platform admin may omit ``tenant_id`` to list every
    tenant, and a member is 403. The
    conversation routes answer only for the caller's own conversation,
    and the own-workspace routes only for the caller's own workspace (404
    otherwise; admins have no standing). Link secrets are never surfaced.

Dependencies:
    - ....core.distributed.seats.registry: the ``workspace``-role records
    - ....core.distributed.tenant_idle: ``workspace_retire_ttl_seconds`` and ``workspace_retires_at``
    - ....core.distributed.seats.workspace_usage: each workspace's last reported disk use and call
    - ..shared.ownership: the conversation is the caller's
    - ....core.previews.store: the conversation's open previews
    - ....core.execution.workspace_seat_client: ``reset_workspace``, the one discard a reset (and a delete) takes
    - ....core.distributed.seats.own_workspaces: the people's own workspace records and attachments
    - ....core.distributed.seats.tenant: ``require_workspace_storage``, the storage check at create
    - ..shared.auth: the principal, tenant admins and all-tenant scope
    - ....core.distributed.seats.keep_awake: a workspace kept running, its record and the organization's setting

Usage:
    curl -H "Authorization: Bearer $TOKEN" \
        "http://localhost:8000/api/v1/workspaces?tenant_id=acme"
    curl -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
        -d '{"bundle_id": "", "skill_name": ""}' \
        "http://localhost:8000/api/v1/workspaces/conversations/c1/reset"
    curl -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
        -d '{"name": "my-app"}' "http://localhost:8000/api/v1/workspaces/own"
    curl -X PUT -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
        -d '{"workspace_id": "ws_3f9a0c1d2e4b5a69"}' \
        "http://localhost:8000/api/v1/workspaces/conversations/c1/attachment"

Notes:
    - The response is a ``JSONResponse`` of ``WorkspacesResponse`` so its
      ``status: success`` envelope matches ``/api/v1/workers/managers/status``
      (the ops UI parses them alike).
    - ``tenants`` counts the unfiltered set for a platform admin; anyone
      else sees only their own tenant's count.
    - ``endpoint`` is the link's ``host:port`` only while the seat is
      running; rows sort by ``last_active_at`` descending.
    - A reset of a workspace that has no seat is a success: there is
      nothing to discard.
    - Deleting an own workspace removes its record first, so no call makes
      its seat again; a discard that fails is retried by the idle pass.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Dict, List, Optional, Tuple, Union

import structlog
from fastapi import APIRouter, Body, Depends, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from ..shared.auth import get_authenticated_principal, is_platform_admin, require_tenant_admin
from ..shared.models import PrincipalLabel
from ..shared.ownership import own_conversation
from ....core.types import Principal

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/api/v1/workspaces", tags=["workspaces"])


class WorkspaceEntry(BaseModel):
    """One workspace seat as exposed to the ops UI."""

    tenant_id: str = Field(..., description="Owning tenant", json_schema_extra={"example": "acme"})
    conversation_id: str = Field(..., description="Conversation identity; defines the workspace's lifetime")
    bundle_id: str = Field(..., description="The skill's bundle for a skill workspace; empty for a conversation or fresh one")
    skill_name: str = Field(..., description="The skill for a skill workspace; empty for a conversation or fresh one")
    workspace_id: str = Field("", description="The person's own workspace this seat is; empty for any other",
                              json_schema_extra={"example": "ws_3f9a0c1d2e4b5a69"})
    image_stack: str = Field(..., description="Platform image stack id", json_schema_extra={"example": "python-minimal"})
    accounts: List[str] = Field(
        default_factory=list,
        description=(
            "The Lockbox entries its code was given at its last call, by name: the workspace's proxy adds that "
            "person's credential to requests for each one's service. A conversation workspace's network is open "
            "to the internet through that proxy; a skill workspace's is what its skill's policy allows. Empty for "
            "a workspace that acts as no one"
        ),
        json_schema_extra={"example": ["github"]},
    )

    seat_id: str = Field(..., description="The workspace seat's id in the seat registry", json_schema_extra={"example": "workspace_72e83b45c66f"})
    state: str = Field(..., description="Registry state: running, hibernated (its memory and volume kept, restored on the next call), stopped (its volume kept, started again on the next call) or starting")
    image: str = Field(..., description="The bundle exec image the workspace runs, when the backend records it; empty for a stopped Firecracker workspace, whose next start takes its stack's or bundle's current image")
    volume_id: str = Field(..., description="The persistent volume that follows the workspace", json_schema_extra={"example": "ws-acme-72e83b45c66f"})
    size_class: str = Field("", description="The size class it runs in (memory, vCPUs and /scratch): small, medium or large",
                            json_schema_extra={"example": "medium"})
    snapshot_id: str = Field(..., description="The version it started from, or the warm version it wakes from while hibernated; empty when it is stopped (it wakes from the stack's golden with its volume, or on Docker by its kept container)")
    endpoint: Optional[str] = Field(None, description="Where the owning worker reaches the link (host:port); None while released")
    host_id: str = Field("", description="The seat host that holds its volume", json_schema_extra={"example": "fc-host-1"})
    held_bytes: Optional[int] = Field(
        None, description="Bytes its volume takes on its host's disk, as the host last reported; None where the host does not say",
        json_schema_extra={"example": 812646400})
    owner: Optional[str] = Field(None, description="The worker seat that last ensured this workspace")

    created_at: float = Field(..., description="Unix epoch seconds the workspace was first ensured")
    last_active_at: float = Field(..., description="Unix epoch seconds of the last ensure, wake or release")
    idle_seconds: float = Field(..., description="Server-computed seconds since last_active_at")
    used_bytes: Optional[int] = Field(
        None, description="Bytes /scratch used at the workspace's last call; None before its first",
        json_schema_extra={"example": 734003200})
    limit_bytes: Optional[int] = Field(
        None, description="Bytes /scratch holds (its volume's size), as reported at the last call; None before its first",
        json_schema_extra={"example": 5368709120})
    last_call_at: Optional[float] = Field(
        None, description="Unix epoch seconds of the workspace's last request (a command, a file or a process call)",
        json_schema_extra={"example": 1793059200.0})
    retires_at: Optional[float] = Field(
        None, description=("Unix epoch seconds the idle pass discards the workspace, volume included, if nothing uses "
                           "it; None while it runs (it parks when idle, and its time starts then)"),
        json_schema_extra={"example": 1793664000.0})


class WorkspacesConfig(BaseModel):
    """The workspace settings the panel header shows."""

    retire_ttl_seconds: int = Field(
        ...,
        description="MOTET_WORKSPACE_RETIRE_TTL_S: a released (hibernated or stopped) workspace older than this is forgotten with its volume",
        json_schema_extra={"example": 604800},
    )


class TenantStorage(BaseModel):
    """A tenant's workspace storage: what its kept workspaces use and what they may."""

    used_bytes: int = Field(..., description="Bytes its kept workspaces use, by their last reports",
                            json_schema_extra={"example": 3221225472})
    storage_bytes: int = Field(..., description="Bytes they may use: its plan, or its admin's lower limit",
                               json_schema_extra={"example": 21474836480})


class HostVolumes(BaseModel):
    """The workspace volumes one seat host holds."""

    volumes: int = Field(..., description="Volumes on the host", json_schema_extra={"example": 14})
    held_bytes: int = Field(..., description="Bytes they take on its disk", json_schema_extra={"example": 6442450944})


class WorkspacesResponse(BaseModel):
    """Response shape for GET /api/v1/workspaces."""

    status: str = Field("success", description="``success`` on a normal read")
    config: WorkspacesConfig = Field(..., description="The workspace settings")
    tenants: Dict[str, int] = Field(
        default_factory=dict,
        description=(
            "Per-tenant cardinality (``tenant_id`` to workspace count) over the unfiltered set, "
            "so the panel header shows totals regardless of the table's scope"
        ),
    )
    workspaces: List[WorkspaceEntry] = Field(
        default_factory=list,
        description="Workspaces sorted by ``last_active_at`` descending; only one tenant's when ``tenant_id`` is set",
    )
    storage: Dict[str, TenantStorage] = Field(
        default_factory=dict,
        description="Per tenant shown: the bytes its kept workspaces use (their last reports) against its workspace storage",
    )
    hosts: Dict[str, HostVolumes] = Field(
        default_factory=dict,
        description="Per seat host (platform admins only): the workspace volumes it holds and the bytes they take there",
    )
    timestamp: float = Field(default_factory=time.time, description="Server-side time of this snapshot")


def _read_config() -> WorkspacesConfig:
    from ....core.distributed.tenant_idle import workspace_retire_ttl_seconds

    return WorkspacesConfig(
        retire_ttl_seconds=int(workspace_retire_ttl_seconds()),
    )


def _tenant_usage(tenant_id: str) -> Dict[str, Any]:
    """The tenant's workspace usage reports by seat id; none when they cannot be read (the list still answers)."""
    from ....core.distributed.seats.workspace_usage import read_usage

    try:
        return dict(read_usage(tenant_id))
    except Exception as exc:  # the list still answers; its use columns are empty
        logger.warning("workspace_usage_unreadable", tenant_id=tenant_id, error=str(exc))
        return {}


def _usage_by_tenant(records: List[Any]) -> Dict[str, Dict[str, Any]]:
    """Each tenant's workspace usage reports by seat id; a tenant whose reports cannot be read shows none."""
    return {tid: _tenant_usage(tid) for tid in sorted({r.tenant_id for r in records if r.tenant_id})}


def _usage_columns(
    record: Any, usage: Dict[str, Dict[str, Any]], *, ttl: int, now: float, own: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """A record's ``used_bytes``, ``limit_bytes``, ``last_call_at`` and ``retires_at``, for both lists.

    A person's own workspace retires by its own record (``own``: its
    tenant's records by id), not by the seat's TTL.
    """
    from ....core.distributed.seats.roles import own_workspace_id
    from ....core.distributed.tenant_idle import workspace_retires_at

    report = usage.get(record.tenant_id, {}).get(record.seat_id)
    retires = workspace_retires_at(record, ttl=ttl, now=now)
    ws = (own or {}).get(own_workspace_id(record))
    if ws is not None:
        retires = ws.retires_at(report.at if report else None)
    return {
        "used_bytes": report.used_bytes if report else None, "limit_bytes": report.total_bytes if report else None,
        "last_call_at": report.at if report else None, "retires_at": retires,
    }


def _own_by_tenant(records: List[Any]) -> Dict[str, Dict[str, Any]]:
    """The people's own workspace records of each tenant that has a seat of one; none where they cannot be read."""
    from ....core.distributed.seats.own_workspaces import all_workspaces
    from ....core.distributed.seats.roles import own_workspace_id

    found: Dict[str, Dict[str, Any]] = {}
    for tid in sorted({r.tenant_id for r in records if own_workspace_id(r)}):
        try:
            found[tid] = all_workspaces(tid)
        except Exception as exc:  # the list still answers; those rows show no retire time
            logger.warning("own_workspaces_unreadable", tenant_id=tid, error=str(exc))
    return found


def _host_volume_bytes(registry: Any, host_ids: List[str]) -> Dict[str, Dict[str, int]]:
    """Each host's volume id to the bytes it takes there, from the host's last observation; a host that says none is left out."""
    found: Dict[str, Dict[str, int]] = {}
    for host_id in host_ids:
        volumes = (registry.host_observation(host_id) or {}).get("volume_bytes")
        if isinstance(volumes, dict):
            found[host_id] = {str(k): int(v) for k, v in volumes.items()}
    return found


def _workspace_entries(*, now: float) -> Tuple[List[WorkspaceEntry], Dict[str, Dict[str, int]]]:
    """Every workspace seat, running or released, as a list entry; and each host's volume bytes."""
    from ....core.distributed.seats.registry import get_seat_registry
    from ....core.distributed.seats.tenant import record_accounts
    from ....core.distributed.tenant_idle import workspace_retire_ttl_seconds

    entries: List[WorkspaceEntry] = []
    registry = get_seat_registry()
    records = registry.list(role="workspace")
    usage = _usage_by_tenant(records)
    own = _own_by_tenant(records)
    held = _host_volume_bytes(registry, sorted({h.host_id for h in registry.list_hosts()}))
    ttl = workspace_retire_ttl_seconds()
    for record in records:
        fields = record.fields or {}
        link = record.link or {}
        last = record.updated_at or record.created_at
        entries.append(
            WorkspaceEntry(
                tenant_id=record.tenant_id,
                conversation_id=fields.get("conversation_id", ""),
                bundle_id=fields.get("bundle_id", ""),
                skill_name=fields.get("skill_name", ""),
                workspace_id=fields.get("workspace_id", ""),
                image_stack=fields.get("image_stack", record.service_id),
                accounts=record_accounts(fields),
                seat_id=record.seat_id,
                state=record.state,
                image=fields.get("image") or fields.get("bundle_disk") or "",
                volume_id=fields.get("volume_id", ""),
                size_class=fields.get("size_class", ""),
                snapshot_id=record.snapshot_id or "",
                endpoint=f"{link.get('host')}:{link.get('port')}" if link.get("host") and record.state == "running" else None,
                owner=record.owner or None,
                host_id=record.host_id or "",
                held_bytes=held.get(record.host_id, {}).get(str(fields.get("volume_id") or "")),
                created_at=record.created_at,
                last_active_at=last,
                idle_seconds=max(0.0, now - last),
                **_usage_columns(record, usage, ttl=ttl, now=now, own=own.get(record.tenant_id)),
            )
        )
    return entries, held


def _tenant_storage(entries: List[WorkspaceEntry]) -> Dict[str, TenantStorage]:
    """Each listed tenant's kept workspaces' use against its workspace storage."""
    from ....core.tenancy.tenant_domains import effective_workspace_storage_bytes, get_tenant_domain

    used: Dict[str, int] = {}
    for entry in entries:  # a fresh workspace has no report, so it adds nothing
        used[entry.tenant_id] = used.get(entry.tenant_id, 0) + (entry.used_bytes or 0)
    return {tid: TenantStorage(used_bytes=n, storage_bytes=effective_workspace_storage_bytes(get_tenant_domain(tid)))
            for tid, n in sorted(used.items())}


@router.get(
    "",
    response_model=WorkspacesResponse,
    summary="List workspaces",
    responses={
        200: {"description": "The organization's workspace seats, with the workspace settings"},
        401: {"description": "Not authenticated"},
        403: {"description": "Not the tenant's admin"},
        500: {"description": "The seat registry could not answer"},
    },
)
async def list_workspaces(
    tenant_id: Optional[str] = Query(
        None,
        description=(
            "Optional tenant filter. When provided, only that tenant's workspaces are returned; "
            "the ``tenants`` map stays unfiltered so the panel header shows the global distribution"
        ),
    ),
    principal: Principal = Depends(get_authenticated_principal),
) -> JSONResponse:
    """Return the current set of workspace seats.

    Needs ``tenant-admin`` of the tenant: the rows are every person's. A
    platform admin sees every tenant, or the one it names; a tenant admin
    its own. A person's own are under ``/own`` and ``/conversations/{id}``.
    """
    authorized = None if is_platform_admin(principal) and not tenant_id else require_tenant_admin(principal, tenant_id)
    try:
        now = time.time()
        entries, held = _workspace_entries(now=now)

        tenants: Dict[str, int] = {}
        for entry in entries:
            tenants[entry.tenant_id] = tenants.get(entry.tenant_id, 0) + 1

        if authorized is not None:
            entries = [e for e in entries if e.tenant_id == authorized]
            if not is_platform_admin(principal):
                tenants = {authorized: tenants.get(authorized, 0)}

        entries.sort(key=lambda e: e.last_active_at, reverse=True)
        hosts = ({hid: HostVolumes(volumes=len(v), held_bytes=sum(v.values())) for hid, v in held.items()}
                 if is_platform_admin(principal) else {})
        payload = WorkspacesResponse(status="success", config=_read_config(), tenants=tenants, workspaces=entries,
                                     storage=_tenant_storage(entries), hosts=hosts, timestamp=now)
        # JSONResponse so the ``status: success`` envelope matches the
        # ``/workers/managers/status`` neighbour exactly (the ops UI parses them alike).
        return JSONResponse(payload.model_dump())
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("Failed to list workspaces", error=str(exc), exc_info=True)
        raise HTTPException(status_code=500, detail=f"Failed to list workspaces: {exc}")


# --- one conversation's workspaces (the person's) ---


class WorkspacePreview(BaseModel):
    """An open preview of a server in the conversation's workspace."""

    id: str = Field(..., description="The preview's id", json_schema_extra={"example": "ab12cd34ef56gh78"})
    process: str = Field(..., description="The managed process it shows", json_schema_extra={"example": "web"})
    port: int = Field(..., description="The port it shows", json_schema_extra={"example": 5173})
    live: bool = Field(..., description="The workspace is dialed to the preview relay (false while it is released)",
                       json_schema_extra={"example": True})


class ConversationWorkspace(BaseModel):
    """One kept workspace of a conversation: its own, or a skill's."""

    kind: str = Field(..., description="'conversation' (the agent's own code) or 'skill' (one skill's commands)",
                      json_schema_extra={"example": "conversation"})
    bundle_id: str = Field("", description="The skill's bundle; empty for the conversation workspace",
                           json_schema_extra={"example": "skills-demo"})
    skill_name: str = Field("", description="The skill; empty for the conversation workspace",
                            json_schema_extra={"example": "basic-script-skill"})
    state: str = Field(..., description="running, hibernated (memory and volume kept), stopped (volume kept; both woken by the next call) or starting",
                       json_schema_extra={"example": "hibernated"})
    last_active_at: float = Field(..., description="Unix epoch seconds of the last ensure, wake or release",
                                  json_schema_extra={"example": 1793059200.0})
    used_bytes: Optional[int] = Field(None, description="Bytes /scratch used at its last call; None before its first",
                                      json_schema_extra={"example": 734003200})
    limit_bytes: Optional[int] = Field(None, description="Bytes /scratch holds; None before its first call",
                                       json_schema_extra={"example": 5368709120})
    last_call_at: Optional[float] = Field(None, description="Unix epoch seconds of its last request",
                                          json_schema_extra={"example": 1793059200.0})
    retires_at: Optional[float] = Field(
        None, description=("Unix epoch seconds it is deleted, files included, if nothing uses it; None while it runs "
                           "(it parks when idle, and its time starts then)"),
        json_schema_extra={"example": 1793664000.0})
    running: List[str] = Field(default_factory=list, description="Its managed processes running at its last call",
                               json_schema_extra={"example": ["web"]})
    previews: List[WorkspacePreview] = Field(
        default_factory=list, description="Its open previews (the conversation's own workspace only)")
    kept_awake_until: Optional[float] = Field(
        None, description=("Unix epoch seconds its person keeps it running until while the rest of the organization "
                           "sleeps; None when it is not kept running"),
        json_schema_extra={"example": 1793088000.0})
    kept_awake_choice: Optional[str] = Field(
        None, description="How long it was kept running for: 1h, 4h, 8h, until_finished, or a number of seconds",
        json_schema_extra={"example": "4h"})


class KeepAwakeSetting(BaseModel):
    """Whether the organization lets its people keep a workspace running, and for how long at most."""

    allowed: bool = Field(..., description="Whether a workspace may be kept running", json_schema_extra={"example": True})
    cap_seconds: int = Field(..., description="The longest one keep-awake lasts, in seconds",
                             json_schema_extra={"example": 28800})
    choices: Dict[str, int] = Field(
        default_factory=dict,
        description="Each choice to keep a workspace running for, to the seconds it lasts once held to the cap",
        json_schema_extra={"example": {"1h": 3600, "4h": 14400, "8h": 28800, "until_finished": 28800}})


class ConversationWorkspacesResponse(BaseModel):
    """The kept workspaces of one of the caller's conversations."""

    conversation_id: str = Field(..., description="The conversation", json_schema_extra={"example": "c1"})
    workspaces: List[ConversationWorkspace] = Field(
        default_factory=list, description="Its workspaces, the conversation's own first, then each skill's by name")
    attached_workspace_id: Optional[str] = Field(
        None, description=("The person's own workspace attached to it, where its agent's own code runs instead of the "
                           "conversation's workspace (GET /api/v1/workspaces/own lists it); None for none"),
        json_schema_extra={"example": "ws_3f9a0c1d2e4b5a69"})
    keep_awake: Optional[KeepAwakeSetting] = Field(
        None, description="Whether and how long its workspaces may be kept running; None when it cannot be read")


class WorkspaceResetRequest(BaseModel):
    """Which of the conversation's workspaces to reset: its own (both empty) or one skill's."""

    bundle_id: str = Field("", description="The skill's bundle; empty for the conversation workspace",
                           json_schema_extra={"example": "skills-demo"})
    skill_name: str = Field("", description="The skill; empty for the conversation workspace",
                            json_schema_extra={"example": "basic-script-skill"})


class WorkspaceResetResponse(BaseModel):
    """The workspace that was reset."""

    conversation_id: str = Field(..., description="The conversation", json_schema_extra={"example": "c1"})
    kind: str = Field(..., description="'conversation' or 'skill'", json_schema_extra={"example": "conversation"})
    bundle_id: str = Field("", description="The skill's bundle, for a skill workspace", json_schema_extra={"example": ""})
    skill_name: str = Field("", description="The skill, for a skill workspace", json_schema_extra={"example": ""})
    reset: bool = Field(default=True, description="Its seat and volume were discarded (or it had none); artifacts are kept",
                        json_schema_extra={"example": True})


def _open_previews(tenant_id: str, conversation_id: str) -> List[WorkspacePreview]:
    """The conversation workspace's open previews; none when the store cannot be read (the list still answers)."""
    from ....core.previews.store import PreviewStore

    try:
        records = PreviewStore().for_conversation(tenant_id, conversation_id)
    except Exception as exc:
        logger.warning("conversation_previews_unreadable", conversation_id=conversation_id, error=str(exc))
        return []
    return [WorkspacePreview(id=r.id, process=r.process, port=r.port, live=r.live) for r in records if r.is_open]


def _conversation_workspaces(tenant_id: str, conversation_id: str) -> List[ConversationWorkspace]:
    from ....core.distributed.seats.registry import get_seat_registry
    from ....core.distributed.seats.roles import is_fresh_workspace
    from ....core.distributed.tenant_idle import workspace_retire_ttl_seconds

    now, ttl = time.time(), workspace_retire_ttl_seconds()
    records = [r for r in get_seat_registry().list(role="workspace")
               if r.tenant_id == tenant_id and (r.fields or {}).get("conversation_id") == conversation_id
               and not is_fresh_workspace(r)]
    usage = _usage_by_tenant(records)
    kept = _kept_awake(tenant_id, records, now=now)
    found: List[ConversationWorkspace] = []
    for record in records:
        fields = record.fields or {}
        skill = str(fields.get("skill_name") or "")
        report = usage.get(record.tenant_id, {}).get(record.seat_id)
        found.append(ConversationWorkspace(
            kind="skill" if skill else "conversation", bundle_id=str(fields.get("bundle_id") or ""), skill_name=skill,
            state=record.state, last_active_at=record.updated_at or record.created_at,
            **_usage_columns(record, usage, ttl=ttl, now=now),
            running=list(report.running) if report else [],
            previews=[] if skill else _open_previews(tenant_id, conversation_id),
            **_kept_columns(tenant_id, record.seat_id, kept),
        ))
    found.sort(key=lambda w: (w.kind != "conversation", w.skill_name))
    return found


def _kept_awake(tenant_id: str, records: List[Any], *, now: float) -> Dict[str, Any]:
    """The keep-awakes in force among these workspaces, by seat id; none when they cannot be read (the list answers)."""
    from ....core.distributed.seats import keep_awake
    from ....core.distributed.seats.registry import get_seat_registry

    if not records or not get_seat_registry().kept_awake_until([r.seat_id for r in records], now=now):
        return {}
    try:
        return {kept.seat_id: kept for kept in keep_awake.list_active(tenant_id, now=now)}
    except Exception as exc:
        logger.warning("keep_awake_unreadable", tenant_id=tenant_id, error=str(exc), error_type=type(exc).__name__)
        return {}


def _kept_columns(tenant_id: str, seat_id: str, kept: Dict[str, Any]) -> Dict[str, Any]:
    found = kept.get(seat_id)
    return {"kept_awake_until": found.ends_at, "kept_awake_choice": found.choice} if found else {}


def _keep_awake_setting(tenant_id: str) -> Optional[KeepAwakeSetting]:
    """The organization's keep-awake setting; None when its record cannot be read."""
    from ....core.distributed.seats import keep_awake
    from ....core.tenancy.tenant_domains import get_tenant_domain

    try:
        domain = get_tenant_domain(tenant_id)
        cap = keep_awake.cap_seconds(tenant_id, domain)
        return KeepAwakeSetting(allowed=keep_awake.allowed(tenant_id, domain), cap_seconds=cap,
                                choices={choice: cap if secs is None else min(secs, cap)
                                         for choice, secs in keep_awake.CHOICES.items()})
    except Exception as exc:
        logger.warning("keep_awake_setting_unreadable", tenant_id=tenant_id, error=str(exc))
        return None


_CONVERSATION_ERRORS: Dict[Union[int, str], Dict[str, Any]] = {
    401: {"description": "Not authenticated"},
    404: {"description": "The conversation is not the caller's"},
}


@router.get(
    "/conversations/{conversation_id}",
    response_model=ConversationWorkspacesResponse,
    summary="List a conversation's workspaces",
    description=(
        "The kept workspaces of one of the caller's conversations: the conversation's own, where the agent runs its "
        "code, and one per skill it used, each with the disk it used at its last call out of its limit, when it is "
        "deleted if unused, its running managed processes and (the conversation's own) its open previews. A "
        "workspace made for a single call is not listed."
    ),
    responses={200: {"description": "The conversation's workspaces"}, **_CONVERSATION_ERRORS,
               500: {"description": "The seat registry could not answer"}},
)
async def list_conversation_workspaces(
    conversation_id: str, principal: Principal = Depends(get_authenticated_principal),
) -> ConversationWorkspacesResponse:
    """List the workspaces of one of the authenticated person's conversations."""
    from ....core.distributed.seats.own_workspaces import attached_id

    _project, tenant_id, _pid = await own_conversation(principal, conversation_id)
    try:
        workspaces = await asyncio.to_thread(_conversation_workspaces, tenant_id, conversation_id)
        attached = await asyncio.to_thread(attached_id, tenant_id, conversation_id)
    except Exception as exc:
        logger.error("conversation_workspaces_unreadable", conversation_id=conversation_id, error=str(exc),
                     exc_info=True)
        raise HTTPException(status_code=500, detail=f"The workspaces could not be listed: {exc}")
    return ConversationWorkspacesResponse(conversation_id=conversation_id, workspaces=workspaces,
                                          attached_workspace_id=attached or None,
                                          keep_awake=await asyncio.to_thread(_keep_awake_setting, tenant_id))


@router.post(
    "/conversations/{conversation_id}/reset",
    response_model=WorkspaceResetResponse,
    summary="Reset a conversation's workspace",
    description=(
        "Discard one of the caller's conversation's workspaces, its own (bundle_id and skill_name empty) or one "
        "skill's: every file under /scratch, installed packages and running processes go, and the next call starts "
        "empty. Artifacts are kept. A workspace with nothing to discard is reset already."
    ),
    responses={200: {"description": "The workspace was reset"}, **_CONVERSATION_ERRORS,
               400: {"description": "A skill workspace needs both bundle_id and skill_name"},
               502: {"description": "The platform could not discard the workspace"}},
)
async def reset_conversation_workspace(
    conversation_id: str, body: WorkspaceResetRequest = Body(...),
    principal: Principal = Depends(get_authenticated_principal),
) -> WorkspaceResetResponse:
    """Reset one workspace of the authenticated person's conversation, as that person."""
    from ....core.execution.workspace_seat_client import reset_workspace

    if bool(body.bundle_id) != bool(body.skill_name):
        raise HTTPException(status_code=400, detail="A skill workspace is named by both bundle_id and skill_name")
    project_id, tenant_id, principal_id = await own_conversation(principal, conversation_id)
    try:
        await asyncio.to_thread(
            reset_workspace, tenant_id=tenant_id, conversation_id=conversation_id, bundle_id=body.bundle_id,
            skill_name=body.skill_name, identity={"project_id": project_id, "principal_id": principal_id},
        )
    except Exception as exc:
        logger.error("conversation_workspace_reset_failed", conversation_id=conversation_id, bundle_id=body.bundle_id,
                     skill_name=body.skill_name, error=str(exc), exc_info=True)
        raise HTTPException(status_code=502, detail=str(exc))
    return WorkspaceResetResponse(
        conversation_id=conversation_id, kind="skill" if body.skill_name else "conversation",
        bundle_id=body.bundle_id, skill_name=body.skill_name,
    )


# --- keeping a workspace running ---


class KeepAwakeRequest(BaseModel):
    """Which of the conversation's workspaces to keep running, and for how long."""

    bundle_id: str = Field("", description="The skill's bundle; empty for the conversation workspace",
                           json_schema_extra={"example": ""})
    skill_name: str = Field("", description="The skill; empty for the conversation workspace",
                            json_schema_extra={"example": ""})
    choice: str = Field(
        "", description=("1h, 4h, 8h or until_finished (until no program runs, at most the organization's cap); each "
                         "is held to the cap. Leave empty when giving duration_seconds"),
        json_schema_extra={"example": "4h"})
    duration_seconds: Optional[int] = Field(
        None, ge=60, description="Seconds to keep it running instead of a choice; refused past the organization's cap",
        json_schema_extra={"example": 7200})


class KeepAwakeEntry(BaseModel):
    """A workspace kept running while the rest of its organization sleeps."""

    seat_id: str = Field(..., description="The workspace seat", json_schema_extra={"example": "workspace_72e83b45c66f"})
    conversation_id: str = Field(..., description="Its conversation", json_schema_extra={"example": "c1"})
    bundle_id: str = Field("", description="The skill's bundle for a skill workspace", json_schema_extra={"example": ""})
    skill_name: str = Field("", description="The skill for a skill workspace", json_schema_extra={"example": ""})
    approved_by: str = Field(..., description="Who keeps it running (the conversation's owner)",
                             json_schema_extra={"example": "ada"})
    approved_at: float = Field(..., description="Unix epoch seconds it was started",
                               json_schema_extra={"example": 1793059200.0})
    ends_at: float = Field(..., description="Unix epoch seconds it ends at the latest",
                           json_schema_extra={"example": 1793073600.0})
    choice: str = Field(..., description="1h, 4h, 8h, until_finished, or a number of seconds",
                        json_schema_extra={"example": "4h"})
    holds_sign_in: bool = Field(..., description="The workspace holds a sign-in its renewal keeps fresh",
                                json_schema_extra={"example": True})


class KeepAwakeEnded(BaseModel):
    """How one of the conversation's workspaces' last keep-awake ended, for the chat's one line on the person's
    return."""

    seat_id: str = Field(..., description="The workspace seat", json_schema_extra={"example": "workspace_72e83b45c66f"})
    bundle_id: str = Field("", description="The skill's bundle for a skill workspace", json_schema_extra={"example": ""})
    skill_name: str = Field("", description="The skill for a skill workspace", json_schema_extra={"example": ""})
    kind: str = Field(
        ..., description=("How it ended: finished (its job finished), time_chosen (the end its person chose), "
                          "cap_reached (the organization's longest, for until_finished), stopped_by_person, "
                          "stopped_by_admin, organization (the organization ended it), or stopped"),
        json_schema_extra={"example": "finished"})
    ended_at: float = Field(..., description="Unix epoch seconds it ended", json_schema_extra={"example": 1793073600.0})
    choice: str = Field("", description="1h, 4h, 8h, until_finished, or a number of seconds; empty when unknown",
                        json_schema_extra={"example": "4h"})


class KeepAwakeStatus(BaseModel):
    """The conversation's workspaces kept running, how the last ones ended, and the organization's setting."""

    conversation_id: str = Field(..., description="The conversation", json_schema_extra={"example": "c1"})
    setting: Optional[KeepAwakeSetting] = Field(None, description="Whether and for how long; None when unreadable")
    kept: List[KeepAwakeEntry] = Field(default_factory=list,
                                       description="Its workspaces kept running, soonest end first")
    ended: List[KeepAwakeEnded] = Field(
        default_factory=list,
        description=("How each of its workspaces' last keep-awake ended, kept for a week or until it is kept running "
                     "again; latest first"))


class KeptAwakeList(BaseModel):
    """An organization's workspaces kept running."""

    tenant_id: str = Field(..., description="The organization", json_schema_extra={"example": "acme"})
    kept: List[KeepAwakeEntry] = Field(default_factory=list, description="Soonest end first")
    principals: Dict[str, PrincipalLabel] = Field(default_factory=dict,
                                                  description="Names of the people who keep them running")


def _entry(kept: Any, record: Any = None) -> KeepAwakeEntry:
    fields = (record.fields or {}) if record is not None else {}
    return KeepAwakeEntry(
        seat_id=kept.seat_id, conversation_id=kept.conversation_id, bundle_id=str(fields.get("bundle_id") or ""),
        skill_name=str(fields.get("skill_name") or ""), approved_by=kept.approved_by, approved_at=kept.approved_at,
        ends_at=kept.ends_at, choice=kept.choice, holds_sign_in=kept.hold is not None)


def _conversation_seat(tenant_id: str, conversation_id: str, bundle_id: str, skill_name: str) -> Any:
    """The seat record of one of the conversation's kept workspaces; 404 when it has none by those names."""
    from ....core.distributed.seats.registry import get_seat_registry
    from ....core.distributed.seats.roles import is_fresh_workspace
    from ....core.distributed.seats.tenant import workspace_names

    seat_id = workspace_names(tenant_id=tenant_id, conversation_id=conversation_id, bundle_id=bundle_id,
                              skill_name=skill_name)["seat_id"]
    record = get_seat_registry().get(seat_id)
    if (record is None or record.tenant_id != tenant_id or is_fresh_workspace(record)
            or (record.fields or {}).get("conversation_id") != conversation_id):
        raise HTTPException(status_code=404, detail="This chat has no such workspace yet")
    return record


def _keep_awake_http(exc: Exception) -> HTTPException:
    from ....core.distributed.seats.keep_awake import KeepAwakeRefused, KeepAwakeUnrecorded

    if isinstance(exc, KeepAwakeRefused):
        return HTTPException(status_code={"off": 403, "idle": 409}.get(exc.why, 400), detail=str(exc))
    if isinstance(exc, KeepAwakeUnrecorded):
        return HTTPException(status_code=503, detail=str(exc))
    return HTTPException(status_code=500, detail=f"The workspace's keep-awake could not be changed: {exc}")


def _conversation_kept(tenant_id: str, conversation_id: str) -> KeepAwakeStatus:
    from ....core.distributed.seats import keep_awake
    from ....core.distributed.seats.registry import get_seat_registry

    registry = get_seat_registry()
    kept = [k for k in keep_awake.list_active(tenant_id) if k.conversation_id == conversation_id]
    return KeepAwakeStatus(conversation_id=conversation_id, setting=_keep_awake_setting(tenant_id),
                           kept=[_entry(k, registry.get(k.seat_id)) for k in kept],
                           ended=_conversation_endings(tenant_id, conversation_id, {k.seat_id for k in kept}))


def _conversation_endings(tenant_id: str, conversation_id: str, kept: Any) -> List[KeepAwakeEnded]:
    """How the conversation's workspaces' last keep-awakes ended (none for one kept running now), latest first."""
    from ....core.distributed.seats import keep_awake
    from ....core.distributed.seats.registry import get_seat_registry
    from ....core.distributed.seats.roles import WORKSPACE_ROLE

    registry = get_seat_registry()
    records = {r.seat_id: r for r in registry.list(tenant_id=tenant_id, role=WORKSPACE_ROLE)
               if (r.fields or {}).get("conversation_id") == conversation_id and r.seat_id not in kept}
    found: List[KeepAwakeEnded] = []
    for seat_id, ending in keep_awake.endings(list(records), registry=registry).items():
        if ending.conversation_id and ending.conversation_id != conversation_id:
            continue
        fields = records[seat_id].fields or {}
        found.append(KeepAwakeEnded(seat_id=seat_id, bundle_id=str(fields.get("bundle_id") or ""),
                                    skill_name=str(fields.get("skill_name") or ""), kind=ending.kind,
                                    ended_at=ending.ended_at, choice=ending.choice))
    return sorted(found, key=lambda e: e.ended_at, reverse=True)


_KEEP_AWAKE_ERRORS: Dict[Union[int, str], Dict[str, Any]] = {
    **_CONVERSATION_ERRORS,
    503: {"description": "The Audit row could not be written; nothing changed"},
}


@router.get(
    "/conversations/{conversation_id}/keep-awake",
    response_model=KeepAwakeStatus,
    summary="Show which of a conversation's workspaces are kept running",
    description=("The caller's conversation's workspaces kept running while the rest of the organization sleeps, each "
                 "with its end; how each of its workspaces' last keep-awake ended (its job finished, its end time, "
                 "stopped by its person or an admin, or the organization), kept for a week; and whether and for how "
                 "long the organization lets one be kept running."),
    responses={200: {"description": "Its workspaces kept running"}, **_CONVERSATION_ERRORS},
)
async def conversation_keep_awake(
    conversation_id: str, principal: Principal = Depends(get_authenticated_principal),
) -> KeepAwakeStatus:
    """The keep-awakes of one of the authenticated person's conversations."""
    _project, tenant_id, _pid = await own_conversation(principal, conversation_id)
    try:
        return await asyncio.to_thread(_conversation_kept, tenant_id, conversation_id)
    except Exception as exc:
        logger.error("keep_awake_status_failed", conversation_id=conversation_id, error=str(exc), exc_info=True)
        raise HTTPException(status_code=500, detail=f"The workspaces kept running could not be read: {exc}")


@router.post(
    "/conversations/{conversation_id}/keep-awake",
    response_model=KeepAwakeEntry,
    summary="Keep a conversation's workspace running",
    description=(
        "Keep one of the caller's conversation's workspaces running while the rest of the organization sleeps: its "
        "own (bundle_id and skill_name empty) or one skill's, for a choice (1h, 4h, 8h, or until_finished, which "
        "lasts until no program runs in it; each held to the organization's cap) or a number of seconds within the "
        "cap. It ends at that time, when no program runs in it any more, when the caller stops it, or when the "
        "workspace is reset. Only the conversation's owner. Writes an Audit row (workspace.keep_awake_started) "
        "first; if it cannot be written nothing changes. Starting again replaces the one in force."
    ),
    responses={200: {"description": "It is kept running"}, **_KEEP_AWAKE_ERRORS,
               400: {"description": "No such choice, or a duration past the organization's cap"},
               403: {"description": "The organization does not let workspaces be kept running"},
               409: {"description": "No program runs in the workspace"}},
)
async def start_keep_awake(
    conversation_id: str, body: KeepAwakeRequest = Body(...),
    principal: Principal = Depends(get_authenticated_principal),
) -> KeepAwakeEntry:
    """Keep one workspace of the authenticated person's conversation running, as that person."""
    from ....core.distributed.seats import keep_awake

    if bool(body.bundle_id) != bool(body.skill_name):
        raise HTTPException(status_code=400, detail="A skill workspace is named by both bundle_id and skill_name")
    if bool(body.choice) == (body.duration_seconds is not None):
        raise HTTPException(status_code=400, detail="Give either a choice or duration_seconds")
    project_id, tenant_id, principal_id = await own_conversation(principal, conversation_id)
    record = await asyncio.to_thread(_conversation_seat, tenant_id, conversation_id, body.bundle_id, body.skill_name)
    try:
        kept = await asyncio.to_thread(
            keep_awake.start, tenant_id, record.seat_id, conversation_id=conversation_id, principal_id=principal_id,
            choice=body.choice, duration_s=body.duration_seconds, project_id=str(project_id or ""))
    except Exception as exc:
        if not isinstance(exc, (keep_awake.KeepAwakeRefused, keep_awake.KeepAwakeUnrecorded)):
            logger.error("keep_awake_start_failed", conversation_id=conversation_id, seat_id=record.seat_id,
                         error=str(exc), exc_info=True)
        raise _keep_awake_http(exc) from exc
    return _entry(kept, record)


@router.delete(
    "/conversations/{conversation_id}/keep-awake",
    response_model=KeepAwakeStatus,
    summary="Stop keeping a conversation's workspace running",
    description=(
        "Stop keeping one of the caller's conversation's workspaces running: its own (bundle_id and skill_name "
        "empty) or one skill's. It is then put away when the organization is next idle, its programs kept with it. "
        "Only the conversation's owner. Writes an Audit row (workspace.keep_awake_stopped) first; if it cannot be "
        "written nothing changes. A workspace not kept running is a success."
    ),
    responses={200: {"description": "Not kept running any more"}, **_KEEP_AWAKE_ERRORS},
)
async def stop_keep_awake(
    conversation_id: str,
    bundle_id: str = Query("", description="The skill's bundle; empty for the conversation workspace"),
    skill_name: str = Query("", description="The skill; empty for the conversation workspace"),
    principal: Principal = Depends(get_authenticated_principal),
) -> KeepAwakeStatus:
    """Stop the keep-awake of one workspace of the authenticated person's conversation."""
    from ....core.distributed.seats import keep_awake

    if bool(bundle_id) != bool(skill_name):
        raise HTTPException(status_code=400, detail="A skill workspace is named by both bundle_id and skill_name")
    _project, tenant_id, principal_id = await own_conversation(principal, conversation_id)
    record = await asyncio.to_thread(_conversation_seat, tenant_id, conversation_id, bundle_id, skill_name)
    try:
        await asyncio.to_thread(keep_awake.stop, tenant_id, record.seat_id, by=principal_id,
                                reason=keep_awake.BY_PERSON, conversation_id=conversation_id)
        return await asyncio.to_thread(_conversation_kept, tenant_id, conversation_id)
    except Exception as exc:
        if not isinstance(exc, keep_awake.KeepAwakeUnrecorded):
            logger.error("keep_awake_stop_failed", conversation_id=conversation_id, seat_id=record.seat_id,
                         error=str(exc), exc_info=True)
        raise _keep_awake_http(exc) from exc


def _tenant_kept(tenant_id: str) -> KeptAwakeList:
    """The organization's kept-awake workspaces by the platform's marks (no seat writes them), each with what its
    record in the tenant's Valkey adds when it can be read: a record that is gone or unreadable hides none."""
    from ....core.distributed.seats import keep_awake
    from ....core.distributed.seats.registry import get_seat_registry
    from ....core.distributed.seats.roles import WORKSPACE_ROLE

    registry = get_seat_registry()
    records = {r.seat_id: r for r in registry.list(tenant_id=tenant_id, role=WORKSPACE_ROLE)}
    in_force = registry.kept_awake_until(list(records))
    marks = registry.keep_awake_marks(list(in_force))
    try:
        held = {k.seat_id: k for k in keep_awake.list_active(tenant_id, registry=registry)}
    except Exception as exc:  # the marks are the list; the record only adds its hold
        logger.warning("keep_awake_records_unreadable", tenant_id=tenant_id, error=str(exc),
                       error_type=type(exc).__name__)
        held = {}
    kept: List[KeepAwakeEntry] = []
    for seat_id in sorted(in_force, key=lambda sid: in_force[sid]):
        if seat_id in held:
            kept.append(_entry(held[seat_id], records[seat_id]))
            continue
        mark = marks.get(seat_id) or {}
        fields = records[seat_id].fields or {}
        kept.append(KeepAwakeEntry(
            seat_id=seat_id, conversation_id=str(mark.get("conversation_id") or fields.get("conversation_id") or ""),
            bundle_id=str(fields.get("bundle_id") or ""), skill_name=str(fields.get("skill_name") or ""),
            approved_by=str(mark.get("by") or registry.kept_awake_by(seat_id)),
            approved_at=float(mark.get("approved_at") or 0), ends_at=in_force[seat_id],
            choice=str(mark.get("choice") or ""), holds_sign_in=False))
    return KeptAwakeList(tenant_id=tenant_id, kept=kept)


async def _named(listed: KeptAwakeList) -> KeptAwakeList:
    """The list with the names of the people who keep its workspaces running."""
    from ..shared.principals import resolve_principals

    names = await resolve_principals([listed.tenant_id], {k.approved_by for k in listed.kept})
    return listed.model_copy(update={"principals": names})


@router.get(
    "/keep-awake",
    response_model=KeptAwakeList,
    summary="List the organization's workspaces kept running",
    description=("Every workspace the organization's people keep running while the rest of it sleeps: whose, which "
                 "conversation, since and until when. The organization's tenant admin or a platform admin."),
    responses={200: {"description": "Its workspaces kept running"}, 401: {"description": "Not authenticated"},
               403: {"description": "The tenant's admin or the platform role required"}},
)
async def list_kept_awake(
    tenant_id: Optional[str] = Query(None, description="The organization; the caller's own when left out"),
    principal: Principal = Depends(get_authenticated_principal),
) -> KeptAwakeList:
    """List the organization's kept-awake workspaces, for its admin."""
    tid = require_tenant_admin(principal, tenant_id)
    try:
        listed = await asyncio.to_thread(_tenant_kept, tid)
    except Exception as exc:
        logger.error("keep_awake_list_failed", tenant_id=tid, error=str(exc), exc_info=True)
        raise HTTPException(status_code=500, detail=f"The workspaces kept running could not be read: {exc}")
    return await _named(listed)


@router.delete(
    "/keep-awake/{seat_id}",
    response_model=KeptAwakeList,
    summary="Stop keeping a workspace of the organization running",
    description=(
        "Stop a workspace one of the organization's people keeps running; it is put away when the organization is "
        "next idle, its programs kept with it. The organization's tenant admin or a platform admin. Writes an Audit "
        "row (workspace.keep_awake_stopped) first; if it cannot be written nothing changes. A workspace not kept "
        "running is a success."
    ),
    responses={200: {"description": "Not kept running any more"}, 401: {"description": "Not authenticated"},
               403: {"description": "The tenant's admin or the platform role required"},
               404: {"description": "No workspace of the organization's by that id"},
               503: {"description": "The Audit row could not be written; nothing changed"}},
)
async def admin_stop_keep_awake(
    seat_id: str,
    tenant_id: Optional[str] = Query(None, description="The organization; the caller's own when left out"),
    principal: Principal = Depends(get_authenticated_principal),
) -> KeptAwakeList:
    """Stop one of the organization's keep-awakes, as its admin."""
    from ....core.distributed.seats import keep_awake
    from ....core.distributed.seats.registry import get_seat_registry
    from ....core.distributed.seats.roles import WORKSPACE_ROLE
    from ..shared.platform_actions import note_platform_action

    tid = require_tenant_admin(principal, tenant_id)
    note_platform_action(principal, tid)
    record = await asyncio.to_thread(get_seat_registry().get, seat_id)
    if record is None or record.tenant_id != tid or record.role != WORKSPACE_ROLE:
        raise HTTPException(status_code=404, detail=f"No workspace {seat_id} in this organization")
    try:
        await asyncio.to_thread(keep_awake.stop, tid, seat_id, by=principal.id, reason=keep_awake.BY_ADMIN,
                                conversation_id=str((record.fields or {}).get("conversation_id") or ""))
        listed = await asyncio.to_thread(_tenant_kept, tid)
    except Exception as exc:
        if not isinstance(exc, keep_awake.KeepAwakeUnrecorded):
            logger.error("keep_awake_admin_stop_failed", tenant_id=tid, seat_id=seat_id, error=str(exc),
                         exc_info=True)
        raise _keep_awake_http(exc) from exc
    return await _named(listed)


# --- a person's own workspaces ---


class OwnWorkspaceEntry(BaseModel):
    """One of the caller's own workspaces: a conversation workspace kept beyond any one conversation."""

    id: str = Field(..., description="The workspace's id", json_schema_extra={"example": "ws_3f9a0c1d2e4b5a69"})
    name: Optional[str] = Field(None, description="Its name, as its owner gave it; None when it cannot be read",
                                json_schema_extra={"example": "my-app"})
    size_class: str = Field(..., description="Its size: small, medium or large (memory, vCPUs and /scratch)",
                            json_schema_extra={"example": "medium"})
    image_stack: str = Field(..., description="The image stack it runs on", json_schema_extra={"example": "code"})
    default: bool = Field(..., description="Attached to its owner's new conversations in this project",
                          json_schema_extra={"example": False})
    retire_after_days: int = Field(..., description="Days it is kept unused before it is deleted, files included",
                                   json_schema_extra={"example": 90})
    created_at: float = Field(..., description="Unix epoch seconds it was made", json_schema_extra={"example": 1793059200.0})
    last_used_at: float = Field(
        ..., description="Unix epoch seconds of its last use: a call in it, or its owner attaching, resetting or changing it",
        json_schema_extra={"example": 1793059200.0})
    retires_at: float = Field(..., description="Unix epoch seconds it is deleted, files included, if nothing uses it",
                              json_schema_extra={"example": 1800835200.0})
    state: str = Field(..., description="running, hibernated (memory and volume kept), stopped (volume kept; both woken by the next call), or none before its first call",
                       json_schema_extra={"example": "hibernated"})
    used_bytes: Optional[int] = Field(None, description="Bytes /scratch used at its last call; None before its first",
                                      json_schema_extra={"example": 734003200})
    limit_bytes: Optional[int] = Field(None, description="Bytes /scratch holds; None before its first call",
                                       json_schema_extra={"example": 5368709120})
    last_call_at: Optional[float] = Field(None, description="Unix epoch seconds of its last request",
                                          json_schema_extra={"example": 1793059200.0})
    running: List[str] = Field(default_factory=list, description="Its managed processes running at its last call",
                               json_schema_extra={"example": ["web"]})
    conversations: List[str] = Field(default_factory=list, description="The conversations it is attached to",
                                     json_schema_extra={"example": ["c1"]})


class OwnWorkspacesResponse(BaseModel):
    """The caller's own workspaces in their project, and the bounds for a new one."""

    workspaces: List[OwnWorkspaceEntry] = Field(default_factory=list, description="Oldest first")
    retire_after_days_default: int = Field(..., description="Days a new workspace is kept unused unless its owner says",
                                           json_schema_extra={"example": 90})
    retire_after_days_max: int = Field(..., description="The most days this organization keeps a workspace unused",
                                       json_schema_extra={"example": 365})
    sizes: Dict[str, str] = Field(default_factory=dict, description="Each size a workspace may take, in words",
                                  json_schema_extra={"example": {"medium": "1 GiB memory, 2 vCPUs, 5 GiB disk"}})


class OwnWorkspaceCreate(BaseModel):
    """A new workspace of the caller's own."""

    name: str = Field(..., min_length=1, max_length=64, description="Its name", json_schema_extra={"example": "my-app"})
    size_class: str = Field("medium", description="small, medium or large", json_schema_extra={"example": "medium"})
    retire_after_days: Optional[int] = Field(
        None, ge=1, description="Days kept unused before it is deleted; the default (90) when left out",
        json_schema_extra={"example": 90})
    default: bool = Field(False, description="Attach it to the caller's new conversations in this project",
                          json_schema_extra={"example": False})


class OwnWorkspaceUpdate(BaseModel):
    """A change to one of the caller's own workspaces; each field left out stays."""

    name: Optional[str] = Field(None, min_length=1, max_length=64, description="Its name",
                                json_schema_extra={"example": "my-app"})
    retire_after_days: Optional[int] = Field(None, ge=1, description="Days kept unused before it is deleted",
                                             json_schema_extra={"example": 30})
    default: Optional[bool] = Field(None, description="Attach it to the caller's new conversations in this project",
                                    json_schema_extra={"example": True})


class OwnWorkspaceDeleted(BaseModel):
    """A deleted workspace: its record and attachments, and whether its seat and volume went now."""

    id: str = Field(..., description="The workspace", json_schema_extra={"example": "ws_3f9a0c1d2e4b5a69"})
    detached: List[str] = Field(default_factory=list, description="The conversations it was attached to",
                                json_schema_extra={"example": ["c1"]})
    discarded: bool = Field(
        ..., description="Its seat and volume were discarded now; false means the next idle pass discards them",
        json_schema_extra={"example": True})


class AttachmentRequest(BaseModel):
    """Which of the caller's own workspaces the conversation works in."""

    workspace_id: str = Field(..., description="One of the caller's own workspaces",
                              json_schema_extra={"example": "ws_3f9a0c1d2e4b5a69"})


class AttachmentResponse(BaseModel):
    """The conversation's attachment."""

    conversation_id: str = Field(..., description="The conversation", json_schema_extra={"example": "c1"})
    workspace_id: Optional[str] = Field(None, description="The attached workspace; None when it works in its own",
                                        json_schema_extra={"example": "ws_3f9a0c1d2e4b5a69"})


_OWN_ERRORS: Dict[Union[int, str], Dict[str, Any]] = {
    401: {"description": "Not authenticated"},
    404: {"description": "No workspace of the caller's by that id"},
}


def _own_entries(tenant_id: str, workspaces: List[Any]) -> List[OwnWorkspaceEntry]:
    """Each record with its seat's state and last report, and the conversations it is attached to."""
    from ....core.distributed.seats import own_workspaces as own
    from ....core.distributed.seats.registry import get_seat_registry

    if not workspaces:
        return []
    usage = _tenant_usage(tenant_id)
    attached = own.attachments(tenant_id)
    registry = get_seat_registry()
    entries: List[OwnWorkspaceEntry] = []
    for ws in workspaces:
        seat_id = own.seat_id(tenant_id, ws.id)
        record = registry.get(seat_id)
        report = usage.get(seat_id)
        last_call = report.at if report else None
        entries.append(OwnWorkspaceEntry(
            id=ws.id, name=own.open_name(tenant_id, ws), size_class=ws.size_class, image_stack=ws.image_stack,
            default=ws.default, retire_after_days=ws.retire_after_days, created_at=ws.created_at,
            last_used_at=ws.last_used_at(last_call), retires_at=ws.retires_at(last_call),
            state=record.state if record is not None else "none",
            used_bytes=report.used_bytes if report else None, limit_bytes=report.total_bytes if report else None,
            last_call_at=last_call, running=list(report.running) if report else [],
            conversations=sorted(cid for cid, wid in attached.items() if wid == ws.id),
        ))
    return entries


async def _own_workspace(principal: Principal, workspace_id: str) -> Tuple[str, str, str, Any]:
    """The caller's (project, tenant, principal) and the workspace when it is theirs; 404 otherwise."""
    from ....core.distributed.seats import own_workspaces as own
    from ..shared import get_principal_context

    project_id, tenant_id, principal_id = get_principal_context(principal)
    ws = await asyncio.to_thread(own.owned, tenant_id, workspace_id, project_id=project_id, owner_id=principal_id)
    if ws is None:
        raise HTTPException(status_code=404, detail=f"No workspace {workspace_id} of yours in this project")
    return project_id, tenant_id, principal_id, ws


def _refused(exc: Exception) -> HTTPException:
    return HTTPException(status_code=400, detail=str(exc))


@router.get(
    "/own",
    response_model=OwnWorkspacesResponse,
    summary="List your own workspaces",
    description=(
        "The caller's own workspaces in their project: conversation workspaces kept beyond any one conversation, "
        "with their size, the days each is kept unused and when it is deleted if unused, the disk it used at its "
        "last call, its running programs and the conversations it is attached to. Nobody else's are listed."
    ),
    responses={200: {"description": "The caller's workspaces"}, 401: {"description": "Not authenticated"}},
)
async def list_own_workspaces(principal: Principal = Depends(get_authenticated_principal)) -> OwnWorkspacesResponse:
    """List the authenticated person's own workspaces."""
    from ....core.distributed.seats import own_workspaces as own
    from ....core.distributed.seats.roles import workspace_class_size
    from ..shared import get_principal_context

    project_id, tenant_id, principal_id = get_principal_context(principal)

    def _read() -> OwnWorkspacesResponse:
        rows = own.list_owned(tenant_id, project_id=project_id, owner_id=principal_id)
        most = own.retire_max_days(tenant_id)
        return OwnWorkspacesResponse(
            workspaces=_own_entries(tenant_id, rows), retire_after_days_max=most,
            retire_after_days_default=min(own.DEFAULT_RETIRE_AFTER_DAYS, most),
            sizes={c: workspace_class_size(c).describe() for c in own.OWN_WORKSPACE_CLASSES},
        )

    return await asyncio.to_thread(_read)


@router.post(
    "/own",
    response_model=OwnWorkspaceEntry,
    status_code=201,
    summary="Make a workspace of your own",
    description=(
        "Make a workspace kept beyond any one conversation, owned by the caller: attach it to a conversation and "
        "the agent's own code (core.code_shell, the code file, process and preview tools) runs there, so files, "
        "installed packages and build caches carry over to the next conversation it is attached to. Its seat and "
        "volume are made at its first call. Refused while the organization's workspaces use all of its workspace "
        "storage."
    ),
    responses={201: {"description": "The new workspace"}, 400: {"description": "A size or a number of days not allowed"},
               401: {"description": "Not authenticated"},
               409: {"description": "The organization's workspaces use all of its workspace storage"}},
)
async def create_own_workspace(
    body: OwnWorkspaceCreate, principal: Principal = Depends(get_authenticated_principal),
) -> OwnWorkspaceEntry:
    """Make one workspace of the authenticated person's own."""
    from ....core.distributed.seats import own_workspaces as own
    from ....core.distributed.seats.tenant import WorkspaceStorageFull, require_workspace_storage
    from ..shared import get_principal_context

    project_id, tenant_id, principal_id = get_principal_context(principal)

    def _create() -> OwnWorkspaceEntry:
        require_workspace_storage(tenant_id, what="own workspace")
        ws = own.create(tenant_id, project_id=project_id, owner_id=principal_id, name=body.name,
                        size_class=body.size_class, retire_after_days=body.retire_after_days, default=body.default)
        return _own_entries(tenant_id, [ws])[0]

    try:
        return await asyncio.to_thread(_create)
    except WorkspaceStorageFull as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except own.OwnWorkspaceRefused as exc:
        raise _refused(exc)


@router.get(
    "/own/{workspace_id}",
    response_model=OwnWorkspaceEntry,
    summary="Read one of your own workspaces",
    description="One of the caller's own workspaces; another person's answers 404, as one that does not exist.",
    responses={200: {"description": "The workspace"}, **_OWN_ERRORS},
)
async def get_own_workspace(
    workspace_id: str, principal: Principal = Depends(get_authenticated_principal),
) -> OwnWorkspaceEntry:
    """Read one of the authenticated person's own workspaces."""
    _project, tenant_id, _pid, ws = await _own_workspace(principal, workspace_id)
    return (await asyncio.to_thread(_own_entries, tenant_id, [ws]))[0]


@router.patch(
    "/own/{workspace_id}",
    response_model=OwnWorkspaceEntry,
    summary="Change one of your own workspaces",
    description=(
        "Rename it, set the days it is kept unused (1 to the organization's most), or make it the default for "
        "new conversations (one at a time). A change counts as a use."
    ),
    responses={200: {"description": "The changed workspace"}, 400: {"description": "A number of days not allowed"},
               **_OWN_ERRORS},
)
async def update_own_workspace(
    workspace_id: str, body: OwnWorkspaceUpdate, principal: Principal = Depends(get_authenticated_principal),
) -> OwnWorkspaceEntry:
    """Change one of the authenticated person's own workspaces."""
    from ....core.distributed.seats import own_workspaces as own

    _project, tenant_id, _pid, ws = await _own_workspace(principal, workspace_id)

    def _update() -> OwnWorkspaceEntry:
        changed = own.update(tenant_id, ws, name=body.name, retire_after_days=body.retire_after_days,
                             default=body.default)
        return _own_entries(tenant_id, [changed])[0]

    try:
        return await asyncio.to_thread(_update)
    except own.OwnWorkspaceRefused as exc:
        raise _refused(exc)


@router.post(
    "/own/{workspace_id}/reset",
    response_model=OwnWorkspaceEntry,
    summary="Reset one of your own workspaces",
    description=(
        "Discard its seat and volume: every file under /scratch, installed packages and running programs go, and "
        "its next call starts empty. It stays attached. Artifacts are kept. Only its owner resets it."
    ),
    responses={200: {"description": "The workspace, reset"}, **_OWN_ERRORS,
               502: {"description": "The platform could not discard it"}},
)
async def reset_own_workspace(
    workspace_id: str, principal: Principal = Depends(get_authenticated_principal),
) -> OwnWorkspaceEntry:
    """Reset one of the authenticated person's own workspaces, as that person."""
    from ....core.distributed.seats import own_workspaces as own
    from ....core.execution.workspace_seat_client import reset_workspace

    project_id, tenant_id, principal_id, ws = await _own_workspace(principal, workspace_id)

    def _reset() -> OwnWorkspaceEntry:
        reset_workspace(tenant_id=tenant_id, conversation_id="", workspace_id=ws.id,
                        identity={"project_id": project_id, "principal_id": principal_id},
                        preview_conversations=own.attached_conversations(tenant_id, ws.id))
        return _own_entries(tenant_id, [own.touch(tenant_id, ws)])[0]

    try:
        return await asyncio.to_thread(_reset)
    except Exception as exc:
        logger.error("own_workspace_reset_failed", workspace_id=workspace_id, error=str(exc), exc_info=True)
        raise HTTPException(status_code=502, detail=str(exc))


@router.delete(
    "/own/{workspace_id}",
    response_model=OwnWorkspaceDeleted,
    summary="Delete one of your own workspaces",
    description=(
        "Delete it, files included: it is detached from every conversation (each works in its own conversation "
        "workspace again), and its seat and volume are discarded. A discard the platform could not do now is "
        "retried by the idle pass; the workspace cannot be used again either way. Artifacts are kept."
    ),
    responses={200: {"description": "The workspace was deleted"}, **_OWN_ERRORS},
)
async def delete_own_workspace(
    workspace_id: str, principal: Principal = Depends(get_authenticated_principal),
) -> OwnWorkspaceDeleted:
    """Delete one of the authenticated person's own workspaces."""
    from ....core.distributed.seats import own_workspaces as own
    from ....core.execution.workspace_seat_client import reset_workspace

    project_id, tenant_id, principal_id, ws = await _own_workspace(principal, workspace_id)

    def _delete() -> OwnWorkspaceDeleted:
        detached = own.delete(tenant_id, ws.id)  # first: an ensure after this is refused
        try:
            reset_workspace(tenant_id=tenant_id, conversation_id="", workspace_id=ws.id,
                            identity={"project_id": project_id, "principal_id": principal_id},
                            preview_conversations=detached)
        except Exception as exc:  # the record is gone; the idle pass discards a seat with no record
            logger.error("own_workspace_discard_failed", workspace_id=ws.id, error=str(exc), exc_info=True)
            return OwnWorkspaceDeleted(id=ws.id, detached=detached, discarded=False)
        return OwnWorkspaceDeleted(id=ws.id, detached=detached, discarded=True)

    return await asyncio.to_thread(_delete)


@router.put(
    "/conversations/{conversation_id}/attachment",
    response_model=AttachmentResponse,
    summary="Attach your workspace to a conversation",
    description=(
        "Have one of the caller's conversations work in one of their own workspaces: from its next call, the "
        "agent's own code runs there instead of in the conversation's workspace, which stays as it is. Skill "
        "workspaces stay the conversation's. Only the person attaches; nothing the agent does changes it."
    ),
    responses={200: {"description": "The attachment"},
               401: {"description": "Not authenticated"},
               404: {"description": "The conversation or the workspace is not the caller's"}},
)
async def attach_own_workspace(
    conversation_id: str, body: AttachmentRequest, principal: Principal = Depends(get_authenticated_principal),
) -> AttachmentResponse:
    """Attach one of the authenticated person's own workspaces to one of their conversations."""
    from ....core.distributed.seats import own_workspaces as own

    project_id, tenant_id, principal_id = await own_conversation(principal, conversation_id)
    _project, _tid, _pid, ws = await _own_workspace(principal, body.workspace_id)
    try:
        await asyncio.to_thread(own.attach, tenant_id, conversation_id, ws, principal_id=principal_id,
                                project_id=project_id)
    except own.OwnWorkspaceRefused as exc:
        raise _refused(exc)
    return AttachmentResponse(conversation_id=conversation_id, workspace_id=ws.id)


@router.delete(
    "/conversations/{conversation_id}/attachment",
    response_model=AttachmentResponse,
    summary="Detach your workspace from a conversation",
    description=(
        "The conversation works in its own conversation workspace again. The workspace and its files stay its "
        "owner's. A conversation with nothing attached is detached already."
    ),
    responses={200: {"description": "The conversation, detached"}, 401: {"description": "Not authenticated"},
               404: {"description": "The conversation is not the caller's"}},
)
async def detach_own_workspace(
    conversation_id: str, principal: Principal = Depends(get_authenticated_principal),
) -> AttachmentResponse:
    """Detach whatever workspace the authenticated person attached to one of their conversations."""
    from ....core.distributed.seats import own_workspaces as own

    _project, tenant_id, _pid = await own_conversation(principal, conversation_id)
    await asyncio.to_thread(own.detach, tenant_id, [conversation_id])
    return AttachmentResponse(conversation_id=conversation_id, workspace_id=None)
