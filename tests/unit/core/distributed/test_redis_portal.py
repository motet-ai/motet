"""
Motet - Portal-Aware Redis Helper Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-03

Description:
    Command-path Redis *_sync helpers, stream/local waits, ``cmd:result``
    GET, and the PortalRedisClient facade (methods + buffered pipeline) await
    the async client on a Taskiq portal. Off-loop callers keep redis-py.

Dependencies:
    - pytest
    - asyncio
    - motet.core.distributed.redis_manager
    - motet.core.workers.sync_portal
"""

from __future__ import annotations

import asyncio
from typing import Any, Dict, List
from unittest.mock import MagicMock

from motet.core.distributed import redis_manager as rm
from motet.core.workers.sync_portal import run_sync_command_with_portal


def test_store_structured_data_sync_uses_blocking_without_portal(monkeypatch: Any) -> None:
    client = MagicMock()
    monkeypatch.setattr(rm, "get_sync_redis_client", lambda _cid: client)

    async def _async_store(*_a: Any, **_k: Any) -> None:
        raise AssertionError("async store must not run off-portal")

    monkeypatch.setattr(rm, "store_structured_data", _async_store)
    rm.store_structured_data_sync("svc", "k", {"a": 1})
    client.hset.assert_called_once()


def test_store_structured_data_sync_awaits_on_portal(monkeypatch: Any) -> None:
    called: List[str] = []

    async def _async_store(*_a: Any, **_k: Any) -> None:
        called.append("async")

    monkeypatch.setattr(rm, "store_structured_data", _async_store)

    def _cmd() -> str:
        rm.store_structured_data_sync("svc", "k", {"a": 1})
        return "ok"

    assert asyncio.run(run_sync_command_with_portal(_cmd)) == "ok"
    assert called == ["async"]


def test_retrieve_structured_data_sync_awaits_on_portal(monkeypatch: Any) -> None:
    async def _async_get(*_a: Any, **_k: Any) -> Dict[str, Any]:
        return {"v": 2}

    monkeypatch.setattr(rm, "retrieve_structured_data", _async_get)

    def _cmd() -> Dict[str, Any] | None:
        return rm.retrieve_structured_data_sync("svc", "k")

    assert asyncio.run(run_sync_command_with_portal(_cmd)) == {"v": 2}


def test_lock_acquire_sync_awaits_on_portal(monkeypatch: Any) -> None:
    lock = rm.DistributedLock("svc", "lock:k", ttl_seconds=30)

    async def _acquire(_self: rm.DistributedLock, _value: Any = None) -> bool:
        _self._acquired = True
        return True

    monkeypatch.setattr(rm.DistributedLock, "acquire", _acquire)

    def _cmd() -> bool:
        return lock.acquire_sync("holder")

    assert asyncio.run(run_sync_command_with_portal(_cmd)) is True
    assert lock.is_acquired is True


def test_local_xread_awaits_on_portal(monkeypatch: Any) -> None:
    from motet.core.models.local.inference_client import LocalInferenceClient

    seen: List[str] = []

    class _AsyncRedis:
        async def xread(self, *_a: Any, **_k: Any) -> List[Any]:
            seen.append("async")
            return []

    monkeypatch.setattr(rm, "get_redis_client", lambda *_a, **_k: _AsyncRedis())
    client = LocalInferenceClient(MagicMock())

    def _cmd() -> Any:
        return client._xread({"s": "0"}, count=1, block=10)

    assert asyncio.run(run_sync_command_with_portal(_cmd)) == []
    assert seen == ["async"]


def test_outcome_get_uses_sync_client_without_portal(monkeypatch: Any) -> None:
    from motet.core.distributed.redis_command_data_manager import RedisCommandDataManager

    sync_client = MagicMock()
    sync_client.get.return_value = b"ok"

    async def _async_get(_key: str) -> bytes:
        raise AssertionError("async get must not run off-portal")

    async_client = MagicMock()
    async_client.get = _async_get
    monkeypatch.setattr(rm, "get_binary_redis_client", lambda _cid: async_client)

    manager = RedisCommandDataManager.__new__(RedisCommandDataManager)
    manager.redis = sync_client
    data, key = manager._get_bytes("cmd:result:x")
    assert data == b"ok"
    assert key == "platform:cmd:result:x"  # a tenantless command is the platform's
    sync_client.get.assert_called_once()


def test_outcome_get_awaits_async_client_with_portal(monkeypatch: Any) -> None:
    from motet.core.distributed.redis_command_data_manager import RedisCommandDataManager

    async def _async_get(_key: str) -> bytes:
        return b"portal"

    async_client = MagicMock()
    async_client.get = _async_get
    monkeypatch.setattr(rm, "get_binary_redis_client", lambda _cid: async_client)

    manager = RedisCommandDataManager.__new__(RedisCommandDataManager)
    manager.redis = MagicMock()
    manager.redis.get.side_effect = AssertionError("sync get must not run on portal")

    def _cmd() -> Any:
        return manager._get_bytes("cmd:result:x")

    assert asyncio.run(run_sync_command_with_portal(_cmd)) == (b"portal", "platform:cmd:result:x")


