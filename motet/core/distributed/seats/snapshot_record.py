"""
Motet - Seat snapshot inventory: every warm snapshot, where it is, in Postgres

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-22

Description:
    ``catalog.seat_snapshots`` holds one row per copy of a warm snapshot
    version: on a host (``host_id``) or in the bucket (``host_id`` empty).
    A row carries what a wake needs (tenant, role, seat id, owner, service,
    instance key, fields, size class), when the bucket took the version,
    its size, and when the copy went (``gone_at``; gone rows are kept for
    history, then deleted). The seat registry in Valkey stays the live copy
    every wake reads; this is what it is rebuilt from, and what reports
    query.

    Four writers:
    - ``SeatRegistry.record_release(seat, "hibernated")`` records the host's new
      version with the seat's identity (``record_hibernated``).
    - The reconcile (every 2 minutes) brings the inventory to what the
      hosts' shelves and the bucket hold (``sync_inventory``): a copy on a
      shelf or in the bucket without a row gets one; a host that answered
      and no longer has a copy, or a bucket without it, marks it gone;
      pushed versions get ``pushed_at``; gone rows past the retention go.
    - Every change of a volume's seal generations (``shelf_keys``) is set on
      the volume's live rows that hold an earlier one
      (``record_volume_seal``): a release's push and a host's confirm come
      after the release recorded its version.
    - ``rebuild_hibernated`` (the platform worker's ``imf.catalog.project``),
      when the sentinel ``motet:catalog:projected:seat_snapshots`` is
      missing, writes a hibernated record for the newest live version of
      each snapshot alias Valkey has none for, with its volume's latest
      seal generations across all the volume's live rows.

Dependencies:
    - motet.core.records: the catalog pool, ``jsonb``, ``RecordSlot``, ``rebuild_once``
    - motet.core.artifacts.s3_transport: the bucket listing (``MOTET_FC_RUNTIME_S3``)
    - motet.core.distributed.seats.registry: records, aliases, version order

Usage:
    from motet.core.distributed.seats.snapshot_record import get_seat_snapshot_record
    get_seat_snapshot_record().list(host_id="dev-ovh-seat-2", live=True)

Notes:
    - A shelf's warm snapshot is one whose metadata names a tenant; goldens
      are not inventoried.
    - The retention of gone rows is MOTET_SEAT_SNAPSHOT_RETENTION_DAYS (30).
    - A row's ``fields`` carry its seat's wrapped shelf key (``shelf_key``),
      from the record or, for a bucket copy, from the version's manifest, so
      a rebuilt record opens its sealed versions again.
    - A row made from a shelf alone (no registry record) has no seat id or
      instance key; the rebuild writes records only for rows it can wake
      (a seat id, or a worker, side seat or tenant Valkey whose id it can
      derive), and none for a row whose role the platform has no seat for.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field, replace
from typing import Any, Dict, Iterable, List, Optional, Tuple

import structlog

from motet.core.distributed.seats.roles import VOLUME_SEAL_FIELD
from motet.core.distributed.tenant_keys import product_key
from motet.core.records.catalog import CatalogTable
from motet.core.records.postgres import jsonb, string_fields
from motet.core.records.slot import RecordSlot

logger = structlog.get_logger(__name__)

SENTINEL_KEY = product_key("catalog:projected:seat_snapshots")
BUCKET = ""  # host_id of a copy in the bucket
DEFAULT_RETENTION_DAYS = 30

# A shelf's warm kind → the registry's role.
KIND_ROLE = {"tenant": "worker", "mcp_server": "mcp_server", "workspace": "workspace", "bundle": "bundle",
             "media": "media", "device_broker": "device_broker", "valkey": "valkey"}


def retention_seconds() -> float:
    try:
        days = float(os.environ.get("MOTET_SEAT_SNAPSHOT_RETENTION_DAYS") or DEFAULT_RETENTION_DAYS)
    except ValueError:
        days = DEFAULT_RETENTION_DAYS
    return max(1.0, days) * 86400.0


@dataclass(frozen=True)
class SeatSnapshotRow:
    """One copy of one warm snapshot version."""

    snapshot_id: str
    host_id: str
    alias: str
    tenant_id: str
    role: str
    seat_id: str = ""
    owner: str = ""
    service_id: str = ""
    instance_key: str = ""
    fields: Dict[str, str] = field(default_factory=dict)
    size_class: str = ""
    size_bytes: Optional[int] = None
    created_at: float = 0.0
    pushed_at: Optional[float] = None
    gone_at: Optional[float] = None


class SeatSnapshotRecord:
    """The inventory as the reconcile, the rebuild and the reports need it."""

    def put(self, row: SeatSnapshotRow) -> None: raise NotImplementedError
    def list(self, *, host_id: Optional[str] = None, tenant_id: Optional[str] = None, role: Optional[str] = None,
             live: Optional[bool] = True, limit: int = 0) -> List[SeatSnapshotRow]: raise NotImplementedError
    def mark_gone(self, keys: Iterable[Tuple[str, str]], at: float) -> int: raise NotImplementedError
    def mark_pushed(self, snapshot_ids: Iterable[str], at: float) -> int: raise NotImplementedError
    def purge_gone(self, before: float) -> int: raise NotImplementedError
    def raise_volume_seal(self, volume_id: str, seal: str) -> int: raise NotImplementedError


def seal_order(raw: Any) -> Tuple[int, int]:
    """A stored volume seal (``{"gen": confirmed, "pending": going up}``) as a sortable (confirmed, pending).

    Both only rise while a volume lives (a confirm raises the confirmed one,
    a push the pending one), so the larger pair is the later state. An
    unreadable value sorts below every readable one.
    """
    if not raw:
        return 0, 0
    try:
        data = json.loads(raw)
        return max(0, int(data.get("gen") or 0)), max(0, int(data.get("pending") or 0))
    except (TypeError, ValueError, AttributeError):
        return -1, -1


_COLUMNS = ("snapshot_id, host_id, alias, tenant_id, role, seat_id, owner, service_id, instance_key, fields, size_class, "
            "size_bytes, extract(epoch from created_at), extract(epoch from pushed_at), extract(epoch from gone_at)")


def _row(found: Any) -> SeatSnapshotRow:
    (snapshot_id, host_id, alias, tenant_id, role, seat_id, owner, service_id, instance_key, fields, size_class,
     size_bytes, created_at, pushed_at, gone_at) = found
    return SeatSnapshotRow(
        snapshot_id=str(snapshot_id), host_id=str(host_id), alias=str(alias), tenant_id=str(tenant_id), role=str(role),
        seat_id=str(seat_id or ""), owner=str(owner or ""), service_id=str(service_id or ""),
        instance_key=str(instance_key or ""), fields=string_fields(fields or {}), size_class=str(size_class or ""),
        size_bytes=int(size_bytes) if size_bytes is not None else None, created_at=float(created_at or 0.0),
        pushed_at=float(pushed_at) if pushed_at is not None else None,
        gone_at=float(gone_at) if gone_at is not None else None,
    )


class PostgresSeatSnapshotRecord(CatalogTable, SeatSnapshotRecord):
    """``catalog.seat_snapshots`` through the catalog login."""

    def put(self, row: SeatSnapshotRow) -> None:
        """Insert a copy, or bring a known one up to date (identity fields only fill blanks; a gone copy is live again)."""
        def _fn(cur: Any) -> None:
            cur.execute(
                "INSERT INTO catalog.seat_snapshots (snapshot_id, host_id, alias, tenant_id, role, seat_id, owner, "
                "service_id, instance_key, fields, size_class, size_bytes, created_at, pushed_at, gone_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, to_timestamp(%s), to_timestamp(%s), to_timestamp(%s)) "
                "ON CONFLICT (snapshot_id, host_id) DO UPDATE SET "
                "seat_id = COALESCE(NULLIF(EXCLUDED.seat_id, ''), seat_snapshots.seat_id), "
                "owner = COALESCE(NULLIF(EXCLUDED.owner, ''), seat_snapshots.owner), "
                "service_id = COALESCE(NULLIF(EXCLUDED.service_id, ''), seat_snapshots.service_id), "
                "instance_key = COALESCE(NULLIF(EXCLUDED.instance_key, ''), seat_snapshots.instance_key), "
                "fields = CASE WHEN EXCLUDED.fields = '{}'::jsonb THEN seat_snapshots.fields ELSE EXCLUDED.fields END, "
                "size_class = COALESCE(NULLIF(EXCLUDED.size_class, ''), seat_snapshots.size_class), "
                "size_bytes = COALESCE(EXCLUDED.size_bytes, seat_snapshots.size_bytes), "
                "pushed_at = COALESCE(seat_snapshots.pushed_at, EXCLUDED.pushed_at), "
                "gone_at = EXCLUDED.gone_at, updated_at = now()",
                (row.snapshot_id, row.host_id, row.alias, row.tenant_id, row.role, row.seat_id, row.owner,
                 row.service_id, row.instance_key, jsonb(row.fields), row.size_class, row.size_bytes,
                 row.created_at or time.time(), row.pushed_at, row.gone_at),
            )

        self.pool.run("seat_snapshot_put", _fn)

    def list(self, *, host_id: Optional[str] = None, tenant_id: Optional[str] = None, role: Optional[str] = None,
             live: Optional[bool] = True, limit: int = 0) -> List[SeatSnapshotRow]:
        where: List[str] = []
        args: List[Any] = []
        for column, value in (("host_id", host_id), ("tenant_id", tenant_id), ("role", role)):
            if value is not None:
                where.append(f"{column} = %s")
                args.append(value)
        if live is True:
            where.append("gone_at IS NULL")
        elif live is False:
            where.append("gone_at IS NOT NULL")
        sql = f"SELECT {_COLUMNS} FROM catalog.seat_snapshots"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY created_at DESC, snapshot_id, host_id"
        if limit > 0:
            sql += f" LIMIT {int(limit)}"

        def _fn(cur: Any) -> List[SeatSnapshotRow]:
            cur.execute(sql, tuple(args))
            return [_row(found) for found in cur.fetchall()]

        return self.pool.run("seat_snapshot_list", _fn)

    def mark_gone(self, keys: Iterable[Tuple[str, str]], at: float) -> int:
        pairs = list(keys)
        if not pairs:
            return 0

        def _fn(cur: Any) -> int:
            cur.executemany(
                "UPDATE catalog.seat_snapshots SET gone_at = to_timestamp(%s), updated_at = now() "
                "WHERE snapshot_id = %s AND host_id = %s AND gone_at IS NULL",
                [(at, snapshot_id, host_id) for snapshot_id, host_id in pairs],
            )
            return len(pairs)

        return self.pool.run("seat_snapshot_gone", _fn)

    def mark_pushed(self, snapshot_ids: Iterable[str], at: float) -> int:
        ids = sorted({s for s in snapshot_ids if s})
        if not ids:
            return 0

        def _fn(cur: Any) -> int:
            cur.execute(
                "UPDATE catalog.seat_snapshots SET pushed_at = to_timestamp(%s), updated_at = now() "
                "WHERE snapshot_id = ANY(%s) AND pushed_at IS NULL",
                (at, ids),
            )
            return int(cur.rowcount or 0)

        return self.pool.run("seat_snapshot_pushed", _fn)

    def purge_gone(self, before: float) -> int:
        def _fn(cur: Any) -> int:
            cur.execute("DELETE FROM catalog.seat_snapshots WHERE gone_at < to_timestamp(%s)", (before,))
            return int(cur.rowcount or 0)

        return self.pool.run("seat_snapshot_purge", _fn)

    def raise_volume_seal(self, volume_id: str, seal: str) -> int:
        """Set ``seal`` on each live row of the volume that holds an earlier one; rows locked while compared."""
        target = seal_order(seal)

        def _fn(cur: Any) -> int:
            cur.execute(
                "SELECT snapshot_id, host_id, fields->>'volume_seal' FROM catalog.seat_snapshots "
                "WHERE gone_at IS NULL AND fields->>'volume_id' = %s FOR UPDATE",
                (volume_id,),
            )
            behind = [(snapshot_id, host_id) for snapshot_id, host_id, held in cur.fetchall() if seal_order(held) < target]
            if behind:
                cur.executemany(
                    "UPDATE catalog.seat_snapshots SET fields = fields || jsonb_build_object('volume_seal', %s::text), "
                    "updated_at = now() WHERE snapshot_id = %s AND host_id = %s",
                    [(seal, snapshot_id, host_id) for snapshot_id, host_id in behind],
                )
            return len(behind)

        return self.pool.run("seat_snapshot_volume_seal", _fn)


record_slot: RecordSlot[SeatSnapshotRecord] = RecordSlot(PostgresSeatSnapshotRecord)
get_seat_snapshot_record = record_slot.get


# --- the writers ---------------------------------------------------------------------------------------------------


def record_hibernated(record: Any, *, snapshot_record: Optional[SeatSnapshotRecord] = None) -> bool:
    """Record a seat's new version on its host, with the seat's identity; never raises (the reconcile repairs)."""
    from motet.core.distributed.seats.roles import snapshot_alias, snapshot_version_stamp
    from motet.core.records.catalog import CatalogUnavailable

    if not record.snapshot_id or not record.host_id:
        return False
    row = SeatSnapshotRow(
        snapshot_id=record.snapshot_id, host_id=record.host_id, alias=snapshot_alias(record.snapshot_id),
        tenant_id=record.tenant_id or "", role=record.role, seat_id=record.seat_id, owner=record.owner or "",
        service_id=record.service_id or "", instance_key=record.instance_key or "", fields=dict(record.fields or {}),
        size_class=record.size_class or "", created_at=float(snapshot_version_stamp(record.snapshot_id) or time.time()),
    )
    try:
        (snapshot_record or get_seat_snapshot_record()).put(row)
        return True
    except CatalogUnavailable:
        logger.debug("seat_snapshot_record_unavailable", seat_id=record.seat_id)
    except Exception as exc:
        logger.warning("seat_snapshot_record_write_failed", seat_id=record.seat_id, snapshot_id=record.snapshot_id,
                       error=str(exc), error_type=type(exc).__name__)
    return False


def record_volume_seal(volume_id: str, seal: str, *, snapshot_record: Optional[SeatSnapshotRecord] = None) -> int:
    """Bring the volume's live rows up to its seal generations (``raise_volume_seal``); never raises.

    A release records its version before its push raises the volume's
    generation, and a host confirms a generation later still: without this
    the rows a rebuilt registry reads would expect a copy older than the
    bucket's, and the volume would not start.
    """
    from motet.core.records.catalog import CatalogUnavailable

    if not volume_id or not seal:
        return 0
    try:
        return (snapshot_record or get_seat_snapshot_record()).raise_volume_seal(volume_id, seal)
    except CatalogUnavailable:
        logger.debug("seat_snapshot_record_unavailable", volume_id=volume_id)
    except Exception as exc:
        # A rebuild from these rows would refuse the volume's bucket copy until a host confirms it.
        logger.error("volume_seal_record_failed", volume_id=volume_id, seal=seal, error=str(exc),
                     error_type=type(exc).__name__)
    return 0


def warm_snapshots(shelf: Dict[str, Any]) -> List[Dict[str, Any]]:
    """A host's warm snapshots from its ``/shelf``, the fields the inventory keeps (goldens left out)."""
    out: List[Dict[str, Any]] = []
    for snap in shelf.get("snapshots") or []:
        if not isinstance(snap, dict) or not snap.get("tenant_id") or not snap.get("snapshot_id"):
            continue
        out.append({k: snap.get(k) for k in ("snapshot_id", "alias", "kind", "tenant_id", "created_at", "size_class",
                                             "volume_id", "bundle", "pushed", "size_bytes") if k in snap})
    return out


