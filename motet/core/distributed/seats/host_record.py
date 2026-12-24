"""
Motet - Seat host record: the fleet's hosts in Postgres

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-17

Description:
    The durable half of each seat host's row (``catalog.seat_hosts``): its
    id, the URL the platform reaches its agent at, the operator's state,
    the fence, and the hardware its agent reports. The seat registry in
    Valkey stays the live copy every placement reads; this record is what
    that copy is rebuilt from when Valkey loses it, and what capacity
    reports read. The host's observed state (capacity, stamp, silence) is
    not recorded: the next reconcile refills it.

    ``SeatRegistry.upsert_host`` writes a row here whenever a durable field
    changes. ``rebuild_seat_hosts`` (the platform worker's
    ``imf.catalog.project``) runs when the sentinel
    ``motet:catalog:projected:seat_hosts`` is missing: it writes a Valkey
    row for each recorded host Valkey lacks, records each Valkey host the
    record lacks, then sets the sentinel.

Dependencies:
    - motet.core.records: the catalog pool (``CatalogTable``), ``jsonb``, ``RecordSlot``,
      ``rebuild_once`` (one platform member rebuilds, under ``lock:platform:kv_rebuild:seat_hosts``)
    - motet.core.distributed.seats.registry: ``SeatHost`` and the live registry the rebuild fills

Usage:
    from motet.core.distributed.seats.host_record import get_seat_host_record, rebuild_seat_hosts
    get_seat_host_record().list()
    rebuild_seat_hosts(redis, registry, get_seat_host_record())

Notes:
    - Only the API, the platform worker and vault-init hold the catalog
      URL; elsewhere ``SeatRegistry`` skips the record (``CatalogUnavailable``).
    - A host is deleted only by ``SeatRegistry.forget_host``, here before
      Valkey. If its Valkey row outlives that, a rebuild may record the host
      again; the reconcile that removes it runs again two minutes later.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

import structlog

from motet.core.distributed.tenant_keys import product_key
from motet.core.records.catalog import CatalogTable
from motet.core.records.postgres import jsonb
from motet.core.records.slot import RecordSlot

logger = structlog.get_logger(__name__)

SENTINEL_KEY = product_key("catalog:projected:seat_hosts")


@dataclass(frozen=True)
class SeatHostRow:
    """A host's durable fields: what survives Valkey."""

    host_id: str
    agent_url: str
    state: str
    fence: bool = False
    hardware: Dict[str, Any] = field(default_factory=dict)


class SeatHostRecord:
    """The hosts the fleet knows, as the record holds them."""

    def get(self, host_id: str) -> Optional[SeatHostRow]: raise NotImplementedError
    def put(self, row: SeatHostRow) -> None: raise NotImplementedError
    def delete(self, host_id: str) -> None: raise NotImplementedError
    def list(self) -> List[SeatHostRow]: raise NotImplementedError


def _row(found: Any) -> SeatHostRow:
    host_id, agent_url, state, fence, hardware = found
    return SeatHostRow(host_id=str(host_id), agent_url=str(agent_url), state=str(state), fence=bool(fence),
                       hardware=dict(hardware or {}))


class PostgresSeatHostRecord(CatalogTable, SeatHostRecord):
    """``catalog.seat_hosts`` through the catalog login."""

    _COLUMNS = "host_id, agent_url, state, fence, hardware"

    def get(self, host_id: str) -> Optional[SeatHostRow]:
        def _fn(cur: Any) -> Optional[SeatHostRow]:
            cur.execute(f"SELECT {self._COLUMNS} FROM catalog.seat_hosts WHERE host_id = %s", (host_id,))
            found = cur.fetchone()
            return _row(found) if found else None

        return self.pool.run("seat_host_get", _fn)

    def put(self, row: SeatHostRow) -> None:
        def _fn(cur: Any) -> None:
            cur.execute(
                "INSERT INTO catalog.seat_hosts (host_id, agent_url, state, fence, hardware) VALUES (%s, %s, %s, %s, %s) "
                "ON CONFLICT (host_id) DO UPDATE SET agent_url = EXCLUDED.agent_url, state = EXCLUDED.state, "
                "fence = EXCLUDED.fence, hardware = EXCLUDED.hardware, updated_at = now()",
                (row.host_id, row.agent_url, row.state, row.fence, jsonb(row.hardware)),
            )

        self.pool.run("seat_host_put", _fn)

    def delete(self, host_id: str) -> None:
        def _fn(cur: Any) -> None:
            cur.execute("DELETE FROM catalog.seat_hosts WHERE host_id = %s", (host_id,))

        self.pool.run("seat_host_delete", _fn)

    def list(self) -> List[SeatHostRow]:
        def _fn(cur: Any) -> List[SeatHostRow]:
            cur.execute(f"SELECT {self._COLUMNS} FROM catalog.seat_hosts ORDER BY host_id")
            return [_row(found) for found in cur.fetchall()]

        return self.pool.run("seat_host_list", _fn)


record_slot: RecordSlot[SeatHostRecord] = RecordSlot(PostgresSeatHostRecord)
get_seat_host_record = record_slot.get


def _rebuild(registry: Any, record: SeatHostRecord) -> Dict[str, Any]:
    from motet.core.distributed.seats.registry import SeatHost

    recorded = {row.host_id: row for row in record.list()}
    live = {host.host_id: host for host in registry.list_hosts()}
    restored: List[str] = []
    for host_id, row in sorted(recorded.items()):
        if host_id in live:
            continue
        registry.upsert_host(
            SeatHost(host_id=row.host_id, agent_url=row.agent_url, state=row.state, fence=row.fence, hardware=dict(row.hardware)),
        )
        restored.append(host_id)
    recorded_now: List[str] = []
    for host_id, host in sorted(live.items()):
        if host_id in recorded:
            continue
        record.put(SeatHostRow(host_id=host.host_id, agent_url=host.agent_url, state=host.state, fence=host.fence,
                               hardware=dict(host.hardware)))
        recorded_now.append(host_id)
    if restored or recorded_now:
        logger.info("seat_hosts_rebuilt", restored=restored, recorded=recorded_now)
    return {"status": "rebuilt", "restored": restored, "recorded": recorded_now}


def rebuild_seat_hosts(redis: Any, registry: Any, record: SeatHostRecord, *, force: bool = False) -> Dict[str, Any]:
    """Put back the hosts Valkey lost and record the hosts the record lacks, once per lost sentinel.

    ``force`` rebuilds now and sets the sentinel, without the lease.
    """
    if force:
        report = _rebuild(registry, record)
        redis.set(SENTINEL_KEY, "1")
        return report
    from motet.core.records.rebuild import rebuild_lock_key, rebuild_once

    report = rebuild_once(redis, SENTINEL_KEY, rebuild_lock_key("seat_hosts"), lambda: _rebuild(registry, record),
                          label="seat_hosts")
    return report if report is not None else {"status": "current"}


__all__ = [
    "PostgresSeatHostRecord", "SENTINEL_KEY", "SeatHostRecord", "SeatHostRow", "get_seat_host_record",
    "rebuild_seat_hosts", "record_slot",
]