# --- PortalRedisClient facade ---------------------------------------------


def test_portal_client_uses_sync_client_without_portal(monkeypatch: Any) -> None:
    sync_client = MagicMock()
    sync_client.hgetall.return_value = {"a": "1"}
    monkeypatch.setattr(rm, "get_sync_redis_client", lambda _cid: sync_client)
    monkeypatch.setattr(
        rm, "get_redis_client", lambda _cid: AssertionError("no async off-portal")
    )

    client = rm.get_portal_redis_client("svc")
    assert client.hgetall("k") == {"a": "1"}
    sync_client.hgetall.assert_called_once_with("k")


def test_portal_client_awaits_async_client_on_portal(monkeypatch: Any) -> None:
    async def _exists(*keys: str) -> int:
        return len(keys)

    async_client = MagicMock()
    async_client.exists = _exists
    monkeypatch.setattr(rm, "get_redis_client", lambda _cid: async_client)

    sync_client = MagicMock()
    sync_client.exists.side_effect = AssertionError("sync must not run on portal")
    monkeypatch.setattr(rm, "get_sync_redis_client", lambda _cid: sync_client)

    def _cmd() -> int:
        return rm.get_portal_redis_client("svc").exists("a", "b")

    assert asyncio.run(run_sync_command_with_portal(_cmd)) == 2


def test_portal_pipeline_buffers_and_executes_once_off_portal(monkeypatch: Any) -> None:
    class _Pipe:
        def __init__(self) -> None:
            self.ops: List[Any] = []

        def __getattr__(self, name: str) -> Any:
            def _q(*args: Any, **kwargs: Any) -> "_Pipe":
                self.ops.append((name, args, kwargs))
                return self

            return _q

        def execute(self) -> List[Any]:
            return [name for name, _a, _k in self.ops]

    sync_client = MagicMock()
    pipe_obj = _Pipe()
    sync_client.pipeline.return_value = pipe_obj
    monkeypatch.setattr(rm, "get_sync_redis_client", lambda _cid: sync_client)

    pipe = rm.get_portal_redis_client("svc").pipeline()
    pipe.sadd("k", "m").expire("k", 60)
    assert len(pipe) == 2
    assert pipe.execute() == ["sadd", "expire"]
    sync_client.pipeline.assert_called_once()
    assert pipe.execute() == []  # queue drained


def test_portal_pipeline_executes_on_portal_async_client(monkeypatch: Any) -> None:
    class _AsyncPipe:
        def __init__(self) -> None:
            self.ops: List[Any] = []

        def __getattr__(self, name: str) -> Any:
            def _q(*args: Any, **kwargs: Any) -> "_AsyncPipe":
                self.ops.append(name)
                return self

            return _q

        async def execute(self) -> List[Any]:
            return list(self.ops)

    async_client = MagicMock()
    async_client.pipeline = lambda: _AsyncPipe()
    monkeypatch.setattr(rm, "get_redis_client", lambda _cid: async_client)

    sync_client = MagicMock()
    sync_client.pipeline.side_effect = AssertionError("sync must not run on portal")
    monkeypatch.setattr(rm, "get_sync_redis_client", lambda _cid: sync_client)

    def _cmd() -> List[Any]:
        pipe = rm.get_portal_redis_client("svc").pipeline()
        pipe.set("k", "1")
        pipe.lpush("w", "x")
        return pipe.execute()

    assert asyncio.run(run_sync_command_with_portal(_cmd)) == ["set", "lpush"]


def test_portal_client_pins_explicit_sync_client() -> None:
    sync_client = MagicMock()
    sync_client.get.return_value = "pinned"
    client = rm.get_portal_redis_client("svc", sync_client=sync_client)
    assert client.get("k") == "pinned"


def test_portal_client_rejects_unsupported_surfaces() -> None:
    client = rm.get_portal_redis_client("svc")
    for name in ("pubsub", "scan_iter", "watch", "transaction"):
        try:
            getattr(client, name)
        except AttributeError as e:
            assert "does not support" in str(e)
        else:
            raise AssertionError(f"{name} should raise AttributeError")


def test_motet_context_wraps_redis_in_portal_facade() -> None:
    """MotetContext exposes ``motet.redis`` as the portal-aware facade."""
    from motet.core.commands.context import MotetContext

    sync_client = MagicMock()
    sync_client.get.return_value = "value"
    ctx = MotetContext(redis=sync_client, task_id="t", command_id="c")

    assert isinstance(ctx.redis, rm.PortalRedisClient)
    # Off-portal calls delegate to the injected sync client.
    assert ctx.redis.get("k") == "value"
    sync_client.get.assert_called_once_with("k")

    # Already-wrapped clients pass through unchanged.
    ctx2 = MotetContext(redis=ctx.redis, task_id="t", command_id="c")
    assert ctx2.redis is ctx.redis
