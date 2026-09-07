"""
Motet SDK - Concurrency primitives (pool-agnostic).

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

When your bundle runs inside the Motet runtime, this module is replaced by the
runtime primitives (same names on asyncio, threads, and fork). Locks stay
threading; WorkerLocal is contextvars.

For async work from sync command code (e.g. httpx.AsyncClient, Playwright), use
run_async_safe(coro). Use run_blocking_io only for sync libraries with no async
client. Do not hold WorkerLock across motet.do, worker_sleep, or run_async_safe.

When the SDK is used standalone (e.g. tests, type checking), this module provides
the same stdlib fallbacks so imports and basic usage work without the runtime.

Usage:
    from motet_sdk.concurrency import (
        WorkerLock, worker_sleep, WorkerExecutor, run_async_safe, run_blocking_io,
    )

    lock = WorkerLock()
    with lock:
        worker_sleep(0.1)

    async def fetch():
        async with httpx.AsyncClient() as client:
            return (await client.get("https://example.com")).json()

    data = run_async_safe(fetch())  # Safe from sync command on all pool types

Dependencies:
    - threading, contextvars, time, concurrent.futures, asyncio (stdlib only)

Notes:
    - In the runtime: motet.core.workers.concurrency_primitives is injected;
      run_async_safe comes from motet.core.utils.async_helpers.
    - High-Concurrency Worker Support.
"""

from __future__ import annotations

import asyncio
import contextvars
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from typing import Any, Callable, Coroutine, Iterator, Optional

# ---------------------------------------------------------------------------
# Fallback implementation (stdlib only). Replaced at runtime by the real module.
# ---------------------------------------------------------------------------


def worker_sleep(seconds: float) -> None:
    """Sleep for the given duration."""
    time.sleep(seconds)