def _row_from_shelf(host_id: str, snap: Dict[str, Any], known: Optional[Any], now: float) -> SeatSnapshotRow:
    from motet.core.distributed.seats.roles import snapshot_alias

    fields: Dict[str, str] = {}
    if snap.get("volume_id"):
        fields["volume_id"] = str(snap["volume_id"])
    if known is not None:
        fields = {**fields, **dict(known.fields or {})}
    return SeatSnapshotRow(
        snapshot_id=str(snap["snapshot_id"]), host_id=host_id,
        alias=str(snap.get("alias") or snapshot_alias(str(snap["snapshot_id"]))),
        tenant_id=str(snap.get("tenant_id") or ""),
        role=(known.role if known is not None else KIND_ROLE.get(str(snap.get("kind") or ""), str(snap.get("kind") or ""))),
        seat_id=known.seat_id if known is not None else "", owner=(known.owner or "") if known is not None else "",
        service_id=(known.service_id or "") if known is not None else "",
        instance_key=(known.instance_key or "") if known is not None else "", fields=fields,
        size_class=str(snap.get("size_class") or (known.size_class if known is not None else "") or ""),
        size_bytes=int(snap["size_bytes"]) if isinstance(snap.get("size_bytes"), (int, float)) else None,
        created_at=float(snap.get("created_at") or now), pushed_at=now if snap.get("pushed") else None,
    )


