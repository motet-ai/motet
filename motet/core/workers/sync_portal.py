"""
Motet - Sync Command Portal

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-11

Description:
    Lets sync command bodies yield the Taskiq asyncio loop. The process
    task is ``async def`` and opens a greenback portal; ``motet.do`` wait
    and ``run_async_safe`` then ``await`` without occupying a thread-pool
    thread. Callers with no portal await on a reused loop so SDK
    streams stay on one event loop. Non-core commands (a bundle seat's
    forwarding stubs, proxies) run on a dedicated thread pool instead of
    the portal.

Dependencies:
    - greenback: portal so sync functions can await on the running task
    - asyncio: sleep / run_until_complete fallback
    - threading: off-portal loop reuse (thread-local, plus a sticky
      loop when this thread already has a running loop)

Usage:
    async def process_distributed_command(command_data: str):
        return await run_sync_command_with_portal(
            _process_distributed_command_sync, command_data
        )

    # Inside motet.do / run_async_safe:
    if has_command_portal():
        return portal_await(async_blpop(...))

Notes:
    - Bundle commands stay ``def``. Do not convert the SDK to ``await motet.do``.
    - Without a portal (API thread, unit tests) wait stays sync BLPOP.
    - Off-portal ``portal_await`` reuses one loop per thread. If this
      thread already has a running loop, awaits hop to a shared off-portal
      loop so stream create / iterate / close stay together.
    - Command-path Redis helpers use ``portal_call`` so Valkey
      I/O awaits the Taskiq loop. ``get_sync_client()`` stays a real
      redis-py client for off-loop callers.
    - ``portal_run_many`` gathers nested portals on the Taskiq loop; off-loop
      callers keep ``WorkerExecutor``.
    - Non-core commands run on a dedicated executor
      (``MOTET_BUNDLE_THREAD_POOL``), not this portal.
"""

from __future__ import annotations

import asyncio
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Awaitable, Callable, Coroutine, List, Optional, Sequence, Tuple, TypeVar

import structlog

logger = structlog.get_logger(__name__)

_T = TypeVar("_T")

_off_portal_local = threading.local()
_bundle_pool: Optional[ThreadPoolExecutor] = None
_bundle_pool_lock = threading.Lock()
_sticky_lock = threading.Lock()
_sticky_ready = threading.Event()
_sticky_loop: Optional[asyncio.AbstractEventLoop] = None


def _off_portal_thread_loop() -> asyncio.AbstractEventLoop:
    """Reuse one event loop on this thread so streams survive across awaits."""
    loop = getattr(_off_portal_local, "loop", None)
    if loop is None or loop.is_closed():
        loop = asyncio.new_event_loop()
        _off_portal_local.loop = loop
    asyncio.set_event_loop(loop)
    return loop


def _off_portal_sticky_loop() -> asyncio.AbstractEventLoop:
    """Shared loop for off-portal awaits when this thread already has a loop."""
    with _sticky_lock:
        loop = _sticky_loop
        if loop is not None and not loop.is_closed():
            return loop
        _sticky_ready.clear()

        def _run() -> None:
            global _sticky_loop
            created = asyncio.new_event_loop()
            asyncio.set_event_loop(created)
            _sticky_loop = created
            _sticky_ready.set()
            created.run_forever()

        threading.Thread(
            target=_run, name="motet-off-portal-loop", daemon=True
        ).start()
    if not _sticky_ready.wait(timeout=5.0):
        raise RuntimeError("off-portal loop failed to start")
    loop = _sticky_loop
    if loop is None or loop.is_closed():
        raise RuntimeError("off-portal loop failed to start")
    return loop


def has_command_portal() -> bool:
    """True when this stack can ``greenback.await_`` on the Taskiq task."""
    try:
        import greenback

        return bool(greenback.has_portal())
    except Exception:
        return False


def peek_command_placement(command_data: str) -> Tuple[str, str]:
    """Return ``(placement, command_type)`` from transport JSON.

    ``placement`` is ``portal`` or ``bundle_thread``. Core commands
    (``core.*``) stay on the portal. Peek failures stay on the portal so
    deserialize errors keep the existing path.
    """
    command_type = ""
    try:
        transport = json.loads(command_data)
        envelope = transport.get("envelope") if isinstance(transport, dict) else None
        if isinstance(envelope, dict):
            command_type = str(envelope.get("command_type") or "")
    except Exception:
        return ("portal", command_type or "unknown")
    if command_type.startswith("core."):
        return ("portal", command_type or "unknown")
    return ("bundle_thread", command_type or "unknown")


def bundle_thread_pool_size() -> int:
    """Size of the dedicated bundle command executor.

    ``MOTET_BUNDLE_THREAD_POOL`` > 0 is an explicit override. Otherwise the
    pool matches the advertised worker concurrency (``--max-async-tasks`` /
    ``MOTET_WORKER_CONCURRENCY``) so every in-flight slot can hold a bundle
    parent parked in sync BLPOP without starving bundle children of threads
    (a parent waiting on a bundle child in the same pool would otherwise
    deadlock when the pool is full of waiting parents).
    """
    try:
        from motet.core.config import get_config

        configured = int(get_config().bundle_thread_pool)
        if configured > 0:
            return configured
    except Exception:
        pass
    try:
        from motet.core.workers.parent_coordinator import (
            get_worker_concurrency_from_args,
        )

        return max(1, int(get_worker_concurrency_from_args()))
    except Exception:
        return 64


