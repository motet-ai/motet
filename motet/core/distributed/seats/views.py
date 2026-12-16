"""
Motet - Seat views: what the operator surfaces show

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-20


Description:
    The read side of the seat surfaces, shared by the API, the CLI
    (through the API) and Manage. Every view is the seat registry (intent)
    joined with the host observation the reconcile cached (``SeatRegistry
    .host_observation``) and, for a tenant, its domain record, idle marker
    and roster. Nothing here talks to a host: the API process holds no host
    token, and the reconcile already asked the host two minutes ago.

    ``observed`` on a seat row is ``running``, ``missing`` or ``unknown``
    for a seat the registry says is up, and ``hibernated`` for one it says
    is on the shelf. ``unknown`` means the observation is absent or stale;
    it is never read as "missing".

    Each row also carries ``label``, the name Manage shows for the seat
    (Core, Operator, Media, Bundle, Device broker, MCP server,
    Workspace), and ``live``: the seat's readiness row joined by seat id
    (state, load, the components it serves, heartbeat, version), or None
    when the seat has none (an MCP server, a workspace, a seat
    that is not up). A device broker's row lists the organization's
    devices its relay holds now (``devices``).

    ``redact_for_tenant`` strips what only the platform sees from a tenant
    view (hosts, snapshots, links, the vault lease, the domain record), for
    a tenant admin reading its own seats.

Dependencies:
    - motet.core.distributed.seats.registry: records, the cached host
      observation and ``observed_state``
    - motet.core.distributed.seats.tenant: ``tenant_ready_seats`` (the
      roster) for the tenant view
    - motet.core.tenancy.tenant_domains: the tenant's domain record and its
      effective idle TTL
    - motet.core.distributed.seats.snapshot_record: the snapshot inventory
    - motet.core.distributed.worker_readiness: the live rows joined by seat id
    - motet.core.devices: the device broker's online devices (presence, registry)

    The snapshot views read the inventory (``catalog.seat_snapshots``),
    never a host: ``snapshots_view`` lists copies; ``snapshot_summary_view``
    sums them per host (the bucket counted apart) and per tenant;
    ``host_drain_view`` names the versions on a host that no other host and
    not the bucket holds, so draining or reinstalling that host would make
    those tenants' next wakes cold.

Usage:
    from motet.core.distributed.seats.views import list_seats, seat_view, tenant_seats_view, hosts_view
    from motet.core.distributed.seats.views import snapshots_view, snapshot_summary_view, host_drain_view
    from motet.core.distributed.seats.views import redact_for_tenant, seat_label

Notes:
    - Every function takes optional ``registry`` and ``now`` so callers and
      tests pin both; a host observation is fetched once per host per call.
      The seat views also take ``live`` (readiness rows by worker id); the
      roster is read once per call when it is omitted.
    - ``list_seats`` sorts newest first; ``seat_view`` adds ``owned`` (the
      seats it owns); ``hosts_view`` ensures the default host exists
      and reports ``observation_fresh`` against ``OBSERVATION_FRESH_SECONDS``.
    - ``tenant_seats_view`` returns ``idle_ttl_seconds=None`` for a tenant
      the sweep never releases and lets a roster read error propagate: an
      error is the caller's to report, not zero workers.
    - Consumer: ``motet.interfaces.api.v1.seats``.
"""

from __future__ import annotations

import time
from typing import Any, Dict, List, Optional

from motet.core.distributed.seats.registry import STATE_RUNNING, SeatRecord, SeatRegistry, get_seat_registry
from motet.core.distributed.tenant_keys import normalize_tenant_id


# The name Manage shows for each seat role: the role table's.
from motet.core.distributed.seats.roles import ROLE_LABELS  # noqa: E402
# What a tenant admin's view of its own seats leaves out: where and how the platform runs them.
PLATFORM_ONLY_FIELDS = {
    "host_id": "", "snapshot_host": "", "snapshot_id": "", "snapshot_pushed": False, "link": None, "size_class": "",
    "mem_mib": 0, "generation": 0, "lease_expires_at": 0.0, "lease_hard_expires_at": 0.0, "has_lease": False,
    "run_started_at": 0.0, "wake": "",
}


