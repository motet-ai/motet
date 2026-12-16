"""
Motet - Schedule record: schedules in Postgres

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-14

Description:
    The system of record for schedules: ``catalog.schedules``, one row per
    schedule. Columns hold what listings filter on (tenant, project, creator,
    command type, schedule type, status, created time); ``fields`` holds the
    rest of the schedule as ``ScheduleStorage`` serializes it, its
    envelope-encrypted sensitive fields included. When a schedule is next
    due is not here: it lives in Valkey (``scheduling.due``).

    Status has its own column and its own writes, so a run's result never
    overwrites a pause or a cancel that landed while it ran: firing writes
    change ``fields`` and move the status only from ``active``.

Dependencies:
    - motet.core.records.catalog: the catalog database pool
    - motet.core.records.postgres: ``jsonb``

Usage:
    from motet.core.orchestration.scheduling.schedule_record import ScheduleRow, get_schedule_record
    record = get_schedule_record()
    record.insert(ScheduleRow(schedule_id=..., tenant_id="acme", ..., fields={...}))
    row = record.get(schedule_id)
    record.set_status(schedule_id, "paused", only_from=("active",))

Notes:
    - Only processes with ``MOTET_CATALOG_DATABASE_URL`` use it: the API and
      the platform worker, which runs every schedule command and tick.
    - Every write that lands (insert, a fire's fields, a status move, a
      delete) publishes ``records_changed(tenant, {"schedules"})`` after it
      commits, so open Schedules pages refresh whoever made the change.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from motet.core.records.catalog import CatalogTable
from motet.core.records.postgres import json_value, jsonb
from motet.core.records.slot import RecordSlot

TABLE = "catalog.schedules"


@dataclass
class ScheduleRow:
    """One schedule: the listing columns, its status, and the rest of its serialized fields."""

    schedule_id: str
    tenant_id: str
    project_id: str
    created_by: str
    command_type: str
    schedule_type: str
    status: str
    created_at: datetime
    fields: Dict[str, Any] = field(default_factory=dict)


@dataclass
class ScheduleQuery:
    """What a listing selects on (None means any; ``schedule_types`` any of them), and the page: newest first, ``limit`` rows from ``offset``."""

    tenant_id: Optional[str] = None
    project_id: Optional[str] = None
    created_by: Optional[str] = None
    schedule_types: Optional[Sequence[str]] = None
    status: Optional[str] = None
    limit: Optional[int] = None
    offset: int = 0


class ScheduleRecord:
    """What ``ScheduleStorage`` needs from the record."""

    def insert(self, row: ScheduleRow) -> None:
        raise NotImplementedError

    def get(self, schedule_id: str) -> Optional[ScheduleRow]:
        raise NotImplementedError

    def list(self, query: ScheduleQuery) -> List[ScheduleRow]:
        raise NotImplementedError

    def update_fields(
        self, schedule_id: str, changes: Dict[str, Any], *, status: Optional[str] = None,
        only_from: Sequence[str] = (),
    ) -> bool:
        """Merge ``changes`` into ``fields``; with ``status``, also move it, but only from ``only_from`` (any when empty)."""
        raise NotImplementedError

    def update_and_move(
        self, schedule_id: str, changes: Dict[str, Any], *, status: str, only_from: Sequence[str] = (),
    ) -> Tuple[bool, bool]:
        """``update_fields`` with a status, answering (written, moved): whether the row was there and whether
        this write moved its status (False when it was in a state outside ``only_from``)."""
        raise NotImplementedError

    def set_status(self, schedule_id: str, status: str, *, only_from: Sequence[str] = ()) -> bool:
        """Move the status, only from ``only_from`` when given; False when the row is missing or in another state."""
        raise NotImplementedError

    def delete(self, schedule_id: str) -> bool:
        raise NotImplementedError

    def count_live(self, tenant_id: str, *, created_by: Optional[str] = None) -> int:
        """How many of the tenant's schedules (``created_by``'s, when named) can still fire and count toward the
        caps: active or paused, and not a bundle's declared schedule (``fields.counted`` false)."""
        raise NotImplementedError


#: The statuses of a schedule that can still fire.
LIVE_STATUSES = ("active", "paused")

_COLUMNS = "schedule_id, tenant_id, project_id, created_by, command_type, schedule_type, status, created_at, fields"


def _row(values: Any) -> ScheduleRow:
    schedule_id, tenant_id, project_id, created_by, command_type, schedule_type, status, created_at, fields = values
    return ScheduleRow(schedule_id=schedule_id, tenant_id=tenant_id, project_id=project_id or "",
                       created_by=created_by or "", command_type=command_type, schedule_type=schedule_type,
                       status=status, created_at=created_at, fields=dict(json_value(fields) or {}))


def _where(query: ScheduleQuery) -> tuple:
    clauses: List[str] = []
    params: List[Any] = []
    for column in ("tenant_id", "project_id", "created_by", "status"):
        value = getattr(query, column)
        if value is not None:
            clauses.append(f"{column} = %s")
            params.append(value)
    if query.schedule_types is not None:
        clauses.append("schedule_type = ANY(%s)")
        params.append(list(query.schedule_types))
    return (" WHERE " + " AND ".join(clauses)) if clauses else "", params