def _runtime_shelf() -> Optional[Tuple[str, str]]:
    """(bucket, shelf prefix) from ``MOTET_FC_RUNTIME_S3``; None when no runtime bucket is configured."""
    uri = (os.environ.get("MOTET_FC_RUNTIME_S3") or "").strip()
    if not uri.startswith("s3://"):
        return None
    bucket, _, prefix = uri[len("s3://"):].partition("/")
    return bucket, (prefix.rstrip("/") + "/shelf/") if prefix else "shelf/"


def bucket_manifests() -> Optional[Dict[str, str]]:
    """{snapshot_id: manifest key} for every version in the runtime bucket, or None when it cannot be listed."""
    shelf = _runtime_shelf()
    if shelf is None:
        return None
    bucket, shelf_prefix = shelf
    try:
        transport = _bucket_transport(bucket)
        keys = transport.list_keys(shelf_prefix)
    except Exception as exc:
        logger.warning("seat_snapshot_bucket_list_failed", bucket=bucket, prefix=shelf_prefix, error=str(exc),
                       error_type=type(exc).__name__)
        return None
    out: Dict[str, str] = {}
    for key in keys:
        if not key.endswith("/manifest.json"):
            continue
        parts = key[len(shelf_prefix):].split("/")
        if len(parts) == 3:
            out[parts[1]] = key
    return out