def seat_label(role: str, tenant_id: str) -> str:
    """The name Manage shows for a seat: its role's, and Operator for the staff organization's chat seats."""
    from motet.core.distributed.tenant_keys import OPERATOR_TENANT_ID

    if role == "worker" and tenant_id == OPERATOR_TENANT_ID:
        return "Operator"
    return ROLE_LABELS.get(role, role)


def _live_rows() -> Dict[str, Any]:
    """Every readiness row by worker id (a seat's id is its worker id)."""
    from motet.core.distributed.worker_readiness import get_readiness_service

    return get_readiness_service().get_all_workers()


def _live(info: Any, now: float) -> Dict[str, Any]:
    return {
        "state": getattr(info.state, "value", str(info.state)),
        "active_commands": int(info.active_commands or 0),
        "max_concurrency": int(info.max_concurrency or 0),
        "serves": list(info.serves or []),
        "heartbeat_age_seconds": round(max(0.0, now - info.last_heartbeat), 1) if info.last_heartbeat else None,
        "motet_version": info.motet_version,
    }


def _broker_devices(tenant_id: str, now: float) -> List[Dict[str, Any]]:
    """The organization's devices a relay holds now, by name: what its device broker seat links to."""
    from motet.core.devices.presence import online_in_tenant
    from motet.core.devices.registry import DeviceRegistry

    registry = DeviceRegistry()
    devices = []
    for principal_id, device_ids in online_in_tenant(tenant_id, now=now).items():
        for device_id in device_ids:
            record = registry.get(tenant_id, device_id)
            devices.append({"device_id": device_id, "principal_id": principal_id,
                            "device_name": record.device_name if record else ""})
    return sorted(devices, key=lambda d: (d["principal_id"], d["device_name"], d["device_id"]))


