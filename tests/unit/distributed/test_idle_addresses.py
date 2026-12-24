"""
Motet - Tests: a process lets go of the Valkeys it no longer uses

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-24

Description:
    ``motet.core.distributed.idle_addresses`` and its two owners, the
    connection manager and the task broker: an address nothing used lately
    loses its pools, one in use does not, and a drop never breaks a command
    another thread or task has under way.

Dependencies:
    - pytest; the suite's Valkey, reached as the platform's by one host name
      and as a tenant's by another

Usage:
    pytest tests/unit/distributed/test_idle_addresses.py -q
"""

from __future__ import annotations

import asyncio
import gc
import os
import socket
import threading
import time
import uuid
from typing import Any, Dict, Iterator, List
from urllib.parse import urlsplit

import pytest

from motet.core.distributed import idle_addresses, plane_router
from motet.core.distributed.idle_addresses import IdleAddresses
from motet.core.distributed.redis_manager import RedisConfig, UnifiedRedisManager

_SUITE = urlsplit(os.environ["MOTET_REDIS_URL"])
# Two addresses of the suite's one Valkey: its host by name and by IP.
_IP = socket.gethostbyname(_SUITE.hostname or "localhost")
_NAME = _SUITE.hostname if _SUITE.hostname not in (None, _IP) else "localhost"
PLATFORM_URL = f"redis://{_NAME}:{_SUITE.port or 6379}{_SUITE.path}"
TENANT_URL = f"redis://{_IP}:{_SUITE.port or 6379}{_SUITE.path}"


@pytest.fixture
def manager(monkeypatch: pytest.MonkeyPatch) -> UnifiedRedisManager:
    monkeypatch.setenv("MOTET_REDIS_URL", PLATFORM_URL)
    monkeypatch.setenv(plane_router.TEST_INSTANCE_ENV, TENANT_URL)
    monkeypatch.setattr(idle_addresses, "CLOSE_AFTER_SECONDS", 0.0)
    return UnifiedRedisManager(RedisConfig(url=PLATFORM_URL))


@pytest.fixture
def key(manager: UnifiedRedisManager) -> Iterator[str]:
    name = f"acme:mem:idle-{uuid.uuid4().hex}"
    yield name
    manager.get_sync_client("cleanup").delete(name)


def _drop_all(manager: UnifiedRedisManager) -> None:
    """What the next look does once every address has been idle for ten minutes."""
    manager._addresses._look(time.monotonic())


def _connected(pool: Any) -> List[Any]:
    return [c for c in pool._available_connections if c.is_connected]


# --- what is idle ---


def test_only_the_addresses_nothing_used_lately_are_dropped_and_once_a_minute(monkeypatch: pytest.MonkeyPatch) -> None:
    now = [1000.0]
    monkeypatch.setattr(idle_addresses.time, "monotonic", lambda: now[0])
    dropped: List[str] = []
    addresses = IdleAddresses(lambda url, loop: dropped.append(url))
    addresses.use("old-host", is_async=False)
    for _ in range(12):
        now[0] += 59
        addresses.use("new-host", is_async=False)
    assert dropped == ["old-host"]
    addresses.use("old-host", is_async=False)  # used again: watched again
    now[0] += 700
    addresses.use("new-host", is_async=False)
    assert dropped == ["old-host", "old-host"]


def test_an_address_whose_loop_is_not_known_is_kept() -> None:
    dropped: List[Any] = []
    addresses = IdleAddresses(lambda url, loop: dropped.append(loop))
    addresses.use("a", is_async=True)  # no loop runs here
    addresses._look(time.monotonic())
    assert dropped == []

    async def _on_a_loop() -> asyncio.AbstractEventLoop:
        addresses.use("a", is_async=True)
        return asyncio.get_running_loop()

    loop = asyncio.run(_on_a_loop())
    addresses.use("a", is_async=False)
    addresses._look(time.monotonic())
    assert dropped == [loop]


def test_a_drop_that_fails_does_not_fail_the_command_that_looked(monkeypatch: pytest.MonkeyPatch) -> None:
    def _drop(url: str, loop: Any) -> None:
        raise RuntimeError("no")

    monkeypatch.setattr(idle_addresses, "LOOK_SECONDS", 0.0)
    monkeypatch.setattr(idle_addresses, "IDLE_SECONDS", 0.0)
    addresses = IdleAddresses(_drop)
    addresses.use("a", is_async=False)
    addresses.use("a", is_async=False)


# --- the connection manager ---


def test_an_idle_valkeys_pools_go_from_every_client_and_open_again(manager: UnifiedRedisManager, key: str) -> None:
    one, two = manager.get_sync_client("one"), manager.get_sync_client("two")
    one.set(key, "v")
    two.get(key)
    manager._forget_routers("two")  # a client still held by its user, no longer the manager's
    pool = manager._instance_managers[TENANT_URL]._sync_connection_pool
    assert pool is not None and _connected(pool)
    _drop_all(manager)
    assert manager._instance_managers == {} and not _connected(pool)
    assert all(TENANT_URL not in c.router._clients for c in (one, two))  # type: ignore[attr-defined]
    assert one.get(key) == two.get(key) == "v"
    assert list(manager._instance_managers) == [TENANT_URL]


def test_a_drop_leaves_a_read_another_thread_waits_on(manager: UnifiedRedisManager, key: str) -> None:
    client = manager.get_sync_client("reader")
    got: List[Any] = []
    reader = threading.Thread(target=lambda: got.append(client.blpop([key], timeout=10)))
    reader.start()
    pool = _wait_for(lambda: manager._instance_managers[TENANT_URL]._sync_connection_pool)
    _wait_for(lambda: pool._in_use_connections)
    _drop_all(manager)
    pool = None  # only the waiting reader holds it now
    gc.collect()
    client.rpush(key, "v")
    reader.join(10)
    assert got == [(key, "v")]