def delete_bucket_version(manifest_key: str, *, transport: Any = None) -> int:
    """Delete every object of the version whose manifest is ``manifest_key`` (its directory); how many.

    The manifest goes last, so a delete that fails part way leaves the
    version listed and the next attempt finds it.
    """
    shelf = _runtime_shelf()
    if shelf is None:
        raise RuntimeError("no runtime bucket configured (MOTET_FC_RUNTIME_S3)")
    bucket, shelf_prefix = shelf
    if not manifest_key.startswith(shelf_prefix) or not manifest_key.endswith("/manifest.json"):
        raise ValueError(f"not a shelf version manifest: {manifest_key!r}")
    version_prefix = manifest_key[: -len("manifest.json")]
    transport = transport or _bucket_transport(bucket)
    keys = sorted(transport.list_keys(version_prefix), key=lambda k: k == manifest_key)
    for key in keys:
        transport.delete(key)
    return len(keys)


def _bucket_transport(bucket: str) -> Any:
    from motet.core.artifacts.s3_transport import make_s3_transport
    from motet.core.config import get_config

    return make_s3_transport(get_config(), bucket=bucket)


def _manifest_row(snapshot_id: str, key: str, now: float) -> Optional[SeatSnapshotRow]:
    uri = (os.environ.get("MOTET_FC_RUNTIME_S3") or "").strip()
    bucket = uri[len("s3://"):].partition("/")[0]
    try:
        manifest = json.loads(_bucket_transport(bucket).get(key))
    except Exception as exc:
        logger.warning("seat_snapshot_manifest_read_failed", key=key, error=str(exc))
        return None
    rec = manifest.get("record") if isinstance(manifest.get("record"), dict) else {}
    if not rec.get("tenant_id"):
        return None
    snap = {**rec, "snapshot_id": snapshot_id, "alias": manifest.get("alias") or rec.get("alias"), "pushed": True}
    row = _row_from_shelf(BUCKET, snap, None, now)
    # The wrapped shelf key the version is sealed under: a record rebuilt from this row opens it again.
    from motet.core.distributed.seats.shelf_keys import SHELF_KEY_FIELD, stored_from_seal

    stored = stored_from_seal(manifest.get("sealed"))
    return replace(row, fields={**row.fields, SHELF_KEY_FIELD: stored}) if stored else row


