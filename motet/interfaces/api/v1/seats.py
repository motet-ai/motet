"""
Motet - Seats API: the operator surface for seats

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-20


Description:
    Reads over the seat registry joined with the host observation the
    reconcile cached and each seat's live readiness row (by seat id), plus
    the tenant verbs, ensure, release and move, dispatched to the lifecycle
    worker. Nothing here calls a host: the API holds no host token, and the
    reconcile asked the host within the last two minutes (``observed`` says
    how much to trust it).

    Every route needs the platform role except two: a tenant admin reads its
    own organization's seats (``GET /api/v1/tenants/{id}/seats``) without
    hosts, snapshots, links, vault leases or the domain record, and ensures
    them (``POST .../ensure``) without naming a seat.

    GET  /api/v1/seats                      seats, filterable by tenant/host/role/state
    GET  /api/v1/seats/hosts                hosts with their cached shelf summary, stamp, capacity, hardware
    GET  /api/v1/seats/hosts/{host_id}/drain the host's warm versions, and those only it holds
    GET  /api/v1/seats/snapshots            the snapshot inventory, filterable by host/tenant/role
    GET  /api/v1/seats/snapshots/summary    snapshot count and bytes per host, role and tenant
    GET  /api/v1/seats/platform             the platform members (heartbeat, lanes, commands) and their streams
    POST /api/v1/seats/hosts                add or re-address a host (host_id, agent_url, state)
    PATCH /api/v1/seats/hosts/{host_id}     set a host's state: active | draining
    GET  /api/v1/seats/{seat_id}            one seat and the seats it owns
    POST /api/v1/seats/{seat_id}/release    release one seat, or put a tenant's own Valkey to sleep (core.release_seat)
    GET  /api/v1/tenants/{id}/seats         a tenant's seats by role, idle marker, TTL (tenant admin: its own, redacted)
    GET  /api/v1/tenants/{id}/seats/budget  its seat budget, what holds it by role and package, recent refusals
    POST /api/v1/tenants/{id}/seats/ensure  wake or claim (core.ensure_tenant_seat; tenant admin: its own)
    POST /api/v1/tenants/{id}/seats/release release to zero or down to keep, optionally then its Valkey (core.release_tenant_seats)

    The platform role is a dependency on each route that needs it; the
    read side is ``motet.core.distributed.seats.views``; the write side is
    ``..shared.lifecycle_dispatch``. Responses are typed so the CLI and
    Manage build against a schema.

Dependencies:
    - ....core.distributed.seats.views: the read models (the snapshot ones read ``catalog.seat_snapshots``)
    - ..shared.lifecycle_dispatch: ``run_lifecycle_command`` and ``EnsureSeatOptions``
    - ..shared.auth: ``get_authenticated_principal`` / ``require_platform_admin`` / ``require_tenant_admin``
    - ....core.workers.platform_member: ``platform_status`` (the platform card)
    - fastapi / pydantic: the router and the typed responses

Usage:
    curl -H "Authorization: Bearer $TOKEN" \
        "http://localhost:8000/api/v1/seats?tenant_id=acme&state=running"
    curl -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
        -d '{"keep": 0, "reason": "operator"}' \
        http://localhost:8000/api/v1/tenants/acme/seats/release
    curl -X POST -H "Authorization: Bearer $TOKEN" http://localhost:8000/api/v1/seats/core_a1b2c3d4/release

Notes:
    - Routes carry full paths (no router prefix) because the tenant verbs
      live under ``/api/v1/tenants``; the router is registered in
      ``interfaces/http.py`` and exported from ``interfaces.api.v1``.
    - The verbs block for the lifecycle worker's answer; ``timeout_seconds``
      in the body (360 s default for ensure, 600 s for release) is the
      command timeout and a timeout is 408.
    - A seat's release answers its outcome, what happened to its VM or
      container (``hibernated``, ``stopped``, ``discarded``), and for a
      tenant's own Valkey its sleep (``valkey.status``), 404 for a seat the registry does not
      know, 409 with the reason for a refusal (a worker with commands a
      stop would cut off, a Valkey that
      another seat or its plan keeps awake) and 503 when the release
      failed: nothing is assumed released. Each logs ``admin_audit`` with
      the admin who asked.
    - Consumers: ``motet seats`` and Manage.
    - A tenant verb (ensure, release, move) a platform admin runs for
      another tenant is an ``api.platform_action`` row on that tenant's
      audit record when it succeeds.
"""

from __future__ import annotations

from motet.core.distributed.tenant_keys import normalize_tenant_id
from datetime import datetime, timezone
import time

from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from ....core.distributed.seats.views import (
    host_drain_view,
    hosts_view,
    list_seats,
    redact_for_tenant,
    seat_view,
    snapshot_summary_view,
    snapshots_view,
    tenant_seats_view,
)
from ....core.types import Principal
from ..shared.auth import get_authenticated_principal, is_platform_admin, require_platform_admin, require_tenant_admin
from ..shared.lifecycle_dispatch import EnsureSeatOptions, run_lifecycle_command
from ..shared.platform_actions import note_platform_action

