"""
Motet - MemoryRedis Fixture Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-01

Description:
    Pins the redis-py behaviors that unit tests rely on from the in-memory
    MemoryRedis fixture: SET NX answers None when the key exists, sorted-set
    ranges are score-ordered and include ``stop``, SCAN returns every match
    in one pass, the distributed-lock release script deletes only the
    holder's key, and unknown commands still raise AttributeError; a
    stream's and a group's counts (``XINFO STREAM``, ``XINFO GROUPS``) read
    as a Valkey's do across reads, deletes and trims, and a takeover
    (``XAUTOCLAIM``) drops and names the pending entries a trim took. Also
    covers ``pin_redis_manager``: after the pin, the manager's sync and
    async clients and the module-level getters all resolve to the one
    in-memory store, and a sticky task-control write lands there.

Dependencies:
    - pytest: test runner
    - tests.fixtures.memory_redis: MemoryRedis and pin_redis_manager under test
    - motet.core.distributed.redis_manager: RELEASE_LOCK_SCRIPT, DistributedLock,
      and the client getters the pin replaces
    - motet.core.distributed.task_control: request_scope_cancel as a real
      command-path writer that must stay off the server

Usage:
    pytest tests/unit/test_memory_redis_fixture.py -q

Notes:
    - The lock test drives the real DistributedLock sync path against the
      fixture, so a change to the lock's Redis calls shows up here.
    - The pin test runs ``request_scope_cancel`` off a portal, the path a
      decorated command's error handler takes; if task_control grows a Redis
      call the fixture lacks, this test raises AttributeError.
"""

from __future__ import annotations

import pytest

from tests.fixtures.memory_redis import MemoryRedis, pin_redis_manager


def test_set_nx_only_writes_a_missing_key() -> None:
    redis = MemoryRedis()
    assert redis.set("k", "a", nx=True) is True
    assert redis.set("k", "b", nx=True) is None
    assert redis.get("k") == "a"


def test_sorted_set_ranges_are_ordered_and_inclusive() -> None:
    redis = MemoryRedis()
    assert redis.zadd("z", {"a": 1, "b": 3, "c": 2}) == 3
    assert redis.type("z") == "zset"
    assert redis.zrange("z", 0, -1) == ["a", "c", "b"]
    assert redis.zrevrange("z", 0, 1) == ["b", "c"]
    assert redis.zscore("z", "c") == 2.0
    assert redis.zrem("z", "a", "missing") == 1
    assert redis.zcard("z") == 2


def test_scan_returns_every_match_in_one_pass() -> None:
    redis = MemoryRedis()
    redis.set("bundle:a:catalog", "{}")
    redis.set("other", "x")
    assert redis.scan(0, match="bundle:*:catalog", count=100) == (0, ["bundle:a:catalog"])


