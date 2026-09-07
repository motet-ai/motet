"""
Motet - Async Helpers

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-09-03

Description:
    Run async coroutines from sync worker and command code. On a Taskiq
    command portal this awaits on the worker loop. Otherwise this thread's
    reused loop, or a shared off-portal loop when one is already running.

Dependencies:
    - greenback: portal probe only (imported when checking)
    - motet.core.workers.sync_portal: portal-aware await, imported on first use
    - asyncio: to_thread for sync I/O that has no official async SDK

Usage:
    from motet.core.utils.async_helpers import run_async_safe, run_blocking_io

    async def fetch() -> str:
        return "ok"

    result = run_async_safe(fetch())
    payload = run_blocking_io(urllib.request.urlopen, url).read()

Notes:
    - Sync command bodies keep these helpers; they are not rewritten to await.
    - Gevent / eventlet are not used.
    - ``run_blocking_io`` uses ``asyncio.to_thread`` on a portal so a sync
      call (for example ``ddgs``) does not freeze the worker loop. Official
      async SDKs and Motet Redis helpers must use ``run_async_safe`` /
      ``await_sdk`` instead — ``to_thread`` is the escape hatch for code
      that has no async client, not the default for I/O.
    - Portal helpers are imported lazily so slim siblings (embedding-server)
      can call ``run_blocking_io`` without pulling Redis or the worker package.
"""

from __future__ import annotations

import asyncio
from typing import Any, Callable, Coroutine, TypeVar

_T = TypeVar("_T")


def _has_command_portal() -> bool:
    """True when this stack can ``greenback.await_`` on the Taskiq task."""
    try:
        import greenback

        return bool(greenback.has_portal())
    except Exception:
        return False


def _portal_await(coro: Coroutine[Any, Any, Any]) -> Any:
    from motet.core.workers.sync_portal import portal_await

    return portal_await(coro)


def run_async_safe(coro: Coroutine[Any, Any, Any]) -> Any:
    """
    Run an async coroutine from sync code.

    On a Taskiq command portal this awaits on the worker loop. Otherwise
    this thread's reused loop, or a shared off-portal loop if one is
    already running.

    Args:
        coro: The coroutine to execute

    Returns:
        The result of the coroutine

    Example:
        >>> async def my_async_function():
        ...     return "Hello from async!"
        >>> result = run_async_safe(my_async_function())
    """
    return _portal_await(coro)


def run_blocking_io(fn: Callable[..., _T], *args: Any, **kwargs: Any) -> _T:
    """Run a blocking callable without sticking the Taskiq loop.

    On a command portal this is ``asyncio.to_thread`` so other in-flight
    tasks can run. That pool is the default executor cap — use it only for
    sync libraries with no official async client. Prefer ``run_async_safe``
    / ``await_sdk`` for httpx, provider SDKs, and Motet Redis helpers.
    Without a portal the callable runs on this thread.
    """
    if _has_command_portal():
        return _portal_await(asyncio.to_thread(fn, *args, **kwargs))
    return fn(*args, **kwargs)