_ADMIN_DETAIL = "Seat inventory and lifecycle need the platform role"


def _require_seats_admin(principal: Principal = Depends(get_authenticated_principal)) -> Principal:
    require_platform_admin(principal, detail=_ADMIN_DETAIL)
    return principal


router = APIRouter(tags=["seats"])
_PLATFORM = [Depends(_require_seats_admin)]


# --- responses ---


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class Stamped(BaseModel):
    timestamp: str = Field(default_factory=_now)


class SeatLive(BaseModel):
    """A seat's readiness row: what its worker reports about itself."""

    state: str = Field(description="The worker's state: ready, busy, starting, draining, …", json_schema_extra={"example": "ready"})
    active_commands: int = Field(default=0, description="Commands it is running")
    max_concurrency: int = Field(default=0, description="Commands it takes at once")
    serves: List[str] = Field(default_factory=list, description="The components it takes unpinned work for", json_schema_extra={"example": ["core"]})
    heartbeat_age_seconds: Optional[float] = Field(default=None, description="Seconds since its last heartbeat")
    motet_version: Optional[str] = Field(default=None, description="The Motet version it runs")


class SeatDevice(BaseModel):
    """A person's device linked to the organization's device broker seat."""

    device_id: str = Field(description="The device's id")
    principal_id: str = Field(description="The person it belongs to")
    device_name: str = Field(default="", description="The name it was registered with", json_schema_extra={"example": "laptop"})


class Seat(BaseModel):
    """A seat registry record joined with the host's last observation and its live readiness row."""

    seat_id: str
    role: str
    tenant_id: str
    host_id: str
    owner: str = ""
    service_id: str = ""
    instance_key: str = ""
    snapshot_host: str = ""
    snapshot_id: str = ""
    snapshot_pushed: bool = Field(default=False, description="The snapshot is in the bucket: a wake may go to another host, which pulls it")
    link: Optional[Dict[str, Any]] = None
    size_class: str = ""
    slots: int = 0
    state: str
    generation: int = 0
    created_at: float = 0.0
    updated_at: float = 0.0
    lease_expires_at: float = Field(default=0.0, description="Vault lease: when it lapses unless used or the seat is seen running (unix time)")
    lease_hard_expires_at: float = Field(default=0.0, description="Vault lease: when it lapses regardless (unix time)")
    has_lease: bool = Field(default=False, description="The seat holds a vault lease: temporary access to its tenant's vault through /resolve")
    observed: str = Field(description="running | missing | unknown, or the released state the record names: hibernated | stopped")
    age_seconds: Optional[int] = None
    label: str = Field(default="", description="The name Manage shows: Chat, Operator, Media, Bundle, Device broker, MCP server or Workspace", json_schema_extra={"example": "Chat"})
    live: Optional[SeatLive] = Field(default=None, description="The seat's readiness row; None when it has none (an MCP server, a workspace, a seat that is not up)")
    devices: List[SeatDevice] = Field(default_factory=list, description="A device broker seat: the organization's devices a relay holds now")
    owned: List["Seat"] = Field(default_factory=list, description="Seats this one owns (a worker's workspace seats)")


class SeatListResponse(Stamped):
    seats: List[Seat]
    count: int


class SeatResponse(Stamped):
    seat: Seat


class Host(BaseModel):
    host_id: str
    agent_url: str
    state: str = Field(description="active takes new seats; draining takes none; lost: silent past the threshold, its running seats retired")
    capacity: Dict[str, Any] = Field(default_factory=dict, description="The host's admission report, from its shelf")
    stamp: Dict[str, Any] = Field(default_factory=dict, description="The host's images (rootfs digests, runtime, overlay, Firecracker, kernel), from its shelf")
    updated_at: float = Field(default=0.0, description="When the row was last refreshed from the host or set by an operator")
    silent_since: float = Field(default=0.0, description="When the host first failed to answer since it last did; 0 while it answers")
    fence: bool = Field(default=False, description="Lost and not yet back: when it answers, the seats it runs that the registry does not know are stopped")
    hardware: Dict[str, Any] = Field(default_factory=dict, description="What the host's agent reports it is made of: cpu_model, cpus, cores, sockets, memory_mib, shelf_disk_gib, kernel")
    substrate: str = Field(default="firecracker", description="What runs the host's seats; the fleet builds the host's backend by it")
    offers: List[str] = Field(default_factory=list, description="What the host offers seats that need it (e.g. gpu), from its shelf; a role is placed only where its needs are offered")
    intended_running: int
    observation: Optional[Dict[str, Any]] = Field(default=None, description="The /shelf summary the reconcile cached")
    observation_age_seconds: Optional[int] = None
    observation_fresh: bool


class HostListResponse(Stamped):
    hosts: List[Host]
    count: int


