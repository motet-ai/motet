"""
Motet - Async Provider SDK Bridge Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-14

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

import pytest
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


def _fake_openai(monkeypatch: Any) -> List[Any]:
    import sys
    import types

    built: List[Any] = []

    class _Fake:
        def __init__(self, **kwargs: Any) -> None:
            built.append(kwargs.get("api_key"))

    mod = types.ModuleType("openai")
    mod.AsyncOpenAI = _Fake  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "openai", mod)
    reset_sdk_client_cache()
    return built


def test_the_client_cache_is_bounded_least_recently_used_first(monkeypatch: Any) -> None:
    from motet.core.models.adapters import async_sdk

    built = _fake_openai(monkeypatch)
    monkeypatch.setattr(async_sdk, "CLIENT_CACHE_SIZE", 2)

    def _cmd() -> None:
        build_async_openai(api_key="a")
        build_async_openai(api_key="b")
        build_async_openai(api_key="a")  # a is now the most recent
        build_async_openai(api_key="c")  # b goes
        build_async_openai(api_key="a")
        build_async_openai(api_key="b")  # built again

    asyncio.run(run_sync_command_with_portal(_cmd))
    assert built == ["a", "b", "c", "b"]
    reset_sdk_client_cache()


def test_a_changed_tenant_key_drops_its_clients(monkeypatch: Any) -> None:
    from motet.core.models.adapters.async_sdk import note_key_owner
    from motet.core.security.vault_cache_observer import VaultCacheObserver

    built = _fake_openai(monkeypatch)
    monkeypatch.setattr("motet.core.security.vault_client.get_vault_client",
                        lambda: type("V", (), {"evict_credential": staticmethod(lambda k: 0)})())

    def _cmd() -> None:
        note_key_owner("sk-acme", "acme:openai")
        build_async_openai(api_key="sk-acme")
        build_async_openai(api_key="sk-globex")
        event = type("E", (), {"data": {"credential_id": "provider:openai", "tenant_id": "acme"}})()
        VaultCacheObserver().on_event(event)
        build_async_openai(api_key="sk-acme")    # rebuilt
        build_async_openai(api_key="sk-globex")  # another tenant's: still cached

    asyncio.run(run_sync_command_with_portal(_cmd))
    assert built == ["sk-acme", "sk-globex", "sk-acme"]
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


def test_sdk_clients_carry_the_timeout_and_retry_policy(monkeypatch) -> None:
    """The SDK defaults (600 s, 2 retries) are replaced by Config's model_request_timeout_seconds and model_sdk_max_retries."""
    # The provider SDKs are the worker image's; the Docker test image does not carry them.
    openai = pytest.importorskip("openai", reason="the openai SDK is installed in worker images only")
    anthropic = pytest.importorskip("anthropic", reason="the anthropic SDK is installed in worker images only")
    from motet.core.models.adapters import async_sdk

    built = []

    class _Client:
        def __init__(self, **kwargs):
            built.append(kwargs)

    monkeypatch.setattr(openai, "AsyncOpenAI", _Client)
    monkeypatch.setattr(anthropic, "AsyncAnthropic", _Client)
    monkeypatch.setattr(async_sdk, "sdk_client_policy", lambda: {"timeout": 45.0, "max_retries": 1})
    async_sdk._openai_clients.clear()
    async_sdk._anthropic_clients.clear()

    async_sdk.build_async_openai(api_key="k-policy-test", base_url="http://x")
    async_sdk.build_async_anthropic(api_key="k-policy-test", default_headers={"a": "b"})
    assert [(k["timeout"], k["max_retries"]) for k in built] == [(45.0, 1), (45.0, 1)]
    assert built[0]["base_url"] == "http://x" and built[1]["default_headers"] == {"a": "b"}
    async_sdk._openai_clients.clear()
    async_sdk._anthropic_clients.clear()


def test_sdk_client_policy_reads_config(monkeypatch) -> None:
    from motet.core.models.adapters import async_sdk

    monkeypatch.setenv("MOTET_MODEL_REQUEST_TIMEOUT_SECONDS", "77")
    monkeypatch.setenv("MOTET_MODEL_SDK_MAX_RETRIES", "0")
    assert async_sdk.sdk_client_policy() == {"timeout": 77.0, "max_retries": 0}


def test_a_client_built_on_another_loop_is_built_again(monkeypatch: Any) -> None:
    """A seat restored from a snapshot runs commands on a new loop; a client from the old one fails ("Event loop is closed")."""
    built = _fake_openai(monkeypatch)

    def _cmd() -> Any:
        return build_async_openai(api_key="k")

    first = asyncio.run(run_sync_command_with_portal(_cmd))   # the loop before the snapshot, closed by asyncio.run
    second = asyncio.run(run_sync_command_with_portal(_cmd))  # the wake's loop

    async def _twice() -> bool:
        return await run_sync_command_with_portal(_cmd) is await run_sync_command_with_portal(_cmd)

    assert first is not second and built == ["k", "k"]
    assert asyncio.run(_twice()) is True and built == ["k", "k", "k"]  # one loop still shares one client
    reset_sdk_client_cache()


def test_a_snapshot_drops_the_cached_clients(monkeypatch: Any) -> None:
    from motet.core.distributed import snapshot_state
    from motet.core.models.adapters import async_sdk

    built = _fake_openai(monkeypatch)

    async def _build_then_snapshot() -> tuple:
        await run_sync_command_with_portal(lambda: build_async_openai(api_key="k"))
        return async_sdk._drop_for_snapshot(), async_sdk._drop_for_snapshot()

    assert "sdk_clients" in snapshot_state.registered()
    assert asyncio.run(_build_then_snapshot()) == (True, False)
    assert not any(async_sdk._families()) and built == ["k"]
    reset_sdk_client_cache()
