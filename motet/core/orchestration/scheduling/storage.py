"""
Motet - Schedule Storage

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-14

Description:
    Schedules for the platform: each schedule's row in the record
    (``catalog.schedules``, ``schedule_record``) and when it is next due in
    Valkey (``due``). Stores, reads, lists and deletes schedules, and writes
    the two kinds of change separately: a status change (suspend, resume,
    cancel, expire) and a run's firing state (execution count, last run,
    consecutive failures, last error), so neither overwrites the other.

Dependencies:
    - motet.core.orchestration.scheduling.schedule_record: the record (Postgres)
    - motet.core.orchestration.scheduling.due: the next-due times (Valkey)
    - motet.core.security.encryption_service: the tenant KEK for the sensitive-field envelope
    - motet.core.security.envelope_helper: the envelope (a DEK per row, wrapped by the KEK)

Usage:
    from motet.core.orchestration.scheduling.storage import ScheduleStorage

    storage = ScheduleStorage()
    storage.store_schedule(schedule)                      # row + next-due time
    schedule = storage.retrieve_schedule(schedule_id, tenant_id="acme")
    storage.set_status(schedule_id, ScheduleStatus.PAUSED, only_from=(ScheduleStatus.ACTIVE,))
    storage.record_run(schedule)                          # after a run: counts, last run, last error

Notes:
    - Only platform processes use it (the API and the platform worker): a
      seat's schedule requests are commands the platform worker runs.
    - ``metadata`` and ``last_error`` are
      envelope-encrypted under the tenant's KEK (``envelope_encrypt_bytes``,
      ``_sensitive_envelope`` in the row's fields); ``retrieve_schedule`` and
      ``list_schedules`` take ``decrypt_sensitive=False`` for reads of the
      plaintext fields only.
    - A firing write moves the status only from ``active``: a pause or a
      cancel that landed during the run stands. ``record_run`` answers a
      ``RunRecorded``, true when the row was written, whose ``ended`` says
      this write moved the status, so what follows an end runs once.
    - ``start_failed_again`` makes a schedule that ended ``failed`` active
      with ``consecutive_failures`` at 0, the count cleared first.
    - A listing is paged by the record (``LIMIT`` / ``OFFSET``, newest
      first); ``limit=None`` lists every match.
    - Every row is immediate, delayed or recurring: the table's CHECK
      ``schedules_supported_type`` holds for all of them.
"""


import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, List, Optional, Sequence

import structlog

from ...security.encryption_service import get_encryption_service
from ...security.envelope_helper import envelope_decrypt_json, envelope_encrypt_bytes
from . import due
from .models import ScheduleFilter, ScheduleMetadata, ScheduleStatus
from .schedule_record import ScheduleQuery, ScheduleRecord, ScheduleRow, get_schedule_record

logger = structlog.get_logger(__name__)

# Kept in their own column or in Valkey, never in the row's fields.
_NOT_IN_FIELDS = ("status", "next_execution_at")
# What a run changes.
_FIRING_FIELDS = ("execution_count", "last_execution_at", "consecutive_failures")


def _value(enum_or_text: Any) -> str:
    return str(getattr(enum_or_text, "value", enum_or_text))


@dataclass(frozen=True)
class RunRecorded:
    """What ``record_run`` wrote: true when the row was there; ``ended`` when this write moved its status."""

    written: bool
    ended: bool = False

    def __bool__(self) -> bool:
        return self.written