class SnapshotCopy(BaseModel):
    """One copy of a warm seat snapshot version: on a host, or in the bucket."""

    snapshot_id: str = Field(description="The version: {alias}-{unix time}", json_schema_extra={"example": "tenant-acme-1791399000"})
    host_id: str = Field(description="The host holding this copy; empty for the bucket's copy", json_schema_extra={"example": "seat-host-2"})
    in_bucket: bool = Field(description="This row is the bucket's copy")
    alias: str = Field(description="The version slot it fills on a shelf", json_schema_extra={"example": "tenant-acme"})
    tenant_id: str
    role: str = Field(description="worker | mcp_server | workspace | bundle")
    seat_id: str = Field(default="", description="The seat that hibernated it; empty when the inventory learned it from a shelf or the bucket")
    owner: str = ""
    service_id: str = ""
    instance_key: str = ""
    fields: Dict[str, str] = Field(default_factory=dict)
    size_class: str = ""
    size_bytes: Optional[int] = Field(default=None, description="Bytes on the host's disk (allocated); None for the bucket or before the host reported it")
    created_at: float = Field(description="When the version was written (unix time)")
    pushed_at: Optional[float] = Field(default=None, description="When the bucket had it (unix time); a pushed version can wake on any host")
    gone_at: Optional[float] = Field(default=None, description="When this copy left its host or the bucket (unix time); kept 30 days")


class SnapshotListResponse(Stamped):
    """Copies from the snapshot inventory, newest first."""

    snapshots: List[SnapshotCopy]
    count: int


class SnapshotRoleTotals(BaseModel):
    count: int
    bytes: int


class SnapshotHostTotals(BaseModel):
    host_id: str
    count: int = Field(description="Live warm versions on the host")
    bytes: int = Field(description="Their bytes on the host's disk")
    by_role: Dict[str, SnapshotRoleTotals] = Field(default_factory=dict)


class SnapshotTenantTotals(BaseModel):
    tenant_id: str
    count: int = Field(description="Live warm versions on hosts (the bucket's copies not counted)")
    bytes: int
    hosts: List[str]


class SnapshotBucketTotals(BaseModel):
    count: int = Field(description="Versions the bucket holds")
    tenants: int


class SnapshotSummaryResponse(Stamped):
    """The inventory summed per host and role, per tenant, and for the bucket."""

    hosts: List[SnapshotHostTotals]
    tenants: List[SnapshotTenantTotals]
    bucket: SnapshotBucketTotals


class HostDrainResponse(Stamped):
    """What a host holds, and which versions only it has: draining or reinstalling it makes those wakes cold."""

    host_id: str
    count: int
    bytes: int
    only_here: List[SnapshotCopy]
    only_here_tenants: List[str]
    safe_elsewhere: int = Field(description="Versions on the host that another host or the bucket also holds")


