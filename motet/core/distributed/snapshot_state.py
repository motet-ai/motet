"""
Motet - Snapshot-unsafe state: registered where it lives, dropped in one call

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15


Description:
    A warm snapshot must hold no live socket and no identity a process
    minted for itself: a frozen keep-alive comes back with no NAT state
    behind it, a cached Redis manager dispatches into a dead socket, and
    two clones of one snapshot that share a minted MCP client id fight
    over one consumer group. Enumerating those singletons from the seat
    modules misses every cache added later, so the registration lives
    next to the singleton instead.

    The module that owns a snapshot-unsafe singleton registers its reset
    here, and quiesce calls ``reset_snapshot_unsafe``, then once more after
    its pubsub wait: a thread that touched Valkey in between reopened a
    client, and the second pass drops it and names the live threads
    (``live_thread_names``, logged as ``SNAPSHOT_UNSAFE_REDROPPED``). A reset returns
    True when it dropped something, so the seat log shows what the process
    was actually holding. A reset may be a coroutine function (a pool to
    disconnect). Failures are logged and do not stop the others: a dead
    socket is the case this exists for.

    ``tests/unit/distributed/test_snapshot_state.py`` keeps a module-level
    singleton in a Redis-touching module from going unregistered without a
    stated reason.

Dependencies:
    - logging (stdlib): this module has no Motet imports at load so any
      module can register at import time
    - motet.core.utils.async_helpers: ``run_async_safe`` for the sync entry
      point, imported at call time

Usage:
    from motet.core.distributed.snapshot_state import register_snapshot_unsafe

    def _drop_for_snapshot() -> bool:
        global _thing
        thing, _thing = _thing, None
        return thing is not None

    register_snapshot_unsafe("thing", _drop_for_snapshot)

Notes:
    - Registering a name again replaces its reset; ``registered()`` lists
      names in registration order.
    - Callers: the worker seat's ``_quiesce_sockets`` (sync) and the MCP
      server seat's ``quiesce`` (``areset_snapshot_unsafe`` on its loop);
      each logs the names that dropped.
"""

from __future__ import annotations

import inspect
import logging
from typing import Any, Callable, Dict, List

logger = logging.getLogger(__name__)

Reset = Callable[[], Any]

_resets: Dict[str, Reset] = {}


def register_snapshot_unsafe(name: str, reset: Reset) -> Reset:
    """Register ``reset`` under ``name``; registering a name again replaces it."""
    _resets[name] = reset
    return reset


def registered() -> List[str]:
    """The names registered so far, in registration order."""
    return list(_resets)


async def areset_snapshot_unsafe() -> List[str]:
    """Run every reset; return the names that dropped something."""
    dropped: List[str] = []
    for name, reset in list(_resets.items()):
        try:
            result = reset()
            if inspect.isawaitable(result):
                result = await result
        except Exception as exc:  # one dead socket must not keep the rest frozen in
            # stdlib logger: ``extra`` must not carry a LogRecord attribute such as ``name``
            logger.warning("snapshot_unsafe_reset_failed reset=%s error=%s", name, exc,
                           extra={"reset": name, "reset_error": str(exc)})
            continue
        if result:
            dropped.append(name)
    return dropped


def live_thread_names() -> List[str]:
    """Names of the other live threads: what may have reopened a client after a reset."""
    import threading

    current = threading.current_thread()
    return sorted(t.name for t in threading.enumerate() if t is not current)


def reset_snapshot_unsafe() -> List[str]:
    """``areset_snapshot_unsafe`` from sync code (a golden warm-up, a worker's quiesce)."""
    from motet.core.utils.async_helpers import run_async_safe

    return list(run_async_safe(areset_snapshot_unsafe()))


__all__ = ["areset_snapshot_unsafe", "live_thread_names", "register_snapshot_unsafe", "registered", "reset_snapshot_unsafe"]
