"""
Motet - Concurrency Primitives

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-09-02

Description:
    Threading concurrency primitives for Motet workers. Public names stay
    stable (WorkerLock, worker_sleep, WorkerExecutor, …) so command and
    bundle code does not branch on pool type. Locks, events, and
    semaphores are always threading. WorkerLocal is contextvars so nested
    portal children on one OS thread stay isolated. Detection reports
    asyncio, threads, or fork for health and logs. Sync command bodies
    keep threading locks; they are not rewritten to asyncio.Lock.

Dependencies:
    - threading: locks, events, threads
    - contextvars: WorkerLocal task isolation
    - concurrent.futures: WorkerExecutor
    - subprocess: worker_run_subprocess
    - motet.core.workers.worker_utils: shared pool detection

Usage:
    from motet.core.workers.concurrency_primitives import WorkerLock, worker_sleep

    lock = WorkerLock()
    with lock:
        worker_sleep(0.1)

    from motet.core.utils.async_helpers import run_async_safe

    async def async_operation():
        pass

    result = run_async_safe(async_operation())

Notes:
    - Taskiq workers run an asyncio pool and do not monkeypatch.
    - worker_sleep awaits the Taskiq loop when a command portal is open.
    - WorkerLocal replaces its mapping on each write so sibling asyncio
      tasks do not share a mutable dict.
    - Gevent or eventlet monkeypatch raises RuntimeError (fail-fast).
    - Use run_async_safe from async_helpers for async work from sync code.
"""

import contextvars
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Dict, Optional, Protocol

import structlog

logger = structlog.get_logger(__name__)


def detect_worker_pool_type() -> str:
    """
    Detect the current worker pool type.

    Delegates to worker_utils so health, readiness, and primitives agree.
    Taskiq workers report ``asyncio``. Gevent or eventlet monkeypatch raises.

    Returns:
        str: ``asyncio``, ``fork``, or ``threads``
    """
    from motet.core.workers.worker_utils import detect_worker_pool_type as _detect

    return _detect()


_cached_pool_type: Optional[str] = None


def get_current_pool_type() -> str:
    """Return the cached worker pool type (asyncio, fork, or threads)."""
    global _cached_pool_type
    if _cached_pool_type is None:
        _cached_pool_type = detect_worker_pool_type()
        logger.debug("Detected worker pool type", pool_type=_cached_pool_type)
    return _cached_pool_type


class LockProtocol(Protocol):
    """Protocol for lock-like objects."""

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        """Acquire the lock."""
        ...

    def release(self) -> None:
        """Release the lock."""
        ...

    def __enter__(self) -> "LockProtocol":
        """Context manager entry."""
        ...

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        """Context manager exit."""
        ...


class EventProtocol(Protocol):
    """Protocol for event-like objects."""

    def set(self) -> None:
        """Set the event."""
        ...

    def clear(self) -> None:
        """Clear the event."""
        ...

    def wait(self, timeout: Optional[float] = None) -> bool:
        """Wait for the event."""
        ...

    def is_set(self) -> bool:
        """Check if event is set."""
        ...


class WorkerLock:
    """Mutual exclusion lock backed by ``threading.Lock``."""

    def __init__(self) -> None:
        self._lock = threading.Lock()

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        return self._lock.acquire(blocking=blocking, timeout=timeout)

    def release(self) -> None:
        self._lock.release()

    def __enter__(self) -> "WorkerLock":
        self._lock.__enter__()
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self._lock.__exit__(exc_type, exc_val, exc_tb)

    def locked(self) -> bool:
        return self._lock.locked()


class WorkerRLock:
    """Reentrant lock backed by ``threading.RLock``."""

    def __init__(self) -> None:
        self._lock = threading.RLock()

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        return self._lock.acquire(blocking=blocking, timeout=timeout)

    def release(self) -> None:
        self._lock.release()

    def __enter__(self) -> "WorkerRLock":
        self._lock.__enter__()
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self._lock.__exit__(exc_type, exc_val, exc_tb)


class WorkerEvent:
    """Cross-thread event backed by ``threading.Event``."""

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
    """Bounded semaphore backed by ``threading.Semaphore``."""

    def __init__(self, value: int = 1) -> None:
        self._semaphore = threading.Semaphore(value)

    def acquire(self, blocking: bool = True, timeout: Optional[float] = None) -> bool:
        return self._semaphore.acquire(blocking=blocking, timeout=timeout)

    def release(self) -> None:
        self._semaphore.release()

    def __enter__(self) -> "WorkerSemaphore":
        self._semaphore.__enter__()
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self._semaphore.__exit__(exc_type, exc_val, exc_tb)