def get_bundle_thread_pool() -> ThreadPoolExecutor:
    """Return the process-wide dedicated executor for bundle command bodies."""
    global _bundle_pool
    with _bundle_pool_lock:
        if _bundle_pool is None:
            size = bundle_thread_pool_size()
            _bundle_pool = ThreadPoolExecutor(
                max_workers=size, thread_name_prefix="motet-bundle"
            )
            logger.info("bundle_thread_pool_created", max_workers=size)
        return _bundle_pool


def reset_bundle_thread_pool_if_resized() -> bool:
    """Drop the bundle executor when the advertised concurrency changed (rebuilt on next use).

    A Firecracker worker seat restored from a warm tenant snapshot can wake
    with a different slot count than the one its pool was built for; a
    smaller pool than slots can deadlock bundle parents (see
    ``bundle_thread_pool_size``). Idle threads of the old pool exit on their own.
    """
    global _bundle_pool
    with _bundle_pool_lock:
        pool = _bundle_pool
        if pool is None or getattr(pool, "_max_workers", None) == bundle_thread_pool_size():
            return False
        _bundle_pool = None
    pool.shutdown(wait=False)
    logger.info("bundle_thread_pool_reset", previous_max_workers=getattr(pool, "_max_workers", None))
    return True


async def run_sync_command_on_bundle_thread(
    sync_fn: Callable[..., _T], *args: Any, **kwargs: Any
) -> _T:
    """Run a sync command body on the dedicated bundle executor (no portal)."""
    loop = asyncio.get_running_loop()
    pool = get_bundle_thread_pool()

    def _call() -> _T:
        return sync_fn(*args, **kwargs)

    return await loop.run_in_executor(pool, _call)


async def run_command_body(
    sync_fn: Callable[..., _T], command_data: str
) -> _T:
    """Place a Taskiq ``imf.commands.process`` body on the portal or bundle pool."""
    placement, command_type = peek_command_placement(command_data)
    logger.debug("command_placement", placement=placement, command_type=command_type)
    if placement == "bundle_thread":
        return await run_sync_command_on_bundle_thread(sync_fn, command_data)
    return await run_sync_command_with_portal(sync_fn, command_data)


async def run_sync_command_with_portal(
    sync_fn: Callable[..., _T], *args: Any, **kwargs: Any
) -> _T:
    """Run a sync command body with a portal for the duration of the call."""
    import greenback

    return await greenback.with_portal_run_sync(sync_fn, *args, **kwargs)


def portal_run_many(
    fn: Callable[..., _T],
    arg_rows: Sequence[Sequence[Any]],
) -> List[Any]:
    """Run ``fn(*row)`` for each row concurrently.

    On a command portal each call gets a nested portal and ``asyncio.gather``
    so the work can await the Taskiq loop. Without a portal this uses
    ``WorkerExecutor``. Exceptions are returned in the result list.
    """
    if not arg_rows:
        return []
    if len(arg_rows) == 1:
        return [_capture_call(fn, *arg_rows[0])]
    if has_command_portal():

        async def _parallel() -> List[Any]:
            return list(
                await asyncio.gather(
                    *[run_sync_command_with_portal(fn, *row) for row in arg_rows],
                    return_exceptions=True,
                )
            )

        return portal_await(_parallel())

    from motet.core.workers.concurrency_primitives import WorkerExecutor

    with WorkerExecutor(max_workers=len(arg_rows)) as executor:
        futures = [executor.submit(fn, *row) for row in arg_rows]
        out: List[Any] = []
        for fut in futures:
            try:
                out.append(fut.result())
            except BaseException as exc:
                if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                    raise
                out.append(exc)
        return out


def _capture_call(fn: Callable[..., _T], *args: Any) -> Any:
    """Run ``fn(*args)``; return the value or a captured exception."""
    try:
        return fn(*args)
    except BaseException as exc:
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
            raise
        return exc


def portal_call(
    async_fn: Callable[[], Awaitable[_T]],
    sync_fn: Callable[[], _T],
) -> _T:
    """Make one call, portal-aware.

    On a command portal, ``async_fn()`` is awaited on the Taskiq loop;
    otherwise ``sync_fn()`` runs (and blocks) on this thread.
    """
    if has_command_portal():
        return portal_await(async_fn())
    return sync_fn()


def portal_await(awaitable: Awaitable[_T]) -> _T:
    """Await *awaitable* on the Taskiq loop when a portal exists.

    Without a portal, run it on this thread's reused loop (no running
    loop) or on the shared off-portal loop (this thread already has one).
    """
    if has_command_portal():
        import greenback

        return greenback.await_(awaitable)
    return _run_awaitable_without_portal(awaitable)


def _run_awaitable_without_portal(awaitable: Awaitable[_T]) -> _T:
    """Run *awaitable* when this stack is not a Taskiq command portal."""
    coro: Coroutine[Any, Any, _T]
    if asyncio.iscoroutine(awaitable):
        coro = awaitable
    else:

        async def _wrap() -> _T:
            return await awaitable

        coro = _wrap()

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return _off_portal_thread_loop().run_until_complete(coro)
    fut = asyncio.run_coroutine_threadsafe(coro, _off_portal_sticky_loop())
    return fut.result()