class WorkerLock:
    """Mutual exclusion lock (`threading.Lock` in the runtime and the SDK fallback)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        if timeout < 0:
            return self._lock.acquire(blocking=blocking)
        return self._lock.acquire(blocking=blocking, timeout=timeout)

    def release(self) -> None:
        self._lock.release()

    def __enter__(self) -> WorkerLock:
        self._lock.acquire()
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self._lock.release()

    def locked(self) -> bool:
        return self._lock.locked()


class WorkerRLock:
    """Reentrant lock (`threading.RLock` in the runtime and the SDK fallback)."""

    def __init__(self) -> None:
        self._lock = threading.RLock()

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        if timeout < 0:
            return self._lock.acquire(blocking=blocking)
        return self._lock.acquire(blocking=blocking, timeout=timeout)

    def release(self) -> None:
        self._lock.release()

    def __enter__(self) -> WorkerRLock:
        self._lock.acquire()
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self._lock.release()


class WorkerEvent:
    """Cross-thread event (`threading.Event` in the runtime and the SDK fallback)."""

    def __init__(self) -> None:
        self._event = threading.Event()

    def set(self) -> None:
        self._event.set()

    def clear(self) -> None:
        self._event.clear()

    def wait(self, timeout: Optional[float] = None) -> bool:
        return self._event.wait(timeout=timeout)

    def is_set(self) -> bool:
        return self._event.is_set()


class WorkerSemaphore:
    """Pool-aware semaphore for resource pooling and bounded concurrency."""

    def __init__(self, value: int = 1) -> None:
        self._sem = threading.Semaphore(value)

    def acquire(self, blocking: bool = True, timeout: Optional[float] = None) -> bool:
        return self._sem.acquire(blocking=blocking, timeout=timeout)

    def release(self) -> None:
        self._sem.release()

    @contextmanager
    def __call__(self) -> Iterator[None]:
        self._sem.acquire()
        try:
            yield
        finally:
            self._sem.release()

    def __enter__(self) -> WorkerSemaphore:
        self._sem.acquire()
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self._sem.release()


class WorkerLocal:
    """Task-local storage (`contextvars` in the runtime and the SDK fallback)."""

    def __init__(self) -> None:
        self._var: contextvars.ContextVar[Optional[dict]] = contextvars.ContextVar(
            f"motet_sdk_worker_local_{id(self)}"
        )

    def _mapping(self) -> dict:
        try:
            value = self._var.get()
        except LookupError:
            return {}
        return value if value is not None else {}

    def _replace(self, mapping: dict) -> None:
        self._var.set(mapping)

    def __getattr__(self, name: str) -> Any:
        mapping = self._mapping()
        try:
            return mapping[name]
        except KeyError:
            raise AttributeError(name) from None

    def __setattr__(self, name: str, value: Any) -> None:
        if name.startswith("_"):
            object.__setattr__(self, name, value)
            return
        mapping = dict(self._mapping())
        mapping[name] = value
        self._replace(mapping)

    def __delattr__(self, name: str) -> None:
        mapping = dict(self._mapping())
        try:
            del mapping[name]
        except KeyError:
            raise AttributeError(name) from None
        self._replace(mapping)

    def clear(self) -> None:
        self._replace({})

    def get(self, name: str, default: Any = None) -> Any:
        return self._mapping().get(name, default)

    def set(self, name: str, value: Any) -> None:
        setattr(self, name, value)

    def has(self, name: str) -> bool:
        return name in self._mapping()


class WorkerThread:
    """OS thread wrapper (`threading.Thread` in the runtime and the SDK fallback)."""

    def __init__(
        self,
        target: Callable[..., Any],
        args: tuple = (),
        kwargs: Optional[dict] = None,
        daemon: bool = False,
    ) -> None:
        self.target = target
        self.args = args
        self.kwargs = kwargs or {}
        self.daemon = daemon
        self._thread = threading.Thread(
            target=target,
            args=args,
            kwargs=self.kwargs,
            daemon=daemon,
        )

    def start(self) -> None:
        self._thread.start()

    def join(self, timeout: Optional[float] = None) -> None:
        self._thread.join(timeout=timeout)

    def is_alive(self) -> bool:
        return self._thread.is_alive()


class WorkerExecutor:
    """Concurrent executor (`ThreadPoolExecutor` in the runtime and the SDK fallback)."""

    def __init__(self, max_workers: Optional[int] = None) -> None:
        self.max_workers = max_workers
        self._pool: Optional[ThreadPoolExecutor] = None

    def __enter__(self) -> WorkerExecutor:
        self._pool = ThreadPoolExecutor(max_workers=self.max_workers)
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        if self._pool:
            self._pool.shutdown(wait=True)
            self._pool = None

    def submit(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        if self._pool is None:
            raise RuntimeError("WorkerExecutor not entered - use 'with WorkerExecutor() as executor'")
        return self._pool.submit(fn, *args, **kwargs)

    def map(
        self,
        fn: Callable[..., Any],
        *iterables: Any,
        timeout: Optional[float] = None,
    ) -> Iterator[Any]:
        if self._pool is None:
            raise RuntimeError("WorkerExecutor not entered - use 'with WorkerExecutor() as executor'")
        return self._pool.map(fn, *iterables, timeout=timeout)

    def shutdown(self, wait: bool = True, cancel_futures: bool = False) -> None:
        if self._pool:
            self._pool.shutdown(wait=wait, cancel_futures=cancel_futures)
            self._pool = None


def run_blocking_io(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Run a blocking callable. Runtime uses a thread on a command portal."""
    return fn(*args, **kwargs)


def run_async_safe(coro: Coroutine[Any, Any, Any]) -> Any:
    """
    Run an async coroutine from sync code in a pool-aware way.

    In the runtime and the SDK fallback, runs the coroutine on this thread when
    no loop is running, or on a worker thread with a new loop if one is already
    running (Taskiq worker).

    Usage:
        async def fetch():
            async with httpx.AsyncClient() as client:
                return (await client.get(url)).json()
        data = run_async_safe(fetch())
    """
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    if loop is not None:
        # Already inside an event loop; run in a separate thread with new loop
        def _run() -> Any:
            new_loop = asyncio.new_event_loop()
            asyncio.set_event_loop(new_loop)
            try:
                return new_loop.run_until_complete(coro)
            finally:
                new_loop.close()
                asyncio.set_event_loop(None)

        with ThreadPoolExecutor(max_workers=1) as executor:
            return executor.submit(_run).result()
    new_loop = asyncio.new_event_loop()
    asyncio.set_event_loop(new_loop)
    try:
        return new_loop.run_until_complete(coro)
    finally:
        new_loop.close()
        asyncio.set_event_loop(None)


__all__ = [
    "WorkerLock",
    "WorkerRLock",
    "WorkerEvent",
    "WorkerSemaphore",
    "WorkerLocal",
    "WorkerThread",
    "WorkerExecutor",
    "worker_sleep",
    "run_async_safe",
    "run_blocking_io",
]