class WorkerLocal:
    """Task-local storage backed by ``contextvars.ContextVar``.

    Writes replace the mapping so concurrent asyncio tasks (nested command
    portals on one OS thread) do not share a mutable dict. Each OS thread
    still has its own context.
    """

    def __init__(self) -> None:
        self._var: contextvars.ContextVar[Optional[Dict[str, Any]]] = (
            contextvars.ContextVar(f"motet_worker_local_{id(self)}")
        )

    def _mapping(self) -> Dict[str, Any]:
        try:
            value = self._var.get()
        except LookupError:
            return {}
        return value if value is not None else {}

    def _replace(self, mapping: Dict[str, Any]) -> None:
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
    """OS thread wrapper with the same start/join/is_alive surface."""

    def __init__(
        self,
        target: Callable,
        args: tuple = (),
        kwargs: Optional[Dict[str, Any]] = None,
        daemon: bool = False,
    ) -> None:
        self.target = target
        self.args = args
        self.kwargs = kwargs or {}
        self.daemon = daemon
        self._thread: Optional[threading.Thread] = None
        self._pool_type = "threading"

    def start(self) -> None:
        self._thread = threading.Thread(
            target=self.target,
            args=self.args,
            kwargs=self.kwargs,
            daemon=self.daemon,
        )
        self._thread.start()

    def join(self, timeout: Optional[float] = None) -> None:
        if self._thread:
            self._thread.join(timeout=timeout)

    def is_alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()


def worker_sleep(seconds: float) -> None:
    """Sleep for ``seconds``. Awaits on the Taskiq loop when a portal is open."""
    from motet.core.workers.sync_portal import portal_await, has_command_portal

    if has_command_portal():
        import asyncio

        portal_await(asyncio.sleep(seconds))
        return
    time.sleep(seconds)


class WorkerExecutor:
    """Concurrent executor backed by ``ThreadPoolExecutor``."""

    def __init__(self, max_workers: Optional[int] = None) -> None:
        self.max_workers = max_workers
        self._pool: Any = None
        self._pool_type = get_current_pool_type()
        self._futures: list[Any] = []
        logger.debug(
            "Creating WorkerExecutor",
            pool_type=self._pool_type,
            max_workers=max_workers,
        )

    def __enter__(self) -> "WorkerExecutor":
        self._pool = ThreadPoolExecutor(max_workers=self.max_workers)
        logger.debug("Created ThreadPoolExecutor", max_workers=self.max_workers)
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.shutdown(wait=True)
        return None

    def submit(self, fn: Callable, *args: Any, **kwargs: Any) -> Any:
        if self._pool is None:
            raise RuntimeError(
                "WorkerExecutor not entered - use 'with WorkerExecutor() as executor'"
            )
        future = self._pool.submit(fn, *args, **kwargs)
        self._futures.append(future)
        return future

    def map(self, fn: Callable, *iterables: Any, timeout: Optional[float] = None) -> Any:
        if self._pool is None:
            raise RuntimeError(
                "WorkerExecutor not entered - use 'with WorkerExecutor() as executor'"
            )
        yield from self._pool.map(fn, *iterables, timeout=timeout)

    def shutdown(self, wait: bool = True, cancel_futures: bool = False) -> None:
        if self._pool is None:
            return
        self._pool.shutdown(wait=wait, cancel_futures=cancel_futures)
        self._pool = None
        logger.debug("WorkerExecutor shutdown", pool_type=self._pool_type, wait=wait)


def worker_run_subprocess(
    args: Any,
    *,
    capture_output: bool = False,
    check: bool = False,
    cwd: Any = None,
    env: Any = None,
    timeout: Any = None,
    text: bool = False,
    **kwargs: Any,
) -> Any:
    """
    Run a subprocess via stdlib ``subprocess.run``.

    Usage:
        from motet.core.workers.concurrency_primitives import worker_run_subprocess

        result = worker_run_subprocess(
            ["git", "clone", "--depth=1", url, tmpdir],
            capture_output=True,
            check=True,
            timeout=60,
        )
    """
    return subprocess.run(
        args,
        capture_output=capture_output,
        check=check,
        cwd=cwd,
        env=env,
        timeout=timeout,
        text=text,
        **kwargs,
    )


def get_pool_info() -> dict:
    """Return pool type and primitive availability."""
    pool_type = get_current_pool_type()
    return {
        "pool_type": pool_type,
        "is_cooperative": False,
        "supports_os_threads": pool_type in ("fork", "threads", "asyncio"),
        "supports_async_bridge": False,
        "primitives_available": {
            "WorkerLock": True,
            "WorkerRLock": True,
            "WorkerEvent": True,
            "WorkerSemaphore": True,
            "WorkerLocal": True,
            "WorkerThread": True,
            "WorkerExecutor": True,
            "worker_sleep": True,
            "worker_run_subprocess": True,
        },
        "async_operations": {
            "use_run_async_safe": True,
            "supports_playwright": True,
            "supports_httpx": True,
        },
    }


__all__ = [
    "detect_worker_pool_type",
    "get_current_pool_type",
    "get_pool_info",
    "WorkerLock",
    "WorkerRLock",
    "WorkerEvent",
    "WorkerSemaphore",
    "WorkerLocal",
    "WorkerThread",
    "WorkerExecutor",
    "worker_sleep",
    "worker_run_subprocess",
    "LockProtocol",
    "EventProtocol",
]
