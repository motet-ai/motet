"""
Motet - Seat heap: the garbage collector across a snapshot

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-09-29

Description:
    A seat's Python process is snapshotted with its whole heap and restored
    with none of its memory pages loaded: the guest faults each page in on
    first touch. A full garbage collection walks every tracked object and
    writes to each one's header, so the first one after a restore touches
    the entire heap at once, with the interpreter lock held: every thread
    of the seat stops for the length of that walk.

    ``settle_heap_for_snapshot`` runs at quiesce, before the snapshot
    marker: it collects once and freezes what is left, so collections in
    the restored process cover only what the process allocated after the
    restore. ``arm_gc_pause_log`` prints a console line for any collection
    that holds the process longer than a threshold.

Dependencies:
    - gc (stdlib): collect, freeze, unfreeze, callbacks

Usage:
    from motet.core.seat.heap import arm_gc_pause_log, settle_heap_for_snapshot

    arm_gc_pause_log(_log)               # once per process
    settle_heap_for_snapshot(_log)       # at quiesce, before the marker

Notes:
    - Console lines: ``HEAP_SETTLED frozen=<objects> collected=<objects>
      seconds=<s>`` and ``GC_PAUSE generation=<0-2> seconds=<s>
      collected=<objects>``.
    - Each settle unfreezes first, so cycles that became garbage since the
      last snapshot are collected then and the frozen set does not grow
      with every hibernate.
    - Stdlib only: the seat package is overlaid into a golden and must
      import before the runtime is preloaded.
"""

from __future__ import annotations

import gc
import os
import time
from typing import Any, Callable, Dict, Optional

# A collection that holds the process at least this long is printed.
GC_PAUSE_LOG_S = float(os.environ.get("MOTET_FC_GC_PAUSE_LOG_S") or 0.1)

_pause_callback: Optional[Callable[[str, Dict[str, Any]], None]] = None


def settle_heap_for_snapshot(log: Callable[[str], None]) -> Dict[str, Any]:
    """Collect once and freeze every tracked object; the snapshot is cut after this.

    Returns ``{"frozen", "collected", "seconds"}`` and logs ``HEAP_SETTLED``.
    """
    started = time.perf_counter()
    gc.unfreeze()
    collected = gc.collect()
    gc.freeze()
    report = {
        "frozen": gc.get_freeze_count(),
        "collected": collected,
        "seconds": round(time.perf_counter() - started, 3),
    }
    log(
        f"HEAP_SETTLED frozen={report['frozen']} collected={report['collected']} "
        f"seconds={report['seconds']:.3f}"
    )
    return report


def arm_gc_pause_log(
    log: Callable[[str], None], threshold_seconds: Optional[float] = None
) -> Callable[[str, Dict[str, Any]], None]:
    """Log ``GC_PAUSE`` for each collection that lasts ``threshold_seconds`` or longer.

    Registered once per process; a second call replaces the first callback.
    Returns the callback (``disarm_gc_pause_log`` removes it).
    """
    global _pause_callback
    threshold = GC_PAUSE_LOG_S if threshold_seconds is None else threshold_seconds
    # Collections never nest (the collector skips a collection while one
    # runs), so one slot holds the start of the collection in progress.
    started = [0.0]

    def _on_collection(phase: str, info: Dict[str, Any]) -> None:
        if phase == "start":
            started[0] = time.perf_counter()
            return
        seconds = time.perf_counter() - started[0]
        if seconds >= threshold:
            log(
                f"GC_PAUSE generation={info.get('generation')} seconds={seconds:.3f} "
                f"collected={info.get('collected')}"
            )

    disarm_gc_pause_log()
    gc.callbacks.append(_on_collection)
    _pause_callback = _on_collection
    return _on_collection


def disarm_gc_pause_log() -> bool:
    """Remove the pause log's callback; True when one was registered."""
    global _pause_callback
    callback, _pause_callback = _pause_callback, None
    if callback is None:
        return False
    try:
        gc.callbacks.remove(callback)
    except ValueError:
        return False
    return True


__all__ = [
    "GC_PAUSE_LOG_S",
    "arm_gc_pause_log",
    "disarm_gc_pause_log",
    "settle_heap_for_snapshot",
]