class HostUpsertRequest(BaseModel):
    """A seat host to add or re-address: the operator names it, its shelf fills in the rest."""

    host_id: str = Field(..., min_length=1, max_length=64, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$", description="Host id, e.g. fc-host-2", json_schema_extra={"example": "fc-host-2"})
    agent_url: str = Field(..., min_length=1, description="The host agent's base URL as the platform reaches it", json_schema_extra={"example": "http://10.0.1.12:9400"})
    state: str = Field(default="active", pattern=r"^(active|draining)$", description="active takes new seats; draining takes none")
    substrate: str = Field(default="firecracker", pattern=r"^[a-z][a-z0-9_-]*$", description="What runs the host's seats (firecracker); the host's shelf confirms it")


class HostStateRequest(BaseModel):
    """Set whether a seat host takes new seats."""

    state: str = Field(..., pattern=r"^(active|draining)$", description="active or draining", json_schema_extra={"example": "draining"})


class TenantSeatsResponse(Stamped):
    tenant_id: str
    domain: Optional[Dict[str, Any]] = Field(default=None, description="The tenant's domain record; None when not provisioned")
    idle_ttl_seconds: Optional[int] = Field(default=None, description="Effective TTL; None means the sweep never releases this tenant")
    idle_since: Optional[float] = None
    idle_for_seconds: Optional[int] = None
    desired_workers: int
    ready_workers: List[str]
    seats: List[Seat]
    by_role: Dict[str, List[Seat]]


class SeatBudgetSeat(BaseModel):
    """One seat holding the organization's seat budget now."""

    seat_id: str = Field(..., description="The seat", json_schema_extra={"example": "mcp_65bce83465"})
    role: str = Field(..., description="Its role", json_schema_extra={"example": "mcp_server"})
    mib: int = Field(..., description="The class memory it holds, in MiB", json_schema_extra={"example": 2048})
    state: str = Field(..., description="starting, running, or claimed (a start in flight)",
                       json_schema_extra={"example": "running"})
    size_class: str = Field(default="", description="Its size class", json_schema_extra={"example": "large"})
    package: str = Field(default="", description="The package it runs (bundle or MCP server), if any",
                         json_schema_extra={"example": "playwright"})


class SeatBudgetRefusal(BaseModel):
    """A seat refused at the organization's seat budget."""

    at: float = Field(..., description="When, epoch seconds", json_schema_extra={"example": 1794227813.4})
    role: str = Field(..., description="The refused seat's role", json_schema_extra={"example": "mcp_server"})
    what: str = Field(default="", description="The package or skill it was for", json_schema_extra={"example": "playwright"})
    size_class: str = Field(default="", description="Its size class", json_schema_extra={"example": "large"})
    need_mib: int = Field(..., description="The memory it needed, in MiB", json_schema_extra={"example": 2048})
    held_mib: int = Field(..., description="What the organization's seats held then, in MiB", json_schema_extra={"example": 7424})
    budget_mib: int = Field(..., description="The budget then, in MiB", json_schema_extra={"example": 8192})
    valkey_class: str = Field(default="", description="The organization's Valkey's class then", json_schema_extra={"example": "xsmall"})


class SeatBudgetResponse(BaseModel):
    """An organization's seat budget: the class memory its running seats may hold at once, and what holds it now."""

    tenant_id: str = Field(..., description="The organization", json_schema_extra={"example": "acme"})
    budget_mib: int = Field(..., description="The budget in force, in MiB: the plan or the admin's lower limit",
                            json_schema_extra={"example": 16384})
    plan_gib: int = Field(..., description="The operator's plan, in GiB", json_schema_extra={"example": 16})
    limit_gib: int = Field(..., description="The organization admin's lower limit, in GiB; 0 for none",
                           json_schema_extra={"example": 0})
    held_mib: int = Field(..., description="What its starting and running seats hold now, in MiB",
                          json_schema_extra={"example": 7424})
    fixed_mib: Optional[int] = Field(default=None, description=(
        "What its seats that always run hold when all run, in MiB; None while its Valkey sleeps"),
        json_schema_extra={"example": 9472})
    fixed: Optional[Dict[str, int]] = Field(default=None, description=(
        "That by part: worker, media, device_broker, valkey and bundle:<id>"),
        json_schema_extra={"example": {"worker": 4096, "media": 2048}})
    valkey_class: str = Field(..., description="Its Valkey's class now", json_schema_extra={"example": "xsmall"})
    by_role: Dict[str, int] = Field(default_factory=dict, description="Held memory by role, in MiB",
                                    json_schema_extra={"example": {"worker": 4096, "mcp_server": 2048}})
    by_package: Dict[str, int] = Field(default_factory=dict, description="Held memory by package, in MiB",
                                       json_schema_extra={"example": {"playwright": 2048}})
    seats: List[SeatBudgetSeat] = Field(default_factory=list, description="Each seat that holds the budget now")
    refusals_7d: int = Field(..., description="Seats refused at the budget in the last 7 days (up to 500 counted)",
                             json_schema_extra={"example": 4})
    refusals: List[SeatBudgetRefusal] = Field(default_factory=list, description="The last refusals, newest first (up to 20)")


class PlatformLane(BaseModel):
    """One lane of a platform member: its slot budget, what it runs now, and its peak since the last report."""

    budget: int = 0
    inflight: int = 0
    peak: int = 0


class PlatformMemberRow(BaseModel):
    """A platform member's status row: its heartbeat, lanes, loop lag, memory and platform command check."""

    member: str = Field(description="The member's name", json_schema_extra={"example": "platform-a"})
    worker_id: str = Field(default="", description="Its worker id", json_schema_extra={"example": "platform_a"})
    heartbeat_age_seconds: float = Field(description="Seconds since it last wrote its row; a live member writes every 2 s")
    joined_at: float = Field(default=0.0, description="When it took its member lease (unix time)")
    lanes: Dict[str, PlatformLane] = Field(default_factory=dict, description="wake and control")
    backlog: int = Field(default=0, description="Entries delivered and waiting for a lane slot")
    loop_lag_peak_ms: Optional[float] = Field(default=None, description="Its event loop's worst lag since the last report")
    rss_mib: Optional[float] = Field(default=None, description="Its resident memory")
    commands_ok: Optional[bool] = Field(default=None, description="Every platform command is registered; None before its first check")
    missing_commands: List[str] = Field(default_factory=list)


class PlatformStream(BaseModel):
    """One of the platform role's streams."""

    stream: str = Field(json_schema_extra={"example": "worker.platform:wake"})
    lag: int = Field(description="Entries no member has read yet")
    pending: int = Field(description="Entries delivered to a member and not acknowledged")
    groups: int = Field(description="Consumer groups on the stream")


class PlatformWorkersResponse(Stamped):
    """The platform workers: each member's row and the role's streams."""

    status: str = Field(description="ok, stale, down, degraded or unknown: the freshest member's heartbeat and its command check")
    heartbeat_age_seconds: Optional[float] = None
    members_live: int = 0
    members: List[PlatformMemberRow] = Field(default_factory=list)
    streams: List[PlatformStream] = Field(default_factory=list)


class SeatVerbResponse(Stamped):
    status: str = "success"
    tenant_id: str
    result: Any


# --- requests ---


class SeatEnsureRequest(EnsureSeatOptions):
    """Wake or claim a worker seat; the tenant is the path."""


class SeatReleaseRequest(BaseModel):
    """Release a tenant's seats: to zero, or down to ``keep`` workers."""

    keep: int = Field(default=0, ge=0, description="Worker seats to leave running; 0 releases workers then the organization's MCP server seats", json_schema_extra={"example": 0})
    reason: str = Field(default="operator", description="Recorded on the release", json_schema_extra={"example": "operator"})
    timeout_seconds: int = Field(default=600, ge=30, le=1800, description="Seconds to wait for the release", json_schema_extra={"example": 600})
    include_valkey: bool = Field(
        default=False,
        description="Then put the tenant's own Valkey to sleep, last and with no sleep grace (needs keep 0); the result's valkey says whether it sleeps",
        json_schema_extra={"example": False},
    )
    valkey_wait_seconds: float = Field(
        default=120.0, ge=0.0, le=300.0,
        description="With include_valkey: seconds to keep asking while what a release leaves behind keeps the Valkey up: undrained entries, a busy gateway, or stopped seats whose records read running until the host observation retires them",
        json_schema_extra={"example": 120.0},
    )


class OneSeatReleaseRequest(BaseModel):
    """Release one seat; the seat is the path."""

    reason: str = Field(default="operator", description="Recorded on the release", json_schema_extra={"example": "bench"})
    valkey_wait_seconds: float = Field(
        default=120.0, ge=0.0, le=300.0,
        description="For a tenant's own Valkey: seconds to keep asking while what a release leaves behind keeps the Valkey up: undrained entries, a busy gateway, or stopped seats whose records read running until the host observation retires them",
        json_schema_extra={"example": 120.0},
    )
    timeout_seconds: int = Field(default=600, ge=30, le=1800, description="Seconds to wait for the release", json_schema_extra={"example": 600})


class OneSeatReleaseResponse(Stamped):
    """What releasing one seat did."""

    seat_id: str = Field(description="The seat released", json_schema_extra={"example": "core_a1b2c3d4"})
    tenant_id: str = Field(description="The tenant it serves", json_schema_extra={"example": "acme"})
    role: str = Field(description="worker | mcp_server | workspace | bundle | media | device_broker | valkey", json_schema_extra={"example": "worker"})
    outcome: str = Field(
        description="What happened to the seat's VM or container, as its backend answered, the same for every role: hibernated (its memory kept), stopped (a workspace or tenant Valkey: its compute gone, its volume kept), discarded (nothing kept: a worker or side seat on a host that cannot hibernate, a worker beside the one that keeps the tenant's version, a fresh workspace), or unchanged (a newer ensure of the seat superseded the release)",
        json_schema_extra={"example": "hibernated"},
    )
    changed: bool = Field(description="False when the seat was already released", json_schema_extra={"example": True})
    seconds: float = Field(default=0.0, description="Seconds the release took on the platform worker", json_schema_extra={"example": 2.4})
    valkey: Optional[Dict[str, Any]] = Field(
        default=None,
        description="A tenant's own Valkey only: its sleep. status asleep (the gateway holds its clients and passes over tenants skip it), changed, and waited_s, the seconds spent waiting for undrained entries",
        json_schema_extra={"example": {"status": "asleep", "changed": True, "waited_s": 28.0}},
    )
    result: Dict[str, Any] = Field(default_factory=dict, description="The release's own report (its steps and the host's answer)")


class SeatMoveRequest(BaseModel):
    """Release a tenant and name the seat host where its seats wake next."""

    host_id: str = Field(default="", description="Target seat host; empty picks the least loaded active host", json_schema_extra={"example": "fc-host-2"})
    reason: str = Field(default="operator", description="Recorded on the release")
    push_wait_seconds: float = Field(default=120.0, ge=0.0, le=600.0, description="Seconds to wait for the hosts' pushes of the seats' versions and volumes (they run at once); when one is not in the bucket by then no seat is re-homed")
    timeout_seconds: int = Field(default=900, ge=30, le=1800, description="Seconds to wait for the move")


# --- reads ---


@router.get("/api/v1/seats", response_model=SeatListResponse, dependencies=_PLATFORM, summary="List seats")
async def list_seats_endpoint(
    tenant_id: Optional[str] = Query(default=None),
    host_id: Optional[str] = Query(default=None),
    role: Optional[str] = Query(default=None, description="worker | mcp_server | workspace | bundle | media | device_broker | valkey"),
    state: Optional[str] = Query(default=None, description="starting | running | hibernated | stopped"),
) -> SeatListResponse:
    rows = list_seats(tenant_id=tenant_id, host_id=host_id, role=role, state=state)
    return SeatListResponse(seats=rows, count=len(rows))


@router.get("/api/v1/seats/hosts", response_model=HostListResponse, dependencies=_PLATFORM, summary="List seat hosts")
async def list_hosts_endpoint() -> HostListResponse:
    hosts = hosts_view()
    return HostListResponse(hosts=hosts, count=len(hosts))


@router.get(
    "/api/v1/seats/snapshots", response_model=SnapshotListResponse, dependencies=_PLATFORM, summary="List warm seat snapshots",
    responses={200: {"description": "Copies from the snapshot inventory"}, 403: {"description": "Not an admin"}},
)
async def list_snapshots_endpoint(
    host_id: Optional[str] = Query(default=None, description="A host id; empty string for the bucket's copies"),
    tenant_id: Optional[str] = Query(default=None),
    role: Optional[str] = Query(default=None, description="worker | mcp_server | workspace | bundle"),
    include_gone: bool = Query(default=False, description="Also copies that left in the last 30 days"),
    limit: int = Query(default=500, ge=1, le=5000),
) -> SnapshotListResponse:
    """Warm snapshot versions and where each copy is, from the inventory (no host is called)."""
    rows = snapshots_view(host_id=host_id, tenant_id=tenant_id, role=role, live=None if include_gone else True, limit=limit)
    return SnapshotListResponse(snapshots=rows, count=len(rows))


@router.get(
    "/api/v1/seats/snapshots/summary", response_model=SnapshotSummaryResponse, dependencies=_PLATFORM, summary="Snapshot totals by host and tenant",
    responses={200: {"description": "Live versions and bytes per host, role and tenant"}, 403: {"description": "Not an admin"}},
)
async def snapshot_summary_endpoint() -> SnapshotSummaryResponse:
    """Disk taken by warm snapshots on each host and by each tenant, and the bucket's count."""
    return SnapshotSummaryResponse(**snapshot_summary_view())


@router.get(
    "/api/v1/seats/hosts/{host_id}/drain", response_model=HostDrainResponse, dependencies=_PLATFORM, summary="What draining a host would make cold",
    responses={200: {"description": "The host's versions, and those no other host or the bucket holds"}, 404: {"description": "Unknown host"}},
)
async def host_drain_endpoint(host_id: str) -> HostDrainResponse:
    """The versions only this host holds: their tenants' next wakes are cold if the host is drained, lost or reinstalled."""
    from ....core.distributed.seats.registry import get_seat_registry

    if get_seat_registry().get_host(host_id) is None:
        raise HTTPException(status_code=404, detail=f"seat host {host_id!r} is not registered")
    return HostDrainResponse(**host_drain_view(host_id))


@router.get(
    "/api/v1/seats/platform", response_model=PlatformWorkersResponse, summary="The platform workers", dependencies=_PLATFORM,
    responses={200: {"description": "Each platform member's status row and the role's streams"}, 403: {"description": "Not an admin"}},
)
async def platform_workers_endpoint() -> PlatformWorkersResponse:
    """The platform members (heartbeat, lanes, loop lag, memory, command check) and what waits on the role's streams."""
    import asyncio

    from ....core.workers.platform_member import platform_status, platform_streams

    status, streams = await asyncio.gather(asyncio.to_thread(platform_status), asyncio.to_thread(platform_streams))
    return PlatformWorkersResponse(
        status=status.get("status") or "unknown", heartbeat_age_seconds=status.get("heartbeat_age_seconds"),
        members_live=int(status.get("members_live") or 0), members=status.get("members") or [], streams=streams,
    )


def _host_or_404(host_id: str) -> Host:
    for host in hosts_view():
        if host["host_id"] == host_id:
            return Host(**host)
    raise HTTPException(status_code=404, detail=f"seat host {host_id!r} is not registered")


@router.post(
    "/api/v1/seats/hosts", response_model=Host, status_code=201, dependencies=_PLATFORM, summary="Add or re-address a seat host",
    responses={201: {"description": "The host row as the fleet sees it"}, 403: {"description": "Not an admin"}},
)
async def upsert_host_endpoint(body: HostUpsertRequest) -> Host:
    """Add a Firecracker host to the fleet, or change the URL the platform reaches it at.

    The row's stamp and capacity are filled in by the next reconcile from
    the host's own shelf; its state is what the request says.
    """
    from dataclasses import replace

    from ....core.distributed.seats.registry import SeatHost, get_seat_registry

    registry = get_seat_registry()
    existing = registry.get_host(body.host_id)
    # A re-addressed host keeps its fence, hardware and observed fields.
    base = existing or SeatHost(host_id=body.host_id, agent_url=body.agent_url)
    row = replace(base, agent_url=body.agent_url.rstrip("/"), state=body.state, substrate=body.substrate, updated_at=time.time())
    registry.upsert_host(row, required=True)
    return _host_or_404(body.host_id)


@router.patch(
    "/api/v1/seats/hosts/{host_id}", response_model=Host, dependencies=_PLATFORM, summary="Set a seat host's state",
    responses={200: {"description": "The host row"}, 404: {"description": "Unknown host"}},
)
async def set_host_state_endpoint(host_id: str, body: HostStateRequest) -> Host:
    """``draining`` stops placement on the host; its seats run on until released. ``active`` takes seats again."""
    from ....core.distributed.seats.registry import get_seat_registry

    if get_seat_registry().set_host_state(host_id, body.state) is None:
        raise HTTPException(status_code=404, detail=f"seat host {host_id!r} is not registered")
    return _host_or_404(host_id)


@router.get("/api/v1/seats/{seat_id}", response_model=SeatResponse, dependencies=_PLATFORM, summary="Get a seat")
async def get_seat_endpoint(seat_id: str) -> SeatResponse:
    row = seat_view(seat_id)
    if row is None:
        raise HTTPException(status_code=404, detail=f"No seat {seat_id!r} in the registry")
    return SeatResponse(seat=row)


@router.post(
    "/api/v1/seats/{seat_id}/release", response_model=OneSeatReleaseResponse, dependencies=_PLATFORM, summary="Release one seat",
    responses={200: {"description": "The seat is released (or already was); outcome says how"},
               403: {"description": "Not a platform admin"},
               404: {"description": "No seat of that id in the registry"},
               408: {"description": "The release timed out"},
               409: {"description": "Its role refuses the release now; detail says why"},
               503: {"description": "The release failed; nothing is assumed released"}},
)
async def release_seat_endpoint(
    seat_id: str, request: OneSeatReleaseRequest, principal: Principal = Depends(get_authenticated_principal)
) -> OneSeatReleaseResponse:
    """Release one seat with its role's usual outcome, under its tenant's seat lock: ``core.release_seat``.

    The same paths as the idle release: the tenant's last worker hibernates
    (its quiesce finishes its commands) and another worker is discarded, but
    not while it runs a command; workspace, bundle, media, device broker and MCP server
    seats are released. A seat hibernates where its host keeps memory;
    otherwise a workspace is stopped (its volume kept) and any other seat is
    discarded, and a fresh workspace is always discarded. The tenant's own Valkey
    (``valkey_…``) is put to sleep at once, with no sleep grace, unless
    another seat of the tenant runs, its plan keeps it awake or a hold or
    undrained entries keep it up past ``valkey_wait_seconds``.
    """
    try:
        data = await run_lifecycle_command(
            "core.release_seat", {"seat_id": seat_id, "reason": request.reason, "valkey_wait_seconds": request.valkey_wait_seconds},
            principal, timeout_seconds=request.timeout_seconds, action="seat_release",
        )
    except HTTPException as exc:
        if exc.status_code == 500:  # fail closed: the platform could not say the seat was released
            raise HTTPException(status_code=503, detail=exc.detail)
        raise
    status = str((data or {}).get("status") or "") if isinstance(data, dict) else ""
    if status == "unknown":
        raise HTTPException(status_code=404, detail=data.get("reason") or f"No seat {seat_id!r} in the registry")
    if status == "refused":
        raise HTTPException(status_code=409, detail=data.get("reason") or "refused")
    if status != "released":
        raise HTTPException(status_code=503, detail=f"core.release_seat answered no outcome: {str(data)[:300]}")
    note_platform_action(principal, data.get("tenant_id"))
    extra = {k: v for k, v in data.items() if k not in ("status", "seat_id", "tenant_id", "role", "outcome", "changed", "seconds", "valkey")}
    return OneSeatReleaseResponse(
        seat_id=seat_id, tenant_id=data.get("tenant_id") or "", role=data.get("role") or "",
        outcome=data.get("outcome") or "", changed=bool(data.get("changed")), seconds=float(data.get("seconds") or 0.0),
        valkey=data.get("valkey") if isinstance(data.get("valkey"), dict) else None, result=extra,
    )


@router.get(
    "/api/v1/tenants/{tenant_id}/seats", response_model=TenantSeatsResponse, summary="A tenant's seats",
    responses={200: {"description": "The tenant's seats by role, its idle marker and desired workers"},
               403: {"description": "Neither the platform role nor tenant-admin of this tenant"},
               404: {"description": "No compute domain and no seats"}},
)
async def tenant_seats_endpoint(tenant_id: str, principal: Principal = Depends(get_authenticated_principal)) -> TenantSeatsResponse:
    """A tenant's seats with their live state. A tenant admin sees its own without hosts, snapshots, links, vault leases or the domain record."""
    tid = require_tenant_admin(principal, normalize_tenant_id(tenant_id) or None)
    view = tenant_seats_view(tid)
    if view["domain"] is None and not view["seats"]:
        raise HTTPException(status_code=404, detail=f"Tenant {tid!r} has no compute domain and no seats")
    return TenantSeatsResponse(**(view if is_platform_admin(principal) else redact_for_tenant(view)))


@router.get(
    "/api/v1/tenants/{tenant_id}/seats/budget", response_model=SeatBudgetResponse, summary="An organization's seat budget",
    responses={200: {"description": "The budget, what holds it now by role and package, and the recent refusals"},
               403: {"description": "Neither the platform role nor tenant-admin of this tenant"}},
)
async def tenant_seat_budget_endpoint(tenant_id: str,
                                      principal: Principal = Depends(get_authenticated_principal)) -> SeatBudgetResponse:
    """The class memory the organization's running seats may hold at once against what they hold, and the seats refused
    at it lately. Reading it does not wake an organization whose Valkey sleeps."""
    import asyncio

    from ....core.distributed.seats.seat_budget import budget_view, recent_refusals

    tid = require_tenant_admin(principal, normalize_tenant_id(tenant_id) or None)
    view, week = await asyncio.gather(asyncio.to_thread(budget_view, tid),
                                      asyncio.to_thread(recent_refusals, tid, since=time.time() - 7 * 86400, limit=500))
    return SeatBudgetResponse(**view, refusals_7d=len(week), refusals=week[:20])


# --- verbs ---


async def _tenant_verb(tenant_id: str, command_type: str, payload: Dict[str, Any], principal: Principal, *, timeout_seconds: int, action: str) -> SeatVerbResponse:
    tid = normalize_tenant_id(tenant_id)
    if not tid:
        raise HTTPException(status_code=400, detail="tenant_id is required")
    note_platform_action(principal, tid)
    result = await run_lifecycle_command(command_type, {"tenant_id": tid, **payload}, principal, timeout_seconds=timeout_seconds, action=action)
    return SeatVerbResponse(tenant_id=tid, result=result)


@router.post(
    "/api/v1/tenants/{tenant_id}/seats/ensure", response_model=SeatVerbResponse, summary="Ensure a tenant's seats",
    responses={200: {"description": "A worker seat is listening for the tenant"},
               403: {"description": "Neither the platform role nor tenant-admin of this tenant, or a tenant admin naming a seat"},
               408: {"description": "The ensure timed out"}},
)
async def ensure_tenant_seats_endpoint(
    tenant_id: str, request: SeatEnsureRequest, principal: Principal = Depends(get_authenticated_principal)
) -> SeatVerbResponse:
    """Wake or claim a worker seat: ``core.ensure_tenant_seat``.

    A tenant admin ensures its own tenant's seats and may not name a seat.
    """
    tid = require_tenant_admin(principal, normalize_tenant_id(tenant_id) or None)
    if not is_platform_admin(principal) and request.worker_id:
        raise HTTPException(status_code=403, detail="Naming a seat needs the platform role")
    return await _tenant_verb(
        tid, "core.ensure_tenant_seat", request.model_dump(), principal,
        timeout_seconds=request.timeout_seconds, action="tenant_seats_ensure",
    )


@router.post(
    "/api/v1/tenants/{tenant_id}/seats/release", response_model=SeatVerbResponse, dependencies=_PLATFORM, summary="Release a tenant's seats",
    responses={200: {"description": "The release's report; with include_valkey its valkey says whether the Valkey sleeps"},
               403: {"description": "Not a platform admin"},
               408: {"description": "The release timed out"},
               422: {"description": "include_valkey with keep above 0"}},
)
async def release_tenant_seats_endpoint(
    tenant_id: str, request: SeatReleaseRequest, principal: Principal = Depends(get_authenticated_principal)
) -> SeatVerbResponse:
    """To zero (one worker hibernated where its host can, the rest discarded, then its MCP server seats) or down to ``keep``: ``core.release_tenant_seats``.

    ``include_valkey`` then puts the tenant's own Valkey to sleep, last and
    with no sleep grace; it needs ``keep`` 0.
    """
    if request.include_valkey and request.keep:
        raise HTTPException(status_code=422, detail="include_valkey releases to zero: keep must be 0")
    payload: Dict[str, Any] = {"keep": request.keep, "reason": request.reason}
    if request.include_valkey:
        payload.update(include_valkey=True, valkey_wait_seconds=request.valkey_wait_seconds)
    return await _tenant_verb(
        tenant_id, "core.release_tenant_seats", payload, principal,
        timeout_seconds=request.timeout_seconds, action="tenant_seats_release",
    )


@router.post("/api/v1/tenants/{tenant_id}/seats/move", response_model=SeatVerbResponse, dependencies=_PLATFORM, summary="Move a tenant's seats to another host")
async def move_tenant_seats_endpoint(
    tenant_id: str, request: SeatMoveRequest, principal: Principal = Depends(get_authenticated_principal)
) -> SeatVerbResponse:
    """Release the tenant, push its versions and volumes to the bucket, and re-home its records to the target host, all of them or none (``not_moved``): ``core.move_tenant_seats``."""
    return await _tenant_verb(
        tenant_id, "core.move_tenant_seats",
        {"host_id": request.host_id, "reason": request.reason, "push_wait_seconds": request.push_wait_seconds}, principal,
        timeout_seconds=request.timeout_seconds, action="tenant_seats_move",
    )


__all__ = ["router"]
