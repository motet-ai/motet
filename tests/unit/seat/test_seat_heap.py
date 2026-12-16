"""
Motet - Seat heap tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-11

Description:
    Unit tests for the seat's heap handling around a snapshot: the quiesce
    freezes the heap so a collection in the restored process leaves the
    snapshot's objects alone, a later quiesce still collects what became
    garbage in between, the worker's quiesce settles the heap before its
    marker, and a long collection is printed on the console.

Dependencies:
    - pytest
    - motet.core.seat.heap
    - motet.core.seat.worker

Usage:
    pytest tests/unit/seat/test_seat_heap.py -q

Notes:
    - The collector's state is process-wide: the seat conftest unfreezes
      the heap and removes the pause log's callback after each test.
"""

from __future__ import annotations

import gc
import weakref

import pytest

from motet.core.seat import heap


class _Node:
    """A tracked object that can sit in a reference cycle."""

    def __init__(self) -> None:
        self.other: object = None


def _cycle() -> "weakref.ref[_Node]":
    a, b = _Node(), _Node()
    a.other, b.other = b, a
    return weakref.ref(a)


def test_a_collection_after_the_settle_leaves_the_snapshots_objects_alone() -> None:
    """What the snapshot holds is frozen: the restored process's collections do not walk it."""
    held = [_Node() for _ in range(2000)]
    lines: list[str] = []
    report = heap.settle_heap_for_snapshot(lines.append)
    assert report["frozen"] >= len(held)
    assert gc.get_freeze_count() >= len(held)  # frozen objects still die by reference count, so not an exact match
    assert lines == [
        f"HEAP_SETTLED frozen={report['frozen']} collected={report['collected']} seconds={report['seconds']:.3f}"
    ]
    # What a collection walks now is what was allocated since, not the heap.
    walked = len(gc.get_objects())
    assert walked < report["frozen"] / 10


def test_the_settle_collects_garbage_before_it_freezes() -> None:
    ref = _cycle()
    assert ref() is not None  # only a collection frees a cycle
    report = heap.settle_heap_for_snapshot(lambda _line: None)
    assert ref() is None
    assert report["collected"] >= 2


def test_the_next_settle_collects_what_became_garbage_while_frozen() -> None:
    """A seat hibernates many times; the frozen set must not keep every dead cycle for ever."""
    a, b = _Node(), _Node()
    a.other, b.other = b, a
    ref = weakref.ref(a)
    heap.settle_heap_for_snapshot(lambda _line: None)
    del a, b
    gc.collect()
    assert ref() is not None  # frozen: this collection did not look at it
    heap.settle_heap_for_snapshot(lambda _line: None)
    assert ref() is None


def test_a_long_collection_is_printed_and_a_short_one_is_not() -> None:
    lines: list[str] = []
    heap.arm_gc_pause_log(lines.append, threshold_seconds=0.0)
    gc.collect()
    assert len(lines) == 1
    assert lines[0].startswith("GC_PAUSE generation=2 seconds=")
    assert " collected=" in lines[0]

    lines.clear()
    heap.arm_gc_pause_log(lines.append, threshold_seconds=3600.0)
    gc.collect()
    assert lines == []


def test_arming_twice_keeps_one_callback_and_disarm_removes_it() -> None:
    before = len(gc.callbacks)
    first = heap.arm_gc_pause_log(lambda _line: None)
    second = heap.arm_gc_pause_log(lambda _line: None)
    assert len(gc.callbacks) == before + 1
    assert first not in gc.callbacks and second in gc.callbacks
    assert heap.disarm_gc_pause_log() is True
    assert len(gc.callbacks) == before
    assert heap.disarm_gc_pause_log() is False


def test_the_worker_quiesce_settles_the_heap_before_its_marker(monkeypatch: pytest.MonkeyPatch) -> None:
    """The host snapshots at the marker, so the heap is frozen by then and the marker stays last."""
    from motet.core.seat import worker as seat_worker

    lines: list[str] = []
    monkeypatch.setattr(seat_worker, "_log", lines.append)
    monkeypatch.setattr(seat_worker, "_mark", lambda line, **_: lines.append(line))
    monkeypatch.setattr(seat_worker.time, "sleep", lambda _s: None)
    monkeypatch.setattr("motet.core.workers.parent_coordinator.shutdown_parent_coordination", lambda worker_id: None)
    monkeypatch.setattr("motet.core.workers.worker_utils.get_worker_id", lambda: "core_w1")
    monkeypatch.setattr("motet.core.distributed.snapshot_state.reset_snapshot_unsafe", lambda: [])
    monkeypatch.setattr("motet.core.workers.event_observer_manager.take_saved_observers", lambda: [])

    seat_worker._quiesce_sockets()

    assert lines[-1] == "QUIESCED sockets_closed"
    assert lines[-2].startswith("HEAP_SETTLED frozen=")
    assert gc.get_freeze_count() > 0
