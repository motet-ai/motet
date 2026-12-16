"""
Motet - Tests: the round trips a command's bookkeeping no longer makes

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-07

Description:
    These tests hold how little a command's bookkeeping writes:

    - ``DistributedCommand.execute`` writes nothing and returns the result as
      is, whatever its size (the task layer writes the ``cmd:meta`` row and
      the outcome, which holds the result);
    - the outcome lives two times the command's timeout and at least five
      minutes, and "Show inputs and result" reads the result from it;
    - the transport's wake skips its outcome read and second signal for a
      waiter this process's body answered, once, and checks any other;
    - a worker's listen claims after a fetch that found work, at most every
      ``AUTOCLAIM_EVERY_S``.

Dependencies:
    - tests.fixtures.memory_redis: the Valkey stand-in for the outcome TTL
    - tests.fixtures.sealed_command_store: real sealed records for the content view

Usage:
    pytest tests/unit/workers/test_command_round_trip_cuts.py -q

Notes:
    - The readiness count's single round trip is held by
      ``tests/unit/distributed/test_command_bookkeeping_round_trips.py``.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any, Dict, List
from unittest.mock import MagicMock

import pytest

from tests.fixtures.memory_redis import MemoryRedis
from tests.fixtures.sealed_command_store import PROJECT, TENANT, SealedCommandStore


# --- DistributedCommand.execute ---


def _command(result: Any) -> Any:
    return SimpleNamespace(command_id="c1", get_command_type=lambda: "core.test", _do_execute=lambda stack: result)


def test_execute_writes_nothing_and_returns_the_result_as_is(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.commands.distributed import DistributedCommand

    manager = MagicMock()
    monkeypatch.setattr("motet.core.distributed.redis_command_data_manager.get_redis_command_data_manager",
                        lambda: manager)
    big = {"big": "x" * 500_000}
    assert DistributedCommand.execute(_command(big), {}) is big  # never stored apart, whatever its size
    assert manager.method_calls == []


def test_execute_hands_a_suspended_slice_back_as_is() -> None:
    from motet.core.commands.distributed import DistributedCommand

    suspended = {"status": "suspended", "resume_epoch": 2}
    assert DistributedCommand.execute(_command(suspended), {}) == suspended


# --- the outcome and the content view ---


def test_the_outcome_holds_the_result_for_two_times_the_timeout() -> None:
    from motet.core.distributed.redis_command_data_manager import RedisCommandDataManager

    redis = MemoryRedis()
    manager = RedisCommandDataManager(redis_client=redis, enable_encryption=False)
    envelope = {"status": "success", "command_id": "c1", "result": {"big": "x" * 500_000}}
    manager.store_command_wait_outcome("c1", envelope, tenant_id="acme", command_timeout_seconds=30)
    assert redis.ttl("acme:cmd:outcome:c1") == 300  # two times 30 s, at least five minutes
    manager.store_command_wait_outcome("c2", envelope, tenant_id="acme", command_timeout_seconds=3600)
    assert redis.ttl("acme:cmd:outcome:c2") == 7200
    assert manager.find_command_wait_outcome("c1", tenant_id="acme", project_id="default") == envelope
    assert manager.has_command_wait_outcome("c1", tenant_id="acme") and not manager.has_command_wait_outcome(
        "nope", tenant_id="acme")
    assert not redis.exists("acme:cmd:result:c1")  # nothing stored apart


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> SealedCommandStore:
    sealed = SealedCommandStore()
    monkeypatch.setattr("motet.core.distributed.redis_command_data_manager.get_redis_command_data_manager",
                        lambda: sealed.manager)
    monkeypatch.setattr("motet.core.security.encryption_service.get_encryption_service", lambda: sealed.keys)
    return sealed


def test_the_content_view_reads_a_small_result_from_the_outcome(store: SealedCommandStore) -> None:
    from motet.core.activity.content import working_state

    store.put_outcome("c1", {"status": "success", "command_id": "c1", "result": {"v": 1}})
    assert working_state(TENANT, PROJECT, "c1") == {"data": None, "result": {"v": 1}, "read_errors": {}}


# --- the transport's wake ---


@pytest.fixture
def wake(monkeypatch: pytest.MonkeyPatch) -> Dict[str, Any]:
    from motet.core.workers import command_tasks

    seen: Dict[str, Any] = {"signals": [], "checks": []}
    manager = MagicMock()
    manager.has_command_wait_outcome.side_effect = lambda cid, tenant_id=None: seen["checks"].append(cid) or True
    monkeypatch.setattr("motet.core.distributed.redis_command_data_manager.get_redis_command_data_manager",
                        lambda: manager)
    monkeypatch.setattr("motet.core.distributed.task_control.signal_command_result",
                        lambda waiter, tenant: seen["signals"].append(waiter))
    monkeypatch.setattr(command_tasks, "_answered_waiters", type(command_tasks._answered_waiters)())
    return seen


def _answer(waiter_id: str) -> None:
    from motet.core.workers.command_tasks import _store_and_signal_wait_outcome

    command = SimpleNamespace(command_id="c1", distributed_context=SimpleNamespace(
        tenant_id=TENANT, project_id=PROJECT, timeout_seconds=60))
    _store_and_signal_wait_outcome(command, {"status": "success", "command_id": "c1"}, waiter_id=waiter_id)


def test_the_wake_skips_a_waiter_the_body_answered_once(wake: Dict[str, Any]) -> None:
    from motet.core.workers.command_tasks import _persist_missing_wait_outcome

    _answer("w1")
    identity = {"command_id": "c1", "tenant_id": TENANT, "project_id": PROJECT}
    _persist_missing_wait_outcome(identity=identity, waiter_id="w1", state="SUCCESS")
    assert wake["signals"] == ["w1"] and wake["checks"] == []  # one signal, no outcome read
    _persist_missing_wait_outcome(identity=identity, waiter_id="w1", state="SUCCESS")
    assert wake["checks"] == ["c1"] and wake["signals"] == ["w1", "w1"]  # a second wake is checked in full


def test_the_wake_checks_a_waiter_this_process_did_not_answer(wake: Dict[str, Any]) -> None:
    from motet.core.workers.command_tasks import _persist_missing_wait_outcome

    _answer("w1")
    identity = {"command_id": "c2", "tenant_id": TENANT, "project_id": PROJECT}
    _persist_missing_wait_outcome(identity=identity, waiter_id="w2", state="SUCCESS")
    assert wake["checks"] == ["c2"] and wake["signals"] == ["w1", "w2"]


def test_the_answered_waiters_are_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.workers import command_tasks

    monkeypatch.setattr(command_tasks, "_answered_waiters", type(command_tasks._answered_waiters)())
    monkeypatch.setattr(command_tasks, "_ANSWERED_WAITERS_MAX", 3)
    for n in range(5):
        command_tasks._note_waiter_answered(f"w{n}")
    assert list(command_tasks._answered_waiters) == ["w2", "w3", "w4"]
    assert not command_tasks._take_waiter_answered("w0") and command_tasks._take_waiter_answered("w4")


# --- the listen's autoclaim ---


class _FakeLock:
    async def acquire(self) -> None:
        return None

    async def release(self) -> None:
        return None


class _FakePipe:
    def __init__(self, claims: List[str]) -> None:
        self._claims = claims

    def lock(self, key: str, timeout: Any = None) -> _FakeLock:
        return _FakeLock()

    async def xautoclaim(self, name: str, **_kwargs: Any) -> None:
        self._claims.append(name)

    async def execute(self) -> List[Any]:
        return [True, [b"0-0", [], []], True]


def test_the_listen_claims_at_most_every_autoclaim_period(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.workers import taskiq_app

    claims: List[str] = []
    fetches = iter([[(b"worker.w1", [(b"1-0", {b"data": b"x"})])], [], [(b"worker.w1", [(b"2-0", {})])],
                    [(b"worker.w1", [(b"3-0", {})])], [(b"worker.w1", [(b"4-0", {})])]])
    clock = iter([0.0, 0.0, 1.0, 2.0, 6.0, 6.0])

    class _FakeRedis:
        def __init__(self, connection_pool: Any) -> None:
            pass

        async def __aenter__(self) -> "_FakeRedis":
            return self

        async def __aexit__(self, *_a: Any) -> None:
            return None

        async def xreadgroup(self, *_a: Any, **_k: Any) -> Any:
            return next(fetches)

        def pipeline(self) -> _FakePipe:
            return _FakePipe(claims)

    pool = object()
    rounds = iter([pool] * 5 + [None])
    broker = taskiq_app.StampedStreamBroker.__new__(taskiq_app.StampedStreamBroker)
    broker.queue_name, broker.additional_streams = "worker.w1", {}
    broker.consumer_group_name, broker.consumer_name = "motet", "w1"
    broker.block, broker.count, broker.idle_timeout = 1, 10, 600_000
    broker.unacknowledged_lock_timeout, broker.unacknowledged_batch_size = 30, 100
    monkeypatch.setattr(broker, "_pool_for", lambda _stream: next(rounds), raising=False)

    async def _received(_stream: Any, msg_id: Any, _msg: Any) -> Any:
        return msg_id

    monkeypatch.setattr(broker, "_received", _received, raising=False)
    monkeypatch.setattr(taskiq_app, "Redis", _FakeRedis)
    monkeypatch.setattr(taskiq_app, "time", SimpleNamespace(monotonic=lambda: next(clock)))

    async def _drain() -> List[Any]:
        return [m async for m in broker._listen_on(pool)]

    assert asyncio.run(_drain()) == [b"1-0", b"2-0", b"3-0", b"4-0"]
    # Claims after the first fetch with work (t=0) and the one past five seconds (t=6), not at t=1 or t=2.
    assert claims == ["worker.w1", "worker.w1"]


def test_the_listen_goes_on_when_the_valkey_refuses_a_claim(monkeypatch: pytest.MonkeyPatch) -> None:
    """A full Valkey refuses the claim's lock; the worker keeps reading its queue."""
    from redis.exceptions import OutOfMemoryError

    from motet.core.workers import taskiq_app

    fetches = iter([[(b"worker.w1", [(b"1-0", {})])], [(b"worker.w1", [(b"2-0", {})])]])

    class _FullPipe(_FakePipe):
        async def execute(self) -> List[Any]:
            raise OutOfMemoryError("command not allowed when used memory > 'maxmemory'.")

    class _FakeRedis:
        def __init__(self, connection_pool: Any) -> None:
            pass

        async def __aenter__(self) -> "_FakeRedis":
            return self

        async def __aexit__(self, *_a: Any) -> None:
            return None

        async def xreadgroup(self, *_a: Any, **_k: Any) -> Any:
            return next(fetches)

        def pipeline(self) -> _FakePipe:
            return _FullPipe([])

    pool = object()
    rounds = iter([pool] * 2 + [None])
    broker = taskiq_app.StampedStreamBroker.__new__(taskiq_app.StampedStreamBroker)
    broker.queue_name, broker.additional_streams = "worker.w1", {}
    broker.consumer_group_name, broker.consumer_name = "motet", "w1"
    broker.block, broker.count, broker.idle_timeout = 1, 10, 600_000
    broker.unacknowledged_lock_timeout, broker.unacknowledged_batch_size = 30, 100
    monkeypatch.setattr(broker, "_pool_for", lambda _stream: next(rounds), raising=False)

    async def _received(_stream: Any, msg_id: Any, _msg: Any) -> Any:
        return msg_id

    monkeypatch.setattr(broker, "_received", _received, raising=False)
    monkeypatch.setattr(taskiq_app, "Redis", _FakeRedis)
    monkeypatch.setattr(taskiq_app, "AUTOCLAIM_EVERY_S", 0.0)

    async def _drain() -> List[Any]:
        return [m async for m in broker._listen_on(pool)]

    assert asyncio.run(_drain()) == [b"1-0", b"2-0"]
