"""
Motet - Async Provider SDK Bridge Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-09-02

Description:
    Unit tests for await_sdk / iter_sdk_stream / sdk_stream_scope. Official
    async SDKs await the Taskiq loop; sync fakes pass through.

Dependencies:
    - pytest
    - asyncio
    - motet.core.models.adapters.async_sdk
    - motet.core.workers.sync_portal
"""

from __future__ import annotations

import asyncio
from typing import Any, AsyncIterator, List

from motet.core.models.adapters.async_sdk import (
    await_sdk,
    build_async_openai,
    iter_sdk_stream,
    reset_sdk_client_cache,
    sdk_stream_scope,
)
from motet.core.workers.sync_portal import run_sync_command_with_portal


def test_await_sdk_passthrough_sync_value() -> None:
    assert await_sdk(7) == 7


def test_await_sdk_runs_coroutine_without_portal() -> None:
    async def _ok() -> str:
        return "ok"

    assert await_sdk(_ok()) == "ok"


def test_iter_sdk_stream_sync() -> None:
    assert list(iter_sdk_stream(["a", "b"])) == ["a", "b"]


def test_iter_sdk_stream_awaits_then_iterates() -> None:
    async def _ready() -> List[str]:
        return ["a", "b"]

    assert list(iter_sdk_stream(_ready())) == ["a", "b"]


def test_iter_sdk_stream_async() -> None:
    async def _gen() -> AsyncIterator[str]:
        yield "a"
        yield "b"

    assert list(iter_sdk_stream(_gen())) == ["a", "b"]


def test_iter_sdk_stream_keeps_one_loop_off_portal() -> None:
    loops: List[int] = []

    class _Stream:
        def __init__(self) -> None:
            self.n = 0
            self.loop = asyncio.get_running_loop()

        def __aiter__(self) -> "_Stream":
            return self

        async def __anext__(self) -> str:
            if asyncio.get_running_loop() is not self.loop:
                raise RuntimeError("Event loop is closed")
            loops.append(id(asyncio.get_running_loop()))
            await asyncio.sleep(0)
            self.n += 1
            if self.n > 2:
                raise StopAsyncIteration
            return f"t{self.n}"

        async def aclose(self) -> None:
            loops.append(id(asyncio.get_running_loop()))

    async def _create() -> _Stream:
        loops.append(id(asyncio.get_running_loop()))
        await asyncio.sleep(0)
        return _Stream()

    assert list(iter_sdk_stream(_create())) == ["t1", "t2"]
    assert len(set(loops)) == 1


def test_sdk_stream_scope_sync() -> None:
    class _CM:
        def __enter__(self) -> List[str]:
            return ["x"]

        def __exit__(self, *_exc: Any) -> None:
            return None

    with sdk_stream_scope(_CM()) as stream:
        assert stream == ["x"]


def test_sdk_stream_scope_async() -> None:
    closed: List[str] = []

    class _ACM:
        async def __aenter__(self) -> List[str]:
            return ["y"]

        async def __aexit__(self, *_exc: Any) -> None:
            closed.append("closed")

    with sdk_stream_scope(_ACM()) as stream:
        assert stream == ["y"]
    assert closed == ["closed"]


def test_await_sdk_does_not_use_to_thread(monkeypatch: Any) -> None:
    called: List[int] = []

    async def _fake_to_thread(fn: Any, *args: Any, **kwargs: Any) -> Any:
        called.append(1)
        return fn(*args, **kwargs)

    monkeypatch.setattr(asyncio, "to_thread", _fake_to_thread)

    async def _sdk() -> int:
        await asyncio.sleep(0)
        return 7

    def _cmd() -> int:
        return await_sdk(_sdk())

    assert asyncio.run(run_sync_command_with_portal(_cmd)) == 7
    assert called == []


def test_iter_sdk_stream_aclose_on_early_stop() -> None:
    closed: List[str] = []

    class _AGen:
        def __init__(self) -> None:
            self._n = 0

        def __aiter__(self) -> "_AGen":
            return self

        async def __anext__(self) -> str:
            self._n += 1
            if self._n > 3:
                raise StopAsyncIteration
            return f"e{self._n}"

        async def aclose(self) -> None:
            closed.append("closed")

    items: List[str] = []
    for item in iter_sdk_stream(_AGen()):
        items.append(item)
        if len(items) == 1:
            break
    assert items == ["e1"]
    assert closed == ["closed"]


def test_sdk_stream_scope_honors_aexit_suppress() -> None:
    class _ACM:
        async def __aenter__(self) -> str:
            return "s"

        async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
            return True

    with sdk_stream_scope(_ACM()) as stream:
        assert stream == "s"
        raise RuntimeError("swallowed")


def test_build_async_openai_does_not_cache_without_portal(monkeypatch: Any) -> None:
    import sys
    import types

    built: List[int] = []

    class _Fake:
        def __init__(self, **_kwargs: Any) -> None:
            built.append(1)

    mod = types.ModuleType("openai")
    mod.AsyncOpenAI = _Fake  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "openai", mod)
    reset_sdk_client_cache()
    first = build_async_openai(api_key="k", base_url="https://api.example")
    second = build_async_openai(api_key="k", base_url="https://api.example")
    assert first is not second
    assert len(built) == 2
    reset_sdk_client_cache()


def test_build_async_openai_caches_on_portal(monkeypatch: Any) -> None:
    import sys
    import types

    built: List[int] = []

    class _Fake:
        def __init__(self, **_kwargs: Any) -> None:
            built.append(1)

    mod = types.ModuleType("openai")
    mod.AsyncOpenAI = _Fake  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "openai", mod)
    reset_sdk_client_cache()

    def _cmd() -> bool:
        first = build_async_openai(api_key="k", base_url="https://api.example")
        second = build_async_openai(api_key="k", base_url="https://api.example")
        return first is second

    assert asyncio.run(run_sync_command_with_portal(_cmd)) is True
    assert built == [1]
    reset_sdk_client_cache()


def test_await_sdk_overlaps_other_task_on_portal() -> None:
    started: List[str] = []

    async def _sdk() -> str:
        started.append("sdk")
        await asyncio.sleep(0.15)
        return "done"

    async def _other() -> None:
        await asyncio.sleep(0.05)
        started.append("other")

    def _cmd() -> str:
        return await_sdk(_sdk())

    async def _main() -> str:
        other = asyncio.create_task(_other())
        result = await run_sync_command_with_portal(_cmd)
        await other
        return result

    assert asyncio.run(_main()) == "done"
    assert started == ["sdk", "other"]