def _row(record: SeatRecord, registry: SeatRegistry, observations: Dict[str, Optional[Dict[str, Any]]], now: float,
         live: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    if record.host_id not in observations:
        observations[record.host_id] = registry.host_observation(record.host_id)
    row = record.public_dict()
    row["observed"] = registry.observed_state(record, observations[record.host_id], now=now)
    row["age_seconds"] = round(max(0.0, now - record.updated_at)) if record.updated_at else None
    row["label"] = seat_label(record.role, record.tenant_id)
    info = (live or {}).get(record.seat_id)
    row["live"] = _live(info, now) if info is not None else None
    if record.role == "device_broker":
        row["devices"] = _broker_devices(record.tenant_id, now)
    return row


def redact_for_tenant(view: Dict[str, Any]) -> Dict[str, Any]:
    """A tenant view without what only the platform sees: hosts, snapshots, links, the vault lease, the domain record."""
    def _strip(row: Dict[str, Any]) -> Dict[str, Any]:
        return {**row, **PLATFORM_ONLY_FIELDS, "owned": [_strip(o) for o in row.get("owned") or []]}

    seats = [_strip(row) for row in view["seats"]]
    by_role: Dict[str, List[Dict[str, Any]]] = {}
    for row in seats:
        by_role.setdefault(str(row.get("role") or ""), []).append(row)
    return {**view, "domain": None, "seats": seats, "by_role": by_role}


def list_seats(
    *,
    tenant_id: Optional[str] = None,
    host_id: Optional[str] = None,
    role: Optional[str] = None,
    state: Optional[str] = None,
    registry: Optional[SeatRegistry] = None,
    now: Optional[float] = None,
    live: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """Seat rows with ``observed``, ``label`` and ``live``, newest first."""
    registry = registry or get_seat_registry()
    now = time.time() if now is None else now
    observations: Dict[str, Optional[Dict[str, Any]]] = {}
    tid = normalize_tenant_id(tenant_id) or None
    records = registry.list(tenant_id=tid, host_id=host_id or None, role=role or None, state=state or None)
    live = _live_rows() if live is None else live
    rows = [_row(r, registry, observations, now, live) for r in records]
    rows.sort(key=lambda r: (-(r.get("updated_at") or 0.0), r["seat_id"]))
    return rows


def seat_view(seat_id: str, *, registry: Optional[SeatRegistry] = None, now: Optional[float] = None,
              live: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    """One seat with ``observed`` and the seats it owns."""
    registry = registry or get_seat_registry()
    now = time.time() if now is None else now
    record = registry.get(seat_id)
    if record is None:
        return None
    observations: Dict[str, Optional[Dict[str, Any]]] = {}
    live = _live_rows() if live is None else live
    row = _row(record, registry, observations, now, live)
    row["owned"] = [_row(r, registry, observations, now, live) for r in registry.owned_by(seat_id)]
    return row


def tenant_seats_view(tenant_id: str, *, registry: Optional[SeatRegistry] = None, now: Optional[float] = None,
                      live: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """A tenant's seats by role, its idle marker against its TTL, and desired versus actual workers."""
    from motet.core.distributed.seats.tenant import tenant_ready_seats
    from motet.core.tenancy.tenant_domains import TenantDomainRegistry, effective_idle_ttl_seconds

    registry = registry or get_seat_registry()
    now = time.time() if now is None else now
    tid = normalize_tenant_id(tenant_id)
    domain = TenantDomainRegistry().get_domain(tid)
    rows = list_seats(tenant_id=tid, registry=registry, now=now, live=live)
    by_role: Dict[str, List[Dict[str, Any]]] = {}
    for row in rows:
        by_role.setdefault(str(row.get("role") or ""), []).append(row)
    idle_since = registry.idle_since(tid)
    ttl = effective_idle_ttl_seconds(domain) if domain is not None else None
    ready = tenant_ready_seats(tid)  # the roster; an error here is the caller's to report, not zero workers
    return {
        "tenant_id": tid,
        "domain": domain.to_dict() if domain is not None else None,
        "idle_ttl_seconds": ttl,  # None = never released by the sweep
        "idle_since": idle_since,
        "idle_for_seconds": round(max(0.0, now - idle_since)) if idle_since else None,
        "desired_workers": int(getattr(domain, "desired_workers", 0) or 0) if domain is not None else 0,
        "ready_workers": ready,
        "seats": rows,
        "by_role": by_role,
    }


def hosts_view(*, registry: Optional[SeatRegistry] = None, now: Optional[float] = None) -> List[Dict[str, Any]]:
    """Every host with its cached shelf observation and how many registry seats it should be running."""
    registry = registry or get_seat_registry()
    now = time.time() if now is None else now
    registry.ensure_configured_hosts()
    out: List[Dict[str, Any]] = []
    for host in registry.list_hosts():
        observation = registry.host_observation(host.host_id)
        observed_at = float((observation or {}).get("observed_at") or 0.0)
        intended = registry.list(host_id=host.host_id, state=STATE_RUNNING)
        out.append(
            {
                "host_id": host.host_id,
                "agent_url": host.agent_url,
                "state": host.state,
                "capacity": host.capacity,
                "stamp": host.stamp,
                "updated_at": host.updated_at,
                "silent_since": host.silent_since,
                "fence": host.fence,
                "hardware": host.hardware,
                "substrate": host.substrate,
                "offers": list(host.offers),
                "intended_running": len(intended),
                "observation": observation,
                "observation_age_seconds": round(max(0.0, now - observed_at)) if observed_at else None,
                "observation_fresh": bool(observed_at) and (now - observed_at) <= registry.OBSERVATION_FRESH_SECONDS,
            }
        )
    out.sort(key=lambda h: h["host_id"])
    return out


__all__ = ["hosts_view", "list_seats", "redact_for_tenant", "seat_label", "seat_view", "tenant_seats_view"]


# --- the snapshot inventory ---------------------------------------------------------------------------------------


def _snapshot_dict(row: Any) -> Dict[str, Any]:
    from motet.core.distributed.seats.snapshot_record import BUCKET

    return {
        "snapshot_id": row.snapshot_id, "host_id": row.host_id, "in_bucket": row.host_id == BUCKET,
        "alias": row.alias, "tenant_id": row.tenant_id, "role": row.role, "seat_id": row.seat_id,
        "owner": row.owner, "service_id": row.service_id, "instance_key": row.instance_key,
        # Without the wrapped shelf key the row keeps for a rebuild.
        "fields": {k: v for k, v in row.fields.items() if k != "shelf_key"}, "size_class": row.size_class,
        "size_bytes": row.size_bytes,
        "created_at": row.created_at, "pushed_at": row.pushed_at, "gone_at": row.gone_at,
    }


def _inventory(record: Any = None) -> Any:
    from motet.core.distributed.seats.snapshot_record import get_seat_snapshot_record

    return record or get_seat_snapshot_record()


def snapshots_view(
    *, host_id: Optional[str] = None, tenant_id: Optional[str] = None, role: Optional[str] = None,
    live: Optional[bool] = True, limit: int = 500, record: Any = None,
) -> List[Dict[str, Any]]:
    """Copies of warm snapshot versions, newest first; ``host_id=""`` is the bucket; ``live=None`` includes gone ones."""
    return [_snapshot_dict(row) for row in _inventory(record).list(host_id=host_id, tenant_id=tenant_id, role=role,
                                                                     live=live, limit=limit)]


def snapshot_summary_view(*, record: Any = None) -> Dict[str, Any]:
    """Live copies and bytes per host and role, per tenant (host copies), and the bucket's count."""
    from motet.core.distributed.seats.snapshot_record import BUCKET

    hosts: Dict[str, Dict[str, Any]] = {}
    tenants: Dict[str, Dict[str, Any]] = {}
    bucket = {"count": 0, "tenants": set()}
    for row in _inventory(record).list(live=True):
        if row.host_id == BUCKET:
            bucket["count"] += 1
            bucket["tenants"].add(row.tenant_id)
            continue
        size = int(row.size_bytes or 0)
        host = hosts.setdefault(row.host_id, {"host_id": row.host_id, "count": 0, "bytes": 0, "by_role": {}})
        host["count"] += 1
        host["bytes"] += size
        by_role = host["by_role"].setdefault(row.role, {"count": 0, "bytes": 0})
        by_role["count"] += 1
        by_role["bytes"] += size
        tenant = tenants.setdefault(row.tenant_id, {"tenant_id": row.tenant_id, "count": 0, "bytes": 0, "hosts": set()})
        tenant["count"] += 1
        tenant["bytes"] += size
        tenant["hosts"].add(row.host_id)
    return {
        "hosts": [hosts[h] for h in sorted(hosts)],
        "tenants": [{**t, "hosts": sorted(t["hosts"])} for t in sorted(tenants.values(), key=lambda t: (-t["bytes"], t["tenant_id"]))],
        "bucket": {"count": bucket["count"], "tenants": len(bucket["tenants"])},
    }


def host_drain_view(host_id: str, *, record: Any = None) -> Dict[str, Any]:
    """What a host holds, and the versions on it no other host and not the bucket has (cold wakes if it goes)."""
    rows = _inventory(record).list(live=True)
    elsewhere = {(row.snapshot_id) for row in rows if row.host_id != host_id}
    here = [row for row in rows if row.host_id == host_id]
    only_here = [row for row in here if row.snapshot_id not in elsewhere]
    return {
        "host_id": host_id,
        "count": len(here),
        "bytes": sum(int(row.size_bytes or 0) for row in here),
        "only_here": [_snapshot_dict(row) for row in only_here],
        "only_here_tenants": sorted({row.tenant_id for row in only_here}),
        "safe_elsewhere": len(here) - len(only_here),
    }