def sync_inventory(
    shelves: Dict[str, List[Dict[str, Any]]],
    *,
    registry: Any,
    snapshot_record: Optional[SeatSnapshotRecord] = None,
    bucket: Optional[Dict[str, str]] = None,
    list_bucket: bool = True,
    now: Optional[float] = None,
) -> Dict[str, Any]:
    """Bring the inventory to what the answering hosts' shelves and the bucket hold.

    ``shelves``: {host_id: warm snapshots} for the hosts that answered this
    pass; a host that did not answer is left as it was. ``bucket``: the
    listing to use; None lists it (``list_bucket``) and skips the bucket
    part when it cannot.
    """
    record = snapshot_record or get_seat_snapshot_record()
    now = time.time() if now is None else now
    live = record.list(live=True)
    by_key = {(row.snapshot_id, row.host_id): row for row in live}
    from motet.core.distributed.seats.registry import STATE_HIBERNATED

    known = {r.snapshot_id: r for r in registry.list(state=STATE_HIBERNATED) if r.snapshot_id}
    added: List[str] = []
    gone: List[Tuple[str, str]] = []
    pushed: List[str] = []
    for host_id, snaps in shelves.items():
        on_shelf = set()
        for snap in snaps:
            snapshot_id = str(snap.get("snapshot_id") or "")
            if not snapshot_id:
                continue
            on_shelf.add(snapshot_id)
            row = by_key.get((snapshot_id, host_id))
            if row is None:
                record.put(_row_from_shelf(host_id, snap, known.get(snapshot_id), now))
                added.append(f"{host_id}:{snapshot_id}")
                continue
            if snap.get("pushed") and row.pushed_at is None:
                pushed.append(snapshot_id)
            if row.size_bytes is None and isinstance(snap.get("size_bytes"), (int, float)):
                record.put(replace(row, size_bytes=int(snap["size_bytes"]), pushed_at=None, gone_at=None))
        gone.extend((row.snapshot_id, row.host_id) for row in live if row.host_id == host_id and row.snapshot_id not in on_shelf)
    listing = bucket if bucket is not None else (bucket_manifests() if list_bucket else None)
    if listing is not None:
        for snapshot_id, key in sorted(listing.items()):
            if (snapshot_id, BUCKET) in by_key:
                continue
            row = _manifest_row(snapshot_id, key, now)
            if row is not None:
                record.put(row)
                added.append(f"bucket:{snapshot_id}")
        pushed.extend(listing)
        gone.extend((row.snapshot_id, BUCKET) for row in live if row.host_id == BUCKET and row.snapshot_id not in listing)
    if gone:
        record.mark_gone(gone, now)
    marked = record.mark_pushed(pushed, now) if pushed else 0
    purged = record.purge_gone(now - retention_seconds())
    report = {"added": added, "gone": [f"{h or 'bucket'}:{s}" for s, h in gone], "pushed": marked, "purged": purged,
              "bucket_listed": listing is not None}
    if added or gone or purged:
        logger.info("seat_snapshots_synced", added=len(added), gone=len(gone), pushed=marked, purged=purged)
    return report


