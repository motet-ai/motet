"""
Motet - A leaving seat's own work

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-15

Description:
    What a Firecracker worker seat needs to finish its work while it
    leaves. A seat leaving routing (``terminating``) is the only worker its
    tenant has once a release is under way, and the commands it runs still
    send children (a model call, a memory write). Those children come back
    to the seat itself: routing lets a leaving seat take a command routed
    from its own process when no other worker passes, and the seat keeps
    reading its stream after the host asks it to hibernate until no command
    runs in the process. Without that, a child finds no worker and asks
    for a wake, which waits on the tenant's seat lock that the release
    holds while it waits for the drain.

    This module holds the process's count of running commands and whether
    the process is a seat that finishes its own work when it leaves.

Dependencies:
    - motet.core.workers.concurrency_primitives: ``WorkerLock`` for the count

Usage:
    from motet.core.workers import own_work

    own_work.finish_own_work_on_leave()      # the seat's listen loop, once
    with own_work.counting():                # around each command
        ...
    own_work.running_commands()              # the hibernate's finishing wait
    own_work.finishes_own_work()             # routing's leaving-seat fallback

Notes:
    - The count covers the Taskiq command entry (``imf.commands.process``),
      from receipt to the stored outcome, in this process only.
    - Only the Firecracker worker seat's listen loop marks the process. A
      Compose worker that stops does not read its stream again, so it is
      never offered its own children while it leaves.
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import Iterator

import structlog

from motet.core.workers.concurrency_primitives import WorkerLock

logger = structlog.get_logger(__name__)

_lock = WorkerLock()
_state = {"running": 0, "finishes_own_work": False}


@contextmanager
def counting() -> Iterator[None]:
    """Count one command for the duration of the block."""
    with _lock:
        _state["running"] += 1
    try:
        yield
    finally:
        with _lock:
            _state["running"] -= 1
            unbalanced = _state["running"] < 0
            if unbalanced:
                _state["running"] = 0
        if unbalanced:
            logger.error("own_work_count_below_zero", note="a command finished that was never counted")


def running_commands() -> int:
    """The commands running in this process now."""
    with _lock:
        return int(_state["running"])


def finish_own_work_on_leave() -> None:
    """Mark this process as a seat that reads its stream until its own commands finish when it leaves."""
    with _lock:
        _state["finishes_own_work"] = True


def finishes_own_work() -> bool:
    """True when this process is a seat that finishes its own work when it leaves."""
    with _lock:
        return bool(_state["finishes_own_work"])


__all__ = [
    "counting",
    "finish_own_work_on_leave",
    "finishes_own_work",
    "running_commands",
]
