"""
Motet - Sync Command Portal Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-11

Description:
    Unit tests for the Taskiq sync-command portal: park BLPOP awaits on the
    worker loop; callers without a portal keep sync Redis. ``portal_run_many``
    gathers nested portals on the loop and uses ``WorkerExecutor`` off-loop.

Dependencies:
    - pytest
    - asyncio
    - motet.core.workers.sync_portal
    - motet.core.distributed.task_control
"""

from __future__ import annotations

import asyncio
from typing import Any, List, Optional, Sequence
from unittest.mock import MagicMock

import pytest

from motet.core.distributed import task_control as tc
from motet.core.utils.async_helpers import run_async_safe, run_blocking_io
from motet.core.workers.sync_portal import (
    portal_await,
    has_command_portal,
    portal_run_many,
    run_sync_command_with_portal,
)


def test_has_command_portal_false_outside_task() -> None:
    assert has_command_portal() is False


def test_portal_await_without_portal_runs_coro() -> None:
    async def _ok() -> str:
        return "ok"

    assert portal_await(_ok()) == "ok"


def test_run_blocking_io_without_portal() -> None:
    assert run_blocking_io(lambda: 4) == 4


def test_run_blocking_io_off_portal_skips_worker_imports() -> None:
    """Slim siblings (embedding-server) must not import Redis to call encode."""
    import subprocess
    import sys

    script = (
        "import sys\n"
        "from motet.core.utils.async_helpers import run_blocking_io\n"
        "assert run_blocking_io(lambda: 9) == 9\n"
        "assert 'motet.core.workers.sync_portal' not in sys.modules\n"
        "assert 'motet.core.distributed.redis_manager' not in sys.modules\n"
        "from motet.core.embedding.backends import InProcessEmbeddingService\n"
        "assert InProcessEmbeddingService is not None\n"
        "assert 'motet.core.distributed.redis_manager' not in sys.modules\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr or result.stdout


def test_run_blocking_io_yields_loop_with_portal() -> None:
    import time

    started: List[str] = []

    def _slow() -> str:
        started.append("io")
        time.sleep(0.15)
        return "done"

    async def _other() -> None:
        await asyncio.sleep(0.05)
        started.append("other")

    def _cmd() -> str:
        return run_blocking_io(_slow)

    async def _main() -> str:
        other = asyncio.create_task(_other())
        result = await run_sync_command_with_portal(_cmd)
        await other
        return result

    assert asyncio.run(_main()) == "done"
    assert started == ["io", "other"]


def test_run_async_safe_without_portal() -> None:
    async def _ok() -> int:
        return 7

    assert run_async_safe(_ok()) == 7


def test_off_portal_reuses_loop_across_awaits() -> None:
    loops: List[int] = []

    class _Bound:
        def __init__(self) -> None:
            self.loop = asyncio.get_running_loop()

        async def next(self) -> str:
            if asyncio.get_running_loop() is not self.loop:
                raise RuntimeError("wrong loop")
            if self.loop.is_closed():
                raise RuntimeError("Event loop is closed")
            return "ok"

    async def _create() -> _Bound:
        loops.append(id(asyncio.get_running_loop()))
        return _Bound()

    async def _mark() -> None:
        loops.append(id(asyncio.get_running_loop()))

    obj = portal_await(_create())
    assert portal_await(obj.next()) == "ok"
    portal_await(_mark())
    assert len(set(loops)) == 1


def test_off_portal_from_running_loop_reuses_sticky_loop() -> None:
    loops: List[int] = []

    async def _mark() -> int:
        loops.append(id(asyncio.get_running_loop()))
        await asyncio.sleep(0)
        return 1

    async def _main() -> None:
        assert portal_await(_mark()) == 1
        assert portal_await(_mark()) == 1

    asyncio.run(_main())
    assert len(loops) == 2
    assert loops[0] == loops[1]


def test_wake_blpop_uses_sync_client_without_portal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = MagicMock()
    fake.blpop.return_value = ("k", b"1")
    monkeypatch.setattr(
        "motet.core.distributed.redis_manager.get_sync_redis_client",
        lambda _service="default": fake,
    )
    assert tc._wake_blpop(["k"], 1) == ("k", b"1")
    fake.blpop.assert_called_once()


def test_wake_blpop_awaits_async_client_with_portal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _blpop(keys: Sequence[str], timeout: int = 0) -> Optional[Any]:
        return (list(keys)[0], b"wake")

    async_client = MagicMock()
    async_client.blpop = _blpop
    monkeypatch.setattr(
        "motet.core.distributed.redis_manager.get_redis_client",
        lambda _service="default": async_client,
    )
    seen: List[Any] = []

    def _park() -> None:
        seen.append(tc._wake_blpop(["{w}:wake:result"], 2))

    async def _main() -> None:
        await run_sync_command_with_portal(_park)

    asyncio.run(_main())
    assert seen == [("{w}:wake:result", b"wake")]
    assert has_command_portal() is False


def test_portal_run_many_empty() -> None:
    assert portal_run_many(lambda: None, []) == []


def test_portal_run_many_without_portal_overlaps() -> None:
    import time

    def _slow(n: int) -> int:
        time.sleep(0.15)
        return n

    t0 = time.time()
    parts = portal_run_many(_slow, [(1,), (2,)])
    elapsed = time.time() - t0
    assert parts == [1, 2]
    assert elapsed < 0.26


def test_portal_run_many_with_portal_gathers() -> None:
    import time

    started: List[float] = []

    def _slow(n: int) -> int:
        started.append(time.time())
        portal_await(asyncio.sleep(0.15))
        return n

    def _run() -> List[Any]:
        return portal_run_many(_slow, [(1,), (2,)])

    t0 = time.time()
    parts = asyncio.run(run_sync_command_with_portal(_run))
    elapsed = time.time() - t0
    assert parts == [1, 2]
    assert abs(started[0] - started[1]) < 0.05
    assert elapsed < 0.26


def test_portal_run_many_returns_exceptions() -> None:
    def _boom(n: int) -> int:
        if n == 2:
            raise ValueError("nope")
        return n

    parts = portal_run_many(_boom, [(1,), (2,)])
    assert parts[0] == 1
    assert isinstance(parts[1], ValueError)


def test_portal_run_many_single_row_captures_cancelled() -> None:
    def _boom() -> None:
        raise asyncio.CancelledError("stop")

    parts = portal_run_many(_boom, [()])
    assert len(parts) == 1
    assert isinstance(parts[0], asyncio.CancelledError)


def test_bundle_pool_is_rebuilt_when_the_seat_wakes_with_another_slot_count(monkeypatch) -> None:
    """A warm tenant snapshot holds the pool it was built with; a pool smaller than the slots can deadlock bundle parents."""
    from motet.core.workers import sync_portal

    monkeypatch.setattr(sync_portal, "_bundle_pool", None)
    monkeypatch.setattr(sync_portal, "bundle_thread_pool_size", lambda: 8)
    first = sync_portal.get_bundle_thread_pool()
    assert first._max_workers == 8
    assert sync_portal.reset_bundle_thread_pool_if_resized() is False  # same size: kept
    assert sync_portal.get_bundle_thread_pool() is first
    monkeypatch.setattr(sync_portal, "bundle_thread_pool_size", lambda: 32)
    assert sync_portal.reset_bundle_thread_pool_if_resized() is True
    second = sync_portal.get_bundle_thread_pool()
    assert second is not first and second._max_workers == 32
    second.shutdown(wait=False)
    monkeypatch.setattr(sync_portal, "_bundle_pool", None)