def test_distributed_lock_release_deletes_only_the_holders_key(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.distributed import redis_manager

    redis = MemoryRedis()
    monkeypatch.setattr(redis_manager, "get_sync_redis_client", lambda *_a, **_k: redis)
    lock = redis_manager.DistributedLock("test", "lock:x", ttl_seconds=30)
    assert lock._acquire_blocking("holder") is True
    assert redis_manager.DistributedLock("test", "lock:x")._acquire_blocking("other") is False

    assert redis.eval(redis_manager.RELEASE_LOCK_SCRIPT, 1, "lock:x", "other") == 0
    assert redis.exists("lock:x") == 1
    assert redis.eval(redis_manager.RELEASE_LOCK_SCRIPT, 1, "lock:x", "holder") == 1
    assert redis.exists("lock:x") == 0


def test_other_scripts_and_unknown_commands_fail_loudly() -> None:
    redis = MemoryRedis()
    with pytest.raises(NotImplementedError):
        redis.eval("return 1", 0)
    with pytest.raises(AttributeError):
        redis.xinfo_consumers("stream", "g")
    with pytest.raises(NotImplementedError):
        redis.execute_command("OBJECT", "ENCODING", "k")


def test_xsetid_moves_a_streams_id_forward_only() -> None:
    redis = MemoryRedis()
    redis.xadd("s", {"n": "1"}, id="5-1")
    redis.execute_command("XSETID", "s", "9-0")
    assert redis.xinfo_stream("s")["last-generated-id"] == "9-0"
    with pytest.raises(ValueError):
        redis.execute_command("XSETID", "s", "1-0")
    assert MemoryRedis._id_key(redis.xadd("s", {"n": "2"})) > (9, 0)


def test_consumer_groups_deliver_new_entries_then_this_consumers_pending() -> None:
    redis = MemoryRedis()
    redis.xgroup_create("s", "g", id="0", mkstream=True)
    with pytest.raises(RuntimeError, match="BUSYGROUP"):
        redis.xgroup_create("s", "g", id="0", mkstream=True)
    first, second = redis.xadd("s", {"n": "1"}), redis.xadd("s", {"n": "2"})
    assert [e[0] for e in redis.xreadgroup("g", "c1", {"s": ">"}, count=1)[0][1]] == [first]
    assert [e[0] for e in redis.xreadgroup("g", "c1", {"s": ">"})[0][1]] == [second]
    assert redis.xreadgroup("g", "c1", {"s": ">"}) == []
    assert [e[0] for e in redis.xreadgroup("g", "c1", {"s": "0"})[0][1]] == [first, second]
    assert redis.xack("s", "g", first) == 1
    assert redis.xautoclaim("s", "g", "c2", min_idle_time=0, justid=True) == [second]  # the ids alone, as redis-py
    assert redis.xreadgroup("g", "c1", {"s": "0"}) == []
    redis.xdel("s", second)
    assert redis.xreadgroup("g", "c2", {"s": "0"})[0][1] == [(second, {})]


def _counts(redis: MemoryRedis) -> tuple:
    stream, (group,) = redis.xinfo_stream("s"), redis.xinfo_groups("s")
    return (stream["entries-added"], stream["length"], stream["recorded-first-entry-id"], stream["max-deleted-entry-id"],
            group["entries-read"], group["last-delivered-id"], group["lag"])


def test_stream_and_group_counts_read_as_a_valkeys_do_across_a_trim() -> None:
    """Each line is what Valkey 8.1 and 9.1 answer after the same commands.

    A trim moves no count: the group's lag stays a number where entries it had not read are gone, and its
    next read puts its count right. Only an ``XDEL`` of an unread entry makes the lag unknown.
    """
    redis = MemoryRedis()
    redis.xgroup_create("s", "g", id="0", mkstream=True)
    for n in range(1, 5):
        redis.xadd("s", {"n": str(n)}, id=f"{n}-0")
    assert _counts(redis) == (4, 4, "1-0", "0-0", None, "0-0", 4)  # a new group has no place in the count
    redis.xreadgroup("g", "c", {"s": ">"}, count=1)
    redis.xack("s", "g", "1-0"), redis.xdel("s", "1-0")
    assert _counts(redis) == (4, 3, "2-0", "1-0", 1, "1-0", 3)
    redis.xtrim("s", maxlen=1)  # 2-0 and 3-0 go unread
    assert _counts(redis) == (4, 1, "4-0", "1-0", 1, "1-0", 1)
    redis.xreadgroup("g", "c", {"s": ">"})
    redis.xack("s", "g", "4-0"), redis.xdel("s", "4-0")
    assert _counts(redis) == (4, 0, "0-0", "4-0", 4, "4-0", 0)
    for n in range(5, 9):
        redis.xadd("s", {"n": str(n)}, id=f"{n}-0")
    redis.xdel("s", "7-0")  # deleted unread: the one case the lag is unknown
    assert _counts(redis) == (8, 3, "5-0", "7-0", 4, "4-0", None)
    redis.xreadgroup("g", "c", {"s": ">"})
    assert _counts(redis) == (8, 3, "5-0", "7-0", 8, "8-0", 0)


def test_a_takeover_drops_and_names_the_pending_entries_a_trim_took() -> None:
    """What Valkey 8.1 and 9.1 answer: trimmed pending entries count toward the call's count and leave the pending list."""
    redis = MemoryRedis()
    redis.xgroup_create("s", "g", id="0", mkstream=True)
    for n in range(1, 9):
        redis.xadd("s", {"n": str(n)}, id=f"{n}-0")
    redis.xreadgroup("g", "dead", {"s": ">"})
    redis.xtrim("s", maxlen=2)  # 1-0 to 6-0 go while pending
    assert redis.xautoclaim("s", "g", "p", min_idle_time=0, count=4) == ["5-0", [], ["1-0", "2-0", "3-0", "4-0"]]
    assert redis.xautoclaim("s", "g", "p", min_idle_time=0, count=4, justid=True) == ["7-0", "8-0"]  # 5-0, 6-0 unnamed
    # The caller's own entries are taken again once idle that long; ones not idle are left.
    assert redis.xautoclaim("s", "g", "p", min_idle_time=0, count=4) == ["0-0", [("7-0", {"n": "7"}), ("8-0", {"n": "8"})], []]
    assert redis.xautoclaim("s", "g", "p", min_idle_time=60_000) == ["0-0", [], []]
    assert [entry_id for entry_id, _ in redis.xreadgroup("g", "p", {"s": "0"})[0][1]] == ["7-0", "8-0"]


def test_pin_redis_manager_routes_every_client_to_the_store(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    from motet.core.distributed import redis_manager
    from motet.core.distributed.task_control import control_key, request_scope_cancel

    redis = MemoryRedis()
    async_redis = pin_redis_manager(monkeypatch, redis)
    manager = redis_manager.UnifiedRedisManager()

    assert redis_manager.get_sync_redis_client("any") is redis
    assert manager.get_sync_client("any") is redis
    assert redis_manager.get_redis_client("any") is async_redis
    assert manager.get_client("any") is async_redis

    assert asyncio.run(async_redis.set("k", "v")) is True
    assert redis.get("k") == "v"

    payload = request_scope_cancel("cmd-1", reason="boom", tenant_id="acme", source="test")
    assert payload["action"] == "cancel"
    assert redis.exists(control_key("cmd-1", tenant_id="acme")) == 1
    assert redis.ttl(control_key("cmd-1", tenant_id="acme")) > 0