class ScheduleStorage:
    """Schedules in the record, with their next-due times in Valkey."""

    def __init__(self, *, record: Optional[ScheduleRecord] = None, redis_client: Any = None) -> None:
        self._record = record
        self._redis = redis_client
        self._encryption_service = get_encryption_service()

    @property
    def record(self) -> ScheduleRecord:
        return self._record if self._record is not None else get_schedule_record()

    @property
    def redis(self) -> Any:
        if self._redis is None:
            from ...distributed.redis_manager import get_sync_redis_client

            self._redis = get_sync_redis_client()
        return self._redis

    # --- rows ---

    def store_schedule(self, schedule: ScheduleMetadata) -> bool:
        """Insert the schedule's row and, while it is active, its next-due time."""
        if not schedule.tenant_id:
            raise ValueError(f"schedule {schedule.schedule_id} has no tenant_id")
        fields = self._serialize_schedule(schedule)
        self.record.insert(ScheduleRow(
            schedule_id=schedule.schedule_id, tenant_id=schedule.tenant_id, project_id=schedule.project_id or "",
            created_by=schedule.created_by or "", command_type=schedule.command_type,
            schedule_type=_value(schedule.schedule_type), status=_value(schedule.status),
            created_at=schedule.created_at, fields=fields,
        ))
        if schedule.status == ScheduleStatus.ACTIVE:
            due.set_next(self.redis, schedule.schedule_id, schedule.next_execution_at)
        logger.info("schedule_stored", schedule_id=schedule.schedule_id, tenant_id=schedule.tenant_id,
                    schedule_type=_value(schedule.schedule_type))
        return True

    def retrieve_schedule(
        self, schedule_id: str, *, decrypt_sensitive: bool = True, tenant_id: Optional[str] = None
    ) -> Optional[ScheduleMetadata]:
        """The schedule, or None when there is none (or it is another tenant's than ``tenant_id``).

        With ``decrypt_sensitive=False`` the encrypted envelope is dropped and
        ``metadata`` / ``last_error`` come back empty: for reads of the
        plaintext fields only.
        """
        row = self.record.get(schedule_id)
        if row is None or (tenant_id and row.tenant_id != tenant_id):
            return None
        return self._from_row(row, due.next_at(self.redis, [schedule_id]).get(schedule_id), decrypt_sensitive)

    def list_schedules(
        self,
        filters: Optional[ScheduleFilter] = None,
        *,
        decrypt_sensitive: bool = True,
    ) -> List[ScheduleMetadata]:
        """Schedules matching ``filters``, newest first, one page of them (the record pages)."""
        filters = filters or ScheduleFilter()
        rows = self.record.list(ScheduleQuery(
            tenant_id=filters.tenant_id, project_id=filters.project_id, created_by=filters.created_by,
            schedule_types=[_value(filters.schedule_type)] if filters.schedule_type else None,
            status=_value(filters.status) if filters.status else None,
            limit=filters.limit, offset=filters.offset,
        ))
        nexts = due.next_at(self.redis, [row.schedule_id for row in rows])
        return [self._from_row(row, nexts.get(row.schedule_id), decrypt_sensitive) for row in rows]

    def delete_schedule(self, schedule_id: str, *, tenant_id: Optional[str] = None) -> bool:
        """Delete the schedule (only ``tenant_id``'s, when given)."""
        row = self.record.get(schedule_id)
        if row is None or (tenant_id and row.tenant_id != tenant_id):
            return False
        deleted = self.record.delete(schedule_id)
        due.set_next(self.redis, schedule_id, None)
        logger.info("schedule_deleted", schedule_id=schedule_id, tenant_id=row.tenant_id)
        return deleted

    # --- changes ---

    def set_status(
        self, schedule_id: str, status: ScheduleStatus, *, only_from: Sequence[ScheduleStatus] = (),
        next_execution_at: Optional[datetime] = None,
    ) -> bool:
        """Move a schedule's status (only from ``only_from`` when given); an active one is due at ``next_execution_at``."""
        moved = self.record.set_status(schedule_id, _value(status), only_from=[_value(s) for s in only_from])
        if moved:
            due.set_next(self.redis, schedule_id,
                         next_execution_at if status == ScheduleStatus.ACTIVE else None)
        return moved

    def start_failed_again(self, schedule_id: str, next_execution_at: Optional[datetime]) -> bool:
        """Make a schedule that ended failed active again with no failed runs counted, due at
        ``next_execution_at``; False when it is not failed.

        The count is cleared before the status moves, so no check finds
        an active schedule that is still at its failure limit.
        """
        self.record.update_fields(schedule_id, {"consecutive_failures": 0})
        return self.set_status(schedule_id, ScheduleStatus.ACTIVE, only_from=(ScheduleStatus.FAILED,),
                               next_execution_at=next_execution_at)

    def record_run(self, schedule: ScheduleMetadata, *, status: Optional[ScheduleStatus] = None) -> RunRecorded:
        """Persist a run's firing state from ``schedule``; ``status`` (terminal) applies only to an active schedule.

        ``schedule`` must have been read with its sensitive fields
        decrypted: the envelope is sealed again with its ``last_error``.
        The answer's ``ended`` says this write moved the status to ``status``.
        """
        dumped = schedule.model_dump(mode="json")
        changes = {name: dumped[name] for name in _FIRING_FIELDS}
        changes["_sensitive_envelope"] = self._seal(schedule)
        if status is None:
            return RunRecorded(self.record.update_fields(schedule.schedule_id, changes))
        written, ended = self.record.update_and_move(
            schedule.schedule_id, changes, status=_value(status), only_from=[ScheduleStatus.ACTIVE.value])
        if status != ScheduleStatus.ACTIVE:
            due.set_next(self.redis, schedule.schedule_id, None)
        return RunRecorded(written, ended)

    def set_last_run(self, schedule_id: str, when: datetime) -> bool:
        """Record when a recurring schedule was fired: its next time counts from it."""
        return self.record.update_fields(schedule_id, {"last_execution_at": when.isoformat()})

    def count_live(self, tenant_id: str, *, created_by: Optional[str] = None) -> int:
        """How many of the tenant's schedules (``created_by``'s, when named) count toward the caps
        (``ScheduleRecord.count_live``)."""
        return self.record.count_live(tenant_id, created_by=created_by)

    def set_next(self, schedule_id: str, when: Optional[datetime]) -> None:
        """When the schedule is next due; None takes it off the due set."""
        due.set_next(self.redis, schedule_id, when)

    # --- serialization ---

    def _from_row(self, row: ScheduleRow, next_execution_at: Optional[datetime],
                  decrypt_sensitive: bool) -> ScheduleMetadata:
        data = dict(row.fields)
        if decrypt_sensitive:
            data = self._decrypt_sensitive_fields(data, row.schedule_id)
        else:
            data.pop("_sensitive_envelope", None)
            data["metadata"] = {}
            data["last_error"] = None
        data["status"] = row.status
        data["next_execution_at"] = next_execution_at
        return ScheduleMetadata(**data)

    def _serialize_schedule(self, schedule: ScheduleMetadata) -> Dict[str, Any]:
        """The row's fields: the schedule as JSON, its sensitive fields sealed, status and next-due time left out."""
        data = schedule.model_dump(mode="json")
        for name in _NOT_IN_FIELDS:
            data.pop(name, None)
        return self._encrypt_sensitive_fields(data, schedule.schedule_id)

    def _seal(self, schedule: ScheduleMetadata) -> Dict[str, Any]:
        sealed = self._encrypt_sensitive_fields(
            {"tenant_id": schedule.tenant_id, "metadata": schedule.metadata, "last_error": schedule.last_error},
            schedule.schedule_id,
        )
        return sealed["_sensitive_envelope"]

    def _encrypt_sensitive_fields(self, data: Dict[str, Any], schedule_id: str) -> Dict[str, Any]:
        """Seal metadata and the last error into ``_sensitive_envelope`` under the tenant KEK; clear them in ``data``."""
        tenant_id = data.get("tenant_id")
        if not tenant_id:
            raise ValueError(
                f"Schedule {schedule_id} is missing tenant_id; cannot encrypt sensitive fields"
            )
        sensitive_payload = {
            "metadata": data.get("metadata") or {},
            "last_error": data.get("last_error"),
        }
        sealed = envelope_encrypt_bytes(json.dumps(sensitive_payload).encode("utf-8"), tenant_id,
                                        self._encryption_service, context="schedule")
        data["_sensitive_envelope"] = sealed.envelope
        data["metadata"] = None
        data["last_error"] = None
        return data

    def _decrypt_sensitive_fields(self, data: Dict[str, Any], schedule_id: str) -> Dict[str, Any]:
        """Open ``_sensitive_envelope`` back into metadata and the last error.

        A missing or unopenable envelope raises ``RecordUnreadable``; a KEK
        outage propagates as itself.
        """
        sensitive_payload = envelope_decrypt_json(
            data.pop("_sensitive_envelope", None),
            self._encryption_service,
            context="schedule",
            store="schedule",
            key=schedule_id,
            tenant_id=data.get("tenant_id"),
        )
        data["metadata"] = sensitive_payload.get("metadata") or {}
        data["last_error"] = sensitive_payload.get("last_error")
        return data
