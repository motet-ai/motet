"""
Motet - Records: the process's record of a family

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-05

Description:
    ``RecordSlot`` holds the one record object a process uses for a data
    family (the vault, service accounts, tenants, bundle registries,
    schedules, budgets), built by its factory on first use. Tests install
    an in-memory record with ``set`` and put back what was there with
    ``peek``. A slot whose object holds connections registers itself with
    the snapshot hooks (``register_snapshot_unsafe``): a snapshot empties
    it and closes what it held.

Dependencies:
    - motet.core.workers.concurrency_primitives: WorkerLock
    - motet.core.distributed.snapshot_state: the snapshot hook a slot registers

Usage:
    from motet.core.records.slot import RecordSlot
    record_slot: RecordSlot[ScheduleRecord] = RecordSlot(PostgresScheduleRecord)
    get_schedule_record = record_slot.get
    set_schedule_record = record_slot.set

Notes:
    - A factory that raises leaves the slot empty, so the next use tries
      again (the vault's record when the environment names none).
"""

from __future__ import annotations

from typing import Callable, Generic, Optional, TypeVar

from motet.core.workers.concurrency_primitives import WorkerLock

T = TypeVar("T")


class RecordSlot(Generic[T]):
    """One process-wide object, built on first use."""

    def __init__(self, factory: Callable[[], T]) -> None:
        self._factory = factory
        self._value: Optional[T] = None
        self._lock = WorkerLock()

    def get(self) -> T:
        value = self._value
        if value is None:
            with self._lock:
                if self._value is None:
                    self._value = self._factory()
                value = self._value
        return value

    def set(self, value: Optional[T]) -> None:
        """Install ``value`` (tests); None builds a fresh one on next use."""
        with self._lock:
            self._value = value

    def peek(self) -> Optional[T]:
        """What the slot holds, without building it."""
        return self._value

    def take(self) -> Optional[T]:
        """Empty the slot and return what it held (a snapshot drops it)."""
        with self._lock:
            value, self._value = self._value, None
        return value

    def register_snapshot_unsafe(self, name: str, close: Optional[Callable[[T], None]] = None) -> None:
        """Empty the slot before a snapshot, calling ``close`` on what it held; the next use builds it again."""
        from motet.core.distributed.snapshot_state import register_snapshot_unsafe

        def _drop() -> bool:
            value = self.take()
            if value is not None and close is not None:
                close(value)
            return value is not None

        register_snapshot_unsafe(name, _drop)


__all__ = ["RecordSlot"]