class PostgresScheduleRecord(CatalogTable, ScheduleRecord):
    """``catalog.schedules`` through the catalog login."""

    def insert(self, row: ScheduleRow) -> None:
        def _fn(cur: Any) -> None:
            cur.execute(
                f"INSERT INTO {TABLE} ({_COLUMNS}) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (row.schedule_id, row.tenant_id, row.project_id, row.created_by, row.command_type,
                 row.schedule_type, row.status, row.created_at, jsonb(row.fields)),
            )

        self.pool.run("schedule_insert", _fn)
        _schedules_changed(row.tenant_id)

    def get(self, schedule_id: str) -> Optional[ScheduleRow]:
        def _fn(cur: Any) -> Optional[ScheduleRow]:
            cur.execute(f"SELECT {_COLUMNS} FROM {TABLE} WHERE schedule_id = %s", (schedule_id,))
            found = cur.fetchone()
            return _row(found) if found else None

        return self.pool.run("schedule_get", _fn)

    def list(self, query: ScheduleQuery) -> List[ScheduleRow]:
        where, params = _where(query)
        page = " OFFSET %s"
        if query.limit is not None:
            page = " LIMIT %s OFFSET %s"
            params.append(max(0, int(query.limit)))
        params.append(max(0, int(query.offset)))

        def _fn(cur: Any) -> List[ScheduleRow]:
            cur.execute(f"SELECT {_COLUMNS} FROM {TABLE}{where} ORDER BY created_at DESC, schedule_id{page}", params)
            return [_row(values) for values in cur.fetchall()]

        return self.pool.run("schedule_list", _fn)

    def count_live(self, tenant_id: str, *, created_by: Optional[str] = None) -> int:
        sql = (f"SELECT count(*) FROM {TABLE} WHERE tenant_id = %s AND status = ANY(%s) "
               "AND (fields->>'counted') IS DISTINCT FROM 'false'")
        params: List[Any] = [tenant_id, list(LIVE_STATUSES)]
        if created_by is not None:
            sql += " AND created_by = %s"
            params.append(created_by)

        def _fn(cur: Any) -> int:
            cur.execute(sql, params)
            return int(cur.fetchone()[0])

        return int(self.pool.run("schedule_count_live", _fn))

    def update_fields(
        self, schedule_id: str, changes: Dict[str, Any], *, status: Optional[str] = None,
        only_from: Sequence[str] = (),
    ) -> bool:
        return self._update(schedule_id, changes, status, only_from)[0]

    def update_and_move(
        self, schedule_id: str, changes: Dict[str, Any], *, status: str, only_from: Sequence[str] = (),
    ) -> Tuple[bool, bool]:
        return self._update(schedule_id, changes, status, only_from)

    def _update(self, schedule_id: str, changes: Dict[str, Any], status: Optional[str],
                only_from: Sequence[str]) -> Tuple[bool, bool]:
        def _fn(cur: Any) -> Tuple[Optional[str], bool]:
            with cur.connection.transaction():
                cur.execute(f"UPDATE {TABLE} SET fields = fields || %s, updated_at = now() WHERE schedule_id = %s "
                            "RETURNING tenant_id", (jsonb(changes), schedule_id))
                found = cur.fetchone() if cur.rowcount == 1 else None
                if found is None:
                    return None, False
                moved = status is not None and _move_status(cur, schedule_id, status, only_from) is not None
                return str(found[0]), moved

        tenant_id, moved = self.pool.run("schedule_update_fields", _fn)
        return _schedules_changed(tenant_id), moved

    def set_status(self, schedule_id: str, status: str, *, only_from: Sequence[str] = ()) -> bool:
        return _schedules_changed(self.pool.run("schedule_set_status",
                                                lambda cur: _move_status(cur, schedule_id, status, only_from)))

    def delete(self, schedule_id: str) -> bool:
        def _fn(cur: Any) -> Optional[str]:
            cur.execute(f"DELETE FROM {TABLE} WHERE schedule_id = %s RETURNING tenant_id", (schedule_id,))
            found = cur.fetchone() if cur.rowcount > 0 else None
            return str(found[0]) if found else None

        return _schedules_changed(self.pool.run("schedule_delete", _fn))


def _schedules_changed(tenant_id: Optional[str]) -> bool:
    """Tell the tenant's open pages its schedules changed (after the write committed); whether one was written."""
    if not tenant_id:
        return False
    from motet.core.records.changed import records_changed

    records_changed(tenant_id, {"schedules"})
    return True


def _move_status(cur: Any, schedule_id: str, status: str, only_from: Iterable[str]) -> Optional[str]:
    """Move the status; the schedule's tenant when it moved, else None."""
    allowed = list(only_from)
    if allowed:
        cur.execute(f"UPDATE {TABLE} SET status = %s, updated_at = now() WHERE schedule_id = %s AND status = ANY(%s) "
                    "RETURNING tenant_id", (status, schedule_id, allowed))
    else:
        cur.execute(f"UPDATE {TABLE} SET status = %s, updated_at = now() WHERE schedule_id = %s RETURNING tenant_id",
                    (status, schedule_id))
    found = cur.fetchone() if cur.rowcount == 1 else None
    return str(found[0]) if found else None


record_slot: RecordSlot[ScheduleRecord] = RecordSlot(PostgresScheduleRecord)
get_schedule_record = record_slot.get
set_schedule_record = record_slot.set


__all__ = [
    "PostgresScheduleRecord",
    "ScheduleQuery",
    "ScheduleRecord",
    "ScheduleRow",
    "TABLE",
    "get_schedule_record",
    "record_slot",
    "set_schedule_record",
]
