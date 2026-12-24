"""
Motet - Platform lanes and member failover (integration)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-18

Description:
    On real Valkey: the platform worker's listen loop reads a lane only
    while it has a free slot (a full control lane leaves its entries on the
    stream while wakes keep flowing); two members hold their leases side by
    side and both read; an entry a live member keeps claimed is never
    reclaimed, and once its member stops claiming it the live member reruns
    a rerun-safe command and fails and acknowledges any other; an entry the
    sweep aged is taken on the next reclaim pass, without waiting the idle.

Dependencies:
    - Valkey at MOTET_REDIS_URL (the Docker test stack)
    - motet.core.workers.taskiq_app: StampedStreamBroker
    - motet.core.workers.platform_lanes, platform_member

Usage:
    docker-compose -f tests/docker-compose.test.yml run --rm test-runner \\
        python -m pytest tests/integration/test_platform_lanes_failover.py -q

Notes:
    - The members table, lease keys and role streams are per test, so a
      platform worker on the same Valkey is never touched.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid

import pytest

pytestmark = [pytest.mark.integration, pytest.mark.requires_redis]


def _entry(n: int) -> dict:
    return {"data": json.dumps({"task_id": f"t{n}", "task_name": "imf.noop", "args": [], "labels": {}, "kwargs": {}})}


def test_a_full_control_lane_leaves_its_entries_on_the_stream_while_wakes_flow() -> None:
    from motet.core.distributed.redis_manager import get_sync_redis_client
    from motet.core.workers.platform_lanes import StreamLanes
    from motet.core.workers.taskiq_app import StampedStreamBroker, broker_connect_args

    # A role of its own, so a platform member on the same Valkey never reads these streams.
    role = f"it-platform-{uuid.uuid4().hex[:8]}"
    worker = f"core_{role}_a"
    control, wake = f"worker.{role}", f"worker.{role}:wake"
    redis = get_sync_redis_client("platform_lanes_it")
    url, kwargs = broker_connect_args()
    # As a member's startup sets it: its own stream is the queue, the role's two streams beside it.
    broker = StampedStreamBroker(url=url, queue_name=f"worker.{worker}", consumer_group_name="motet",
                                 consumer_name=worker, xread_block=200, **kwargs)
    broker.additional_streams = {control: ">", wake: ">"}
    broker.lanes = StreamLanes(worker, [], {"wake": 2, "control": 1}, role=role)
    try:

        async def _run() -> None:
            await broker._declare_consumer_group()  # the groups start at "$": queue after them
            for n in range(4):
                redis.xadd(control, _entry(n))
                redis.xadd(wake, _entry(100 + n))
            stream = broker.listen()
            got = [await asyncio.wait_for(stream.__anext__(), 5) for _ in range(3)]
            assert sorted(m.lane for m in got) == ["control", "wake", "wake"]
            following = asyncio.ensure_future(stream.__anext__())
            done, _ = await asyncio.wait({following}, timeout=1.0)
            assert not done  # every lane is full: nothing more is started
            # Undelivered control entries stay on the stream (at most one read ahead into the backlog).
            assert redis.xpending(control, "motet")["pending"] <= 2 and redis.xlen(control) == 4
            first_wake = next(m for m in got if m.lane == "wake")
            broker.lanes.gate.give("wake", first_wake.stream, first_wake.entry_id)
            assert (await asyncio.wait_for(following, 5)).lane == "wake"

        asyncio.run(_run())
    finally:
        redis.delete(control, wake, f"worker.{worker}")


@pytest.fixture
def members(monkeypatch):
    """A members table and lease prefix of the test's own, so a platform worker on the same Valkey is never touched."""
    from motet.core.distributed.redis_manager import get_sync_redis_client
    from motet.core.workers import platform_member as pm

    tag = uuid.uuid4().hex[:8]
    monkeypatch.setattr(pm, "MEMBERS_KEY", f"motet:platform:members:it-{tag}")
    monkeypatch.setattr(pm, "MEMBER_LEASE_PREFIX", f"lock:platform:member:it-{tag}:")
    # A member that joins becomes the process's own; put back none, or every later test's job lock names it.
    monkeypatch.setattr(pm, "_ACTIVE", None)
    redis = get_sync_redis_client("platform_member_it")
    yield pm
    redis.delete(pm.MEMBERS_KEY, *(k for k in redis.scan_iter(match=f"lock:platform:member:it-{tag}:*")))


def _member(pm, name: str, exits: list):
    return pm.PlatformMember(f"core_it_platform_{name}", ttl_seconds=3, member=name,
                             exit_process=lambda code: exits.append((name, code)))


def test_two_members_hold_their_leases_side_by_side_and_both_read(members) -> None:
    exits: list = []
    a, b = _member(members, "a", exits), _member(members, "b", exits)
    a.join()
    b.join()
    a.start_renewing()
    b.start_renewing()
    deadline = time.monotonic() + 7.0  # more than two lease TTLs
    while time.monotonic() < deadline:
        assert a.read_block_ms(2000) > 0 and b.read_block_ms(2000) > 0
        time.sleep(0.2)
    assert exits == []
    assert b._live_members(b._member_rows()) == {"a"}
    a.release()
    b.release()


def _command_entry(n: int, command_type: str) -> dict:
    envelope = {"command_id": f"cmd-it-{n}-{uuid.uuid4().hex[:6]}", "command_type": command_type, "tenant_id": "platform"}
    return {"data": json.dumps({"task_id": f"waiter-{n}", "task_name": "imf.commands.process",
                                "args": [json.dumps({"envelope": envelope, "payload": {}})], "labels": {}, "kwargs": {}})}


