"""
Motet - Platform members (unit)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-24

Description:
    Every platform member serves at once, on one shared clock: each holds
    its own lease and reads only while it is safe to read under, stopping
    (exiting) before it could lapse; a renew that finds the lease gone, or
    cannot renew in time, ends the member. At boot a member fails only what
    its own consumer was delivered in an earlier life. A sweep handles
    members whose lease is gone: what is left on a lost member's own stream
    is failed, its seat locks of both kinds dropped and its row forgotten,
    while its role entries are left to the reclaim and a live member is never
    touched. The status line says ok, stale, down or degraded (a live member
    reports platform commands missing) and counts live members; the status
    row carries the member's platform command check. The readiness check a
    restart waits on passes only for this container's own member, fresh and
    with every platform command.

Dependencies:
    - motet.core.workers.platform_member
    - tests.fixtures.memory_redis: the lease keys with a controllable clock

Usage:
    pytest tests/unit/workers/test_platform_member.py -q
"""

from __future__ import annotations

import json
import types

import pytest

from motet.core.workers import platform_member as pm
from tests.fixtures import memory_redis as memory_redis_module
from tests.fixtures.memory_redis import MemoryRedis

pytestmark = pytest.mark.unit


class _Clock:
    """One clock for the members (monotonic) and for Valkey's key expiry."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def world(monkeypatch):
    clock = _Clock()
    redis = MemoryRedis()
    redis.ping = lambda: True  # type: ignore[attr-defined]
    monkeypatch.setattr(memory_redis_module, "time", types.SimpleNamespace(time=clock))
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", lambda *_a, **_k: redis)
    exits: list = []
    monkeypatch.setattr(pm, "_ACTIVE", None)

    def member(name: str) -> pm.PlatformMember:
        # Each member has its own worker id (platform_a) and consumer name
        # (the raw MOTET_WORKER_ID, platform_a).
        return pm.PlatformMember(f"platform_{name}", consumer=f"platform_{name}", ttl_seconds=6, member=name,
                                 clock=clock, exit_process=lambda code, n=name: exits.append((n, code)))

    return types.SimpleNamespace(clock=clock, redis=redis, exits=exits, member=member)


def _lease(name: str) -> str:
    return f"{pm.MEMBER_LEASE_PREFIX}{name}"


def test_every_member_joins_at_once_under_its_own_lease(world) -> None:
    a, b = world.member("a"), world.member("b")
    a.join()
    b.join()
    assert world.redis.get(_lease("a")) == a.token and world.redis.get(_lease("b")) == b.token
    rows = world.redis.hgetall(pm.MEMBERS_KEY)
    assert json.loads(rows["a"])["worker_id"] == "platform_a" and json.loads(rows["b"])["worker_id"] == "platform_b"
    assert pm.member_lock_holder() == b.token  # the last to join in this process


def test_a_member_reads_only_while_its_lease_is_safe_and_exits_before_it_lapses(world) -> None:
    a = world.member("a")
    a.join()
    assert a.read_block_ms(2000) == 2000
    world.clock.now += 3.5  # 2.5 s of lease left, minus the safety margin: a shorter read
    assert a.read_block_ms(2000) == 1000
    world.clock.now += 1.0  # inside the margin: stop and exit
    assert a.read_block_ms(2000) == 0
    assert world.exits == [("a", pm.LEASE_LOST_EXIT_CODE)]


def test_a_lost_member_has_stopped_reading_before_another_can_see_it_lost(world) -> None:
    """The member dies without releasing: its last permitted read ends before its lease key lapses."""
    a = world.member("a")
    a.join()
    last_read_end = None
    lost_at = None
    for _ in range(200):  # 20 s in 0.1 s steps
        if not world.exits:
            block = a.read_block_ms(2000)
            if block > 0:
                last_read_end = world.clock.now + block / 1000.0
        if lost_at is None and not world.redis.exists(_lease("a")):
            lost_at = world.clock.now
        world.clock.now += 0.1
    assert lost_at is not None and last_read_end is not None
    assert last_read_end <= lost_at - 1.0, (last_read_end, lost_at)


def test_a_renew_keeps_the_lease_and_a_lapsed_one_ends_the_member(world) -> None:
    a = world.member("a")
    a.join()
    world.clock.now += 4.0
    assert a.renew_once() is True
    assert a.read_block_ms(2000) == 2000  # renewed from now: a full read again
    world.redis.delete(_lease("a"))  # gone: another member may already have swept this one
    assert a.renew_once() is False
    assert world.exits == [("a", pm.LEASE_LOST_EXIT_CODE)] and "lapsed" in a.lost_reason


def test_an_unreachable_valkey_ends_the_member_only_when_the_lease_could_lapse(world, monkeypatch) -> None:
    a = world.member("a")
    a.join()
    monkeypatch.setattr(a._lock, "renew_sync", lambda: False)
    world.redis.ping = lambda: (_ for _ in ()).throw(ConnectionError("down"))  # type: ignore[attr-defined]
    world.clock.now += 2.0
    assert a.renew_once() is True and world.exits == []
    world.clock.now += 3.0
    assert a.renew_once() is False and world.exits == [("a", pm.LEASE_LOST_EXIT_CODE)]


def _record_failures(monkeypatch) -> tuple:
    failed_on: list = []
    monkeypatch.setattr("motet.core.distributed.command_reclaim.fail_delivered_on_stream",
                        lambda stream, **kw: failed_on.append((stream, kw.get("consumer_name"))) or ["c1"])
    swept: list = []
    monkeypatch.setattr("motet.core.distributed.command_reclaim.fail_worker_commands",
                        lambda worker_id, **kw: swept.append(worker_id) or {"failed": ["c2"]})
    return failed_on, swept


STREAMS = ["worker.platform_b", "worker.platform", "worker.platform:wake", "command_processing"]


def test_at_boot_a_member_fails_only_its_own_earlier_life(world, monkeypatch) -> None:
    a, b = world.member("a"), world.member("b")
    a.join()  # live
    b.join()
    failed_on, swept = _record_failures(monkeypatch)
    report = b.sweep(STREAMS, at_boot=True)
    assert failed_on == [(s, "platform_b") for s in STREAMS]  # never platform_a: it is live
    assert swept == [] and report["live_members"] == ["a"] and report["lost_members"] == []


def test_a_sweep_clears_a_lost_member_and_never_touches_a_live_one(world, monkeypatch) -> None:
    a, b, c = world.member("a"), world.member("b"), world.member("c")
    a.join()
    b.join()
    c.join()
    world.redis.delete(_lease("a"))  # a died: its lease lapsed
    world.redis.set("lock:platform:seats:ensure:acme", a.token)
    world.redis.set("lock:platform:seats:lock:mcp_1", a.token)
    world.redis.set("lock:platform:kv_rebuild:acme", a.token)
    world.redis.set("lock:platform:tenant_migrate:acme", a.token)
    world.redis.set("lock:platform:job:imf.tenant_valkeys.migrate_asleep", a.token)
    world.redis.set("lock:platform:job:imf.seats.roll", c.token)
    # Held by a member that has its lease and not yet its row: live, so its lock stands.
    world.redis.set(_lease("new"), "platform/member/new")
    world.redis.set("lock:platform:job:imf.audit.retention", "platform/member/new")
    world.redis.set("lock:platform:seats:ensure:hooli", c.token)
    world.redis.set("lock:platform:seats:lock:workspace_2", c.token)
    world.redis.set("lock:platform:seats:ensure:initech", "4242")  # another process (a pid)
    failed_on, swept = _record_failures(monkeypatch)
    aged: list = []
    monkeypatch.setattr("motet.core.distributed.command_reclaim.age_delivered",
                        lambda stream, consumer, **kw: aged.append((stream, consumer)) or 2)
    report = b.sweep()
    assert report["lost_members"] == ["a"] and report["live_members"] == ["c"]
    # Its role entries are aged past the reclaim idle: the next reclaim pass takes them.
    assert sorted(aged) == [("worker.platform", "platform_a"), ("worker.platform:wake", "platform_a")]
    assert report["aged_role_entries"] == 4
    # Nothing reads a lost member's own stream again; its role entries are the reclaim's.
    assert swept == ["platform_a"] and failed_on == []
    assert sorted(report["dropped_locks"]) == [
        "lock:platform:job:imf.tenant_valkeys.migrate_asleep", "lock:platform:kv_rebuild:acme",
        "lock:platform:seats:ensure:acme", "lock:platform:seats:lock:mcp_1", "lock:platform:tenant_migrate:acme"]
    assert world.redis.get("lock:platform:job:imf.seats.roll") == c.token
    assert world.redis.get("lock:platform:job:imf.audit.retention") == "platform/member/new"
    assert world.redis.get("lock:platform:seats:ensure:hooli") == c.token and world.redis.get("lock:platform:seats:lock:workspace_2") == c.token
    assert world.redis.get("lock:platform:seats:ensure:initech") == "4242"
    assert "a" not in world.redis.hgetall(pm.MEMBERS_KEY)  # swept once
    assert b.sweep()["lost_members"] == []


def test_a_member_whose_peers_leases_cannot_be_read_sweeps_nothing(world, monkeypatch) -> None:
    a, b = world.member("a"), world.member("b")
    a.join()
    b.join()
    world.redis.delete(_lease("a"))
    monkeypatch.setattr(world.redis, "exists", lambda *_k: (_ for _ in ()).throw(ConnectionError("down")))
    _failed_on, swept = _record_failures(monkeypatch)
    assert b.sweep()["lost_members"] == [] and swept == []  # unknown is not lost


def test_the_status_line_is_ok_stale_or_down_and_counts_live_members(world) -> None:
    redis = world.redis
    assert pm.platform_status(redis, now=2000.0)["status"] == "down"
    redis.hset(pm.MEMBERS_KEY, "a", json.dumps({"updated_at": 1995.0, "lanes": {}}))
    redis.hset(pm.MEMBERS_KEY, "b", json.dumps({"updated_at": 1999.0}))
    redis.hset(pm.MEMBERS_KEY, "old", json.dumps({"updated_at": 1000.0}))
    status = pm.platform_status(redis, now=2000.0)
    assert status["status"] == "ok" and status["heartbeat_age_seconds"] == 1.0 and status["members_live"] == 2
    later = pm.platform_status(redis, now=2012.0)
    assert later["status"] == "ok" and later["members_live"] == 1  # a is stale, b still fresh
    assert pm.platform_status(redis, now=2030.0)["status"] == "stale"


def test_a_graceful_release_lets_the_others_sweep_it_at_once(world, monkeypatch) -> None:
    a, b = world.member("a"), world.member("b")
    a.join()
    b.join()
    a.release()
    assert not world.redis.exists(_lease("a")) and "a" not in world.redis.hgetall(pm.MEMBERS_KEY)


def test_a_member_missing_platform_commands_makes_the_status_degraded(world) -> None:
    redis = world.redis
    redis.hset(pm.MEMBERS_KEY, "a", json.dumps({"worker_id": "platform_a", "updated_at": 1999.0,
                                                "commands_ok": False, "missing_commands": ["core.ensure_tenant_seat"],
                                                "registry_size": 16, "boot_id": "b00t"}))
    redis.hset(pm.MEMBERS_KEY, "b", json.dumps({"worker_id": "platform_b", "updated_at": 1999.0}))
    status = pm.platform_status(redis, now=2000.0)
    assert status["status"] == "degraded"
    assert status["members_missing_commands"] == 1 and status["missing_commands"] == ["core.ensure_tenant_seat"]
    # b has not reported a check yet and still serves: the command is not refused.
    assert pm.platform_members_lacking("core.ensure_tenant_seat", status) is None
    redis.hdel(pm.MEMBERS_KEY, "b")
    only_a = pm.platform_status(redis, now=2000.0)
    assert [m["boot_id"] for m in pm.platform_members_lacking("core.ensure_tenant_seat", only_a)] == ["b00t"]
    assert pm.platform_members_lacking("core.deploy_bundle", only_a) is None


def test_the_status_row_carries_the_platform_command_check(world, monkeypatch) -> None:
    monkeypatch.setattr("motet.core.workers.platform_commands.check_platform_commands",
                        lambda **_k: {"commands_ok": False, "missing_commands": ["core.ensure_tenant_seat"],
                                      "registry_size": 16, "boot_id": "b00t"})
    a = world.member("a")
    a.join()
    a._write_member(a._commands_status())
    row = json.loads(world.redis.hgetall(pm.MEMBERS_KEY)["a"])
    assert row["commands_ok"] is False and row["missing_commands"] == ["core.ensure_tenant_seat"]
    assert row["boot_id"] == "b00t" and row["registry_size"] == 16


def test_a_container_is_ready_only_for_its_own_fresh_member_with_every_command(world, monkeypatch, capsys) -> None:
    """A restart waits on this before it replaces the next member: another container's row never counts."""
    monkeypatch.setattr(pm.time, "time", world.clock)
    monkeypatch.setattr(pm, "_sync_client", lambda: world.redis)
    monkeypatch.setattr(pm.socket, "gethostname", lambda: "new1")

    def row(member: str, **fields) -> None:
        world.redis.hset(pm.MEMBERS_KEY, member, json.dumps({"updated_at": world.clock.now, **fields}))

    def check() -> tuple:
        return pm.main(), capsys.readouterr().out.strip()

    row("old1-9-aaaaaa", commands_ok=True)  # the other member, serving
    assert check() == (1, "platform member of new1 is not ready: no status row of this container yet")

    row("new1-9-bbbbbb")  # joined, no command check yet
    assert check()[0] == 1

    row("new1-9-bbbbbb", commands_ok=False, missing_commands=["core.ensure_tenant_seat"])
    assert check() == (1, "platform member of new1 is not ready: platform commands missing: core.ensure_tenant_seat")

    row("new1-9-bbbbbb", commands_ok=True)
    assert check() == (0, f"{pm.READY_MARKER} new1-9-bbbbbb")

    world.clock.now += pm.STALE_HEARTBEAT_S + 1  # it stopped writing
    assert check()[0] == 1