def test_a_drop_from_a_thread_leaves_a_read_on_the_loop_and_closes_the_rest_there(
        manager: UnifiedRedisManager, key: str) -> None:
    async def _run() -> None:
        client = manager.get_client("reader")
        reading = asyncio.create_task(client.blpop([key], timeout=10))  # type: ignore[arg-type]
        pool: Any = None
        while pool is None or not pool._in_use_connections:
            await asyncio.sleep(0.01)
            held = manager._instance_managers.get(TENANT_URL)
            pool = held and held._async_connection_pool
        await client.get(key + "-none")  # a second connection, idle afterwards
        idle = _connected(pool)
        assert len(idle) == 1
        closed_on: List[int] = []
        close = idle[0]._writer.close
        idle[0]._writer.close = lambda: (closed_on.append(threading.get_ident()), close())
        await asyncio.to_thread(_drop_all, manager)
        assert TENANT_URL not in manager._instance_managers
        while not closed_on:
            await asyncio.sleep(0.01)
        assert closed_on == [threading.get_ident()] and not idle[0].is_connected
        assert not reading.done()
        await client.rpush(key, "v")  # type: ignore[misc]
        assert await reading == (key, "v")

    asyncio.run(asyncio.wait_for(_run(), 15))


def test_threads_and_tasks_go_on_while_addresses_are_dropped_all_the_time(
        manager: UnifiedRedisManager, key: str, monkeypatch: pytest.MonkeyPatch) -> None:
    drops: List[str] = []
    drop = manager._addresses._drop
    monkeypatch.setattr(manager._addresses, "_drop", lambda url, loop: (drops.append(url), drop(url, loop)))
    failed: List[BaseException] = []
    until = time.monotonic() + 1.5

    def _going() -> bool:
        # 1.5 s of work, and longer on a loaded machine until the drops this is about have happened.
        now = time.monotonic()
        return now < until or (len(drops) <= 20 and now < until + 10)

    def _thread() -> None:
        client = manager.get_sync_client("busy")
        try:
            while _going():
                pipe = client.pipeline()
                pipe.hincrby(key, "threads", 1)
                pipe.expire(key, 60)
                assert pipe.execute()[1]
        except BaseException as exc:
            failed.append(exc)

    async def _task() -> int:
        client, done = manager.get_client("busy"), 0
        while _going():
            await client.hincrby(key, "tasks", 1)  # type: ignore[misc]
            done += 1
        return done

    async def _run() -> int:
        dropper = asyncio.create_task(asyncio.to_thread(_drop_until))
        done = await asyncio.gather(*(_task() for _ in range(8)))
        await dropper
        return sum(done)

    def _drop_until() -> None:
        while _going():
            _drop_all(manager)

    threads = [threading.Thread(target=_thread) for _ in range(6)]
    for t in threads:
        t.start()
    tasks_done = asyncio.run(_run())
    for t in threads:
        t.join()
    assert failed == [] and len(drops) > 20
    counted: Dict[str, str] = manager.get_sync_client("busy").hgetall(key)  # type: ignore[assignment]
    assert int(counted["tasks"]) == tasks_done and int(counted["threads"]) > 0


def test_the_health_check_asks_the_platforms_valkey_only(manager: UnifiedRedisManager, key: str,
                                                         monkeypatch: pytest.MonkeyPatch) -> None:
    """A heartbeat that asked every organization's Valkey grew with them, and dialled hosts they had left."""
    manager.get_sync_client("h").get(key)
    tenant = manager._instance_managers[TENANT_URL]
    pool = tenant._sync_connection_pool
    assert pool is not None
    with monkeypatch.context() as patched:
        patched.setattr(tenant, "get_sync_client", lambda *_a: pytest.fail("asked"))
        patched.setattr(pool, "get_connection", lambda *_a, **_k: pytest.fail("asked"))
        assert manager.health_check_sync("h") is True


# --- the task broker ---


def test_the_broker_follows_a_valkey_that_moved_and_drops_its_old_address(monkeypatch: pytest.MonkeyPatch) -> None:
    from redis.asyncio import BlockingConnectionPool

    from motet.core.workers.taskiq_app import StampedStreamBroker

    monkeypatch.setenv("MOTET_REDIS_URL", PLATFORM_URL)
    monkeypatch.setenv(plane_router.TEST_INSTANCE_ENV, TENANT_URL)
    at = ["redis://old-host:6390/0"]
    monkeypatch.setattr(plane_router, "tenant_valkey_url", lambda tenant: at[0])

    async def _run() -> None:
        broker = StampedStreamBroker(PLATFORM_URL, queue_name="worker.platform")
        broker.connection_pool = BlockingConnectionPool.from_url(PLATFORM_URL, max_connections=2)
        stream = "acme:worker.core_acme_1"
        old = broker._pool_for(stream)
        assert old.connection_kwargs["host"] == "old-host" and broker._pool_for(stream) is old
        at[0] = "redis://new-host:6390/0"  # the worker runs on; its organization's Valkey came back elsewhere
        assert broker._pool_for(stream).connection_kwargs["host"] == "new-host"
        assert broker._addresses is not None and broker._other_pools is not None
        broker._addresses._used["redis://old-host:6390/0"] = 0.0
        broker._addresses._look(1.0)
        assert list(broker._other_pools) == ["redis://new-host:6390/0"]

    asyncio.run(_run())


def _wait_for(read: Any) -> Any:
    until = time.monotonic() + 5
    while time.monotonic() < until:
        try:
            value = read()
        except KeyError:
            value = None
        if value:
            return value
        time.sleep(0.01)
    raise AssertionError("not seen in 5 s")