# --- the rebuild -----------------------------------------------------------------------------------------------------


def _alias_key_of(row: SeatSnapshotRow) -> tuple:
    return (row.role, row.tenant_id, row.service_id, row.instance_key, row.fields.get("volume_id", ""))


def _seat_id_for(row: SeatSnapshotRow) -> str:
    """The seat id a rebuilt record takes: the recorded one, else one the role determines."""
    if row.seat_id:
        return row.seat_id
    if row.role == "worker" and row.tenant_id:
        return f"core_rebuilt_{row.snapshot_id[-10:]}"
    from motet.core.distributed.seats.roles import SIDE_SEAT_ROLES, VALKEY_SEAT_ROLE, valkey_seat_id, warm_snapshot_alias

    if row.role == VALKEY_SEAT_ROLE and row.tenant_id:
        return valkey_seat_id(row.tenant_id)

    if row.role in SIDE_SEAT_ROLES and row.alias.startswith(warm_snapshot_alias(row.role, "")):
        return row.alias[len(warm_snapshot_alias(row.role, "")):]
    return ""


def _rank(row: SeatSnapshotRow) -> tuple:
    from motet.core.distributed.seats.registry import snapshot_version_stamp

    return (snapshot_version_stamp(row.snapshot_id), row.host_id != BUCKET, bool(row.seat_id), _neg(row.host_id))


def _neg(text: str) -> tuple:
    """Sorts strings in reverse inside a max(): the smallest host id wins a tie."""
    return tuple(-ord(c) for c in text)


