"""
Motet - Idle addresses: a process lets go of the Valkeys it no longer uses

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-23

Description:
    A platform process opens connection pools for each tenant Valkey it
    reaches, by URL. A tenant's URL changes when its Valkey moves to another
    host, and most tenants are quiet most of the time, so ``IdleAddresses``
    notes each use of a URL and, once a minute while anything is used, hands
    the ones not used for ``IDLE_SECONDS`` to its owner's ``drop``. The next
    use of such a tenant opens its pools again.

    The owner forgets the pools and closes their idle connections
    (``close_pools``). A connection in use is never closed: a sync pool closes
    its idle ones under its own lock, and an async pool's are closed on the
    event loop that opened them, ``CLOSE_AFTER_SECONDS`` later, when what
    still held a client at the drop is done with it. An async connection
    freed on another thread would close its socket under that loop.

Dependencies:
    - asyncio: the loop an async pool's connections belong to
    - motet.core.workers.concurrency_primitives: one look at a time

Usage:
    addresses = IdleAddresses(drop)          # drop(url, loop)
    addresses.use(url, is_async=True)        # before each use of the URL's pools

Notes:
    - Used by ``UnifiedRedisManager`` (every client a process hands out) and
      the task broker (``StampedStreamBroker``).
    - An address used by async clients whose loop is not known yet is kept.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Callable, Dict, Iterable, Optional

import structlog

logger = structlog.get_logger(__name__)

#: How long an address goes unused before its pools are dropped: past every periodic pass over tenants.
IDLE_SECONDS = 600.0
#: How often the addresses are looked at.
LOOK_SECONDS = 60.0
#: How long after the drop an async pool's idle connections are closed: past any command under way at the drop.
CLOSE_AFTER_SECONDS = 60.0

Loop = Optional[asyncio.AbstractEventLoop]


def _running_loop() -> Loop:
    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        return None


class IdleAddresses:
    """When each URL was last used, and the drop of those that were not for ``IDLE_SECONDS``."""

    def __init__(self, drop: Callable[[str, Loop], None]) -> None:
        from motet.core.workers.concurrency_primitives import WorkerLock  # at use: the workers package imports the router

        self._drop = drop
        self._used: Dict[str, float] = {}
        self._loops: Dict[str, Loop] = {}  # the URLs async clients use, and the loop they use them on
        self._next_look = time.monotonic() + LOOK_SECONDS
        self._looking = WorkerLock()

    def use(self, url: str, *, is_async: bool) -> None:
        """Note a use of ``url``; the first one a minute drops what is idle."""
        now = time.monotonic()
        self._used[url] = now
        if is_async:
            self._loops[url] = _running_loop() or self._loops.get(url)
        if now >= self._next_look and self._looking.acquire(blocking=False):
            try:
                self._next_look = now + LOOK_SECONDS
                self._look(now - IDLE_SECONDS)
            finally:
                self._looking.release()

    def _look(self, since: float) -> None:
        for url in list(self._used):
            if self._used.get(url, since) > since or (url in self._loops and self._loops[url] is None):
                continue
            # Taken out before it is read: a use noted by another thread meanwhile is either seen here, and the
            # address stays, or noted after, and the pools that thread opens next are watched.
            used = self._used.pop(url)
            if used > since:
                self._used.setdefault(url, used)
                continue
            try:
                self._drop(url, self._loops.pop(url, None))
            except Exception as exc:  # the command that happened to look is not this address's
                logger.warning("idle_address_drop_failed", error=str(exc), error_type=type(exc).__name__,
                               exc_info=True)


def close_pools(sync_pools: Iterable[Any], async_pools: Iterable[Any], loop: Loop) -> None:
    """Close the idle connections of pools nothing hands out any more; one in use closes when its user is done."""
    for pool in _distinct(sync_pools):
        pool.disconnect(inuse_connections=False)
    pools = _distinct(async_pools)
    if pools and loop is not None and loop.is_running():
        asyncio.run_coroutine_threadsafe(_close_later(pools), loop)


async def _close_later(pools: Iterable[Any]) -> None:
    await asyncio.sleep(CLOSE_AFTER_SECONDS)
    for pool in pools:
        try:
            await pool.disconnect(inuse_connections=False)
        except Exception as exc:
            logger.warning("idle_pool_close_failed", error=str(exc), error_type=type(exc).__name__)


def _distinct(pools: Iterable[Any]) -> list[Any]:
    return list({id(pool): pool for pool in pools if pool is not None}.values())


__all__ = ["CLOSE_AFTER_SECONDS", "IDLE_SECONDS", "IdleAddresses", "LOOK_SECONDS", "close_pools"]