def test_a_dead_members_role_entries_are_reclaimed_by_the_live_one(monkeypatch) -> None:
    """A member keeps what it runs claimed; once it stops, the live member reruns a rerun-safe command and fails the rest."""
    from redis.asyncio import Redis

    import motet.core.commands.builtin.tenancy  # noqa: F401  (registers the rerun-safe commands)
    from motet.core.distributed.redis_manager import get_sync_redis_client
    from motet.core.workers.platform_lanes import StreamLanes
    from motet.core.workers.taskiq_app import StampedStreamBroker, broker_connect_args

    role = f"it-platform-{uuid.uuid4().hex[:8]}"
    control, wake = f"worker.{role}", f"worker.{role}:wake"
    redis = get_sync_redis_client("platform_lanes_it")
    url, kwargs = broker_connect_args()

    def _broker(name: str) -> StampedStreamBroker:
        worker = f"core_{role}_{name}"
        broker = StampedStreamBroker(url=url, queue_name=f"worker.{worker}", consumer_group_name="motet",
                                     consumer_name=f"{role}_{name}", xread_block=200, **kwargs)
        broker.additional_streams = {control: ">", wake: ">"}
        broker.lanes = StreamLanes(worker, [], {"wake": 4, "control": 4}, role=role)
        broker.idle_timeout = 1500  # the reclaim idle, short for the test
        return broker

    failed: list = []
    monkeypatch.setattr("motet.core.distributed.command_reclaim.fail_message",
                        lambda data, detail: failed.append(json.loads(data)["task_id"]) or "c")
    a, b = _broker("a"), _broker("b")
    try:

        async def _run() -> None:
            await a._declare_consumer_group()
            await b._declare_consumer_group()
            redis.xadd(wake, _command_entry(1, "core.ensure_tenant_seat"))
            redis.xadd(control, _command_entry(2, "core.move_tenant_seats"))
            stream = a.listen()
            taken = [await asyncio.wait_for(stream.__anext__(), 5) for _ in range(2)]
            assert sorted(m.lane for m in taken) == ["control", "wake"]
            async with Redis(connection_pool=b.connection_pool) as conn_b, Redis(connection_pool=a.connection_pool) as conn_a:
                # While a keeps re-claiming them, nothing is idle long enough for b.
                for _ in range(4):
                    await asyncio.sleep(0.6)
                    await a._refresh_claims(conn_a)
                assert [m async for m in b._reclaim_idle(conn_b)] == []
                # a dies: no more claims. Past the reclaim idle, b takes both.
                await asyncio.sleep(2.0)
                rerun = [m async for m in b._reclaim_idle(conn_b)]
            assert [m.stream for m in rerun] == [wake]  # ensure_tenant_seat is rerun-safe
            assert failed == ["waiter-2"]  # a move is failed, and acknowledged
            assert redis.xpending(control, "motet")["pending"] == 0

        asyncio.run(_run())
    finally:
        redis.delete(control, wake, f"worker.core_{role}_a", f"worker.core_{role}_b")


def test_a_swept_members_role_entries_are_reclaimed_on_the_next_pass(monkeypatch) -> None:
    """Aged by the sweep, a lost member's entry is taken by the next reclaim pass, with the normal 30 s idle."""
    from redis.asyncio import Redis

    import motet.core.commands.builtin.tenancy  # noqa: F401
    from motet.core.distributed.command_reclaim import age_delivered
    from motet.core.distributed.redis_manager import get_sync_redis_client
    from motet.core.workers.platform_lanes import StreamLanes
    from motet.core.workers.taskiq_app import StampedStreamBroker, broker_connect_args

    role = f"it-platform-{uuid.uuid4().hex[:8]}"
    control, wake = f"worker.{role}", f"worker.{role}:wake"
    redis = get_sync_redis_client("platform_lanes_it")
    url, kwargs = broker_connect_args()

    def _broker(name: str) -> StampedStreamBroker:
        worker = f"core_{role}_{name}"
        broker = StampedStreamBroker(url=url, queue_name=f"worker.{worker}", consumer_group_name="motet",
                                     consumer_name=f"{role}_{name}", xread_block=200, **kwargs)
        broker.additional_streams = {control: ">", wake: ">"}
        broker.lanes = StreamLanes(worker, [], {"wake": 4, "control": 4}, role=role)
        broker.idle_timeout = 30_000  # the default reclaim idle
        return broker

    a, b = _broker("a"), _broker("b")
    try:

        async def _run() -> None:
            await a._declare_consumer_group()
            await b._declare_consumer_group()
            redis.xadd(wake, _command_entry(3, "core.ensure_tenant_seat"))
            taken = await asyncio.wait_for(a.listen().__anext__(), 5)
            assert taken.stream == wake
            async with Redis(connection_pool=b.connection_pool) as conn_b:
                assert [m async for m in b._reclaim_idle(conn_b)] == []  # held a moment ago: not idle
                assert age_delivered(wake, f"{role}_a") == 1  # a is lost: the sweep ages what it held
                rerun = [m async for m in b._reclaim_idle(conn_b)]
            assert [m.stream for m in rerun] == [wake]

        asyncio.run(_run())
    finally:
        redis.delete(control, wake, f"worker.core_{role}_a", f"worker.core_{role}_b")