def _with_seal(row: SeatSnapshotRow, seals: Dict[str, str]) -> Dict[str, str]:
    """The row's fields with its volume's latest seal generations."""
    fields = dict(row.fields)
    latest = seals.get(fields.get("volume_id", ""))
    if latest:
        fields[VOLUME_SEAL_FIELD] = latest
    return fields


def _rebuild(registry: Any, record: SeatSnapshotRecord) -> Dict[str, Any]:
    from motet.core.distributed.seats.registry import (
        HOST_STATE_LOST,
        STATE_HIBERNATED,
        SeatRecord,
        _alias_key,
    )

    from motet.core.distributed.seats.roles import SEAT_ROLES

    hosts = {h.host_id: h for h in registry.list_hosts()}
    usable = [h for h in hosts.values() if h.state != HOST_STATE_LOST]
    have = {_alias_key(r) for r in registry.list(state=STATE_HIBERNATED)}
    rows = record.list(live=True)
    pushed_ids = {r.snapshot_id for r in rows if r.pushed_at is not None or r.host_id == BUCKET}
    newest: Dict[tuple, SeatSnapshotRow] = {}
    for row in rows:
        if row.host_id != BUCKET and (row.host_id not in hosts or hosts[row.host_id].state == HOST_STATE_LOST):
            continue
        if row.role not in SEAT_ROLES:
            # A version of a role this build starts no seat of: nothing could wake it.
            continue
        key = _alias_key_of(row)
        best = newest.get(key)
        # Newest version; of its copies a host's over the bucket's, then the one
        # with the seat's recorded identity, then by host id (deterministic).
        if best is None or _rank(row) > _rank(best):
            newest[key] = row
    # A volume's seal generations: the latest any of its live rows holds (a row written before a later push or
    # confirm keeps an earlier one).
    seals: Dict[str, str] = {}
    for row in rows:
        volume_id, held = row.fields.get("volume_id", ""), row.fields.get(VOLUME_SEAL_FIELD, "")
        if volume_id and held and seal_order(held) > seal_order(seals.get(volume_id)):
            seals[volume_id] = held
    restored: List[str] = []
    skipped: List[str] = []
    for key, row in sorted(newest.items(), key=lambda kv: kv[1].snapshot_id):
        if key in have:
            continue
        seat_id = _seat_id_for(row)
        host_id = row.host_id or (sorted(usable, key=lambda h: h.host_id)[0].host_id if usable else "")
        if not seat_id or not host_id or registry.get(seat_id) is not None:
            skipped.append(row.snapshot_id)
            continue
        now = time.time()
        registry.restore_hibernated(SeatRecord(
            seat_id=seat_id, role=row.role, tenant_id=row.tenant_id, host_id=host_id, owner=row.owner,
            service_id=row.service_id, instance_key=row.instance_key, snapshot_host=host_id,
            snapshot_id=row.snapshot_id, snapshot_pushed=row.snapshot_id in pushed_ids, size_class=row.size_class,
            state=STATE_HIBERNATED, created_at=row.created_at or now, updated_at=now, fields=_with_seal(row, seals),
        ))
        restored.append(row.snapshot_id)
    if restored:
        logger.info("seat_snapshots_rebuilt", restored=len(restored), skipped=len(skipped))
    return {"status": "rebuilt", "restored": restored, "skipped": skipped}


def rebuild_hibernated(redis: Any, registry: Any, record: SeatSnapshotRecord, *, force: bool = False) -> Dict[str, Any]:
    """Write the hibernated records Valkey lost from the inventory, once per lost sentinel (``force``: now, no lease)."""
    if force:
        report = _rebuild(registry, record)
        redis.set(SENTINEL_KEY, "1")
        return report
    from motet.core.records.rebuild import rebuild_lock_key, rebuild_once

    report = rebuild_once(redis, SENTINEL_KEY, rebuild_lock_key("seat_snapshots"), lambda: _rebuild(registry, record),
                          label="seat_snapshots")
    return report if report is not None else {"status": "current"}


__all__ = [
    "BUCKET", "KIND_ROLE", "PostgresSeatSnapshotRecord", "SENTINEL_KEY", "SeatSnapshotRecord", "SeatSnapshotRow",
    "bucket_manifests", "delete_bucket_version", "get_seat_snapshot_record", "rebuild_hibernated", "record_hibernated", "record_slot",
    "sync_inventory", "warm_snapshots",
]
