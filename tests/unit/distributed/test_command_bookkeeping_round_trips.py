"""
Motet - Tests: a command's bookkeeping costs few Valkey round trips

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-02

Description:
    Every command a worker runs moves its active-command count twice.
    Those writes run on the worker's event loop, so each round trip they
    make is time no other command gets. These tests hold the count of round
    trips and what the writes mean, on a real Valkey (the count moves in a
    Lua script).

Dependencies:
    - redis-py against the unit suite's Valkey (``MOTET_REDIS_URL``), counted by round trip
    - motet.core.distributed.readiness_scripts: the script and its "row missing" answer

Usage:
    pytest tests/unit/distributed/test_command_bookkeeping_round_trips.py -q

Notes:
    - A pipeline's ``execute`` is one round trip, however many commands it
      carries; a direct command is one.
    - Each test uses a scope of its own and deletes its keys after.
"""

import os
import uuid
from typing import Any, Iterator, List, Tuple

import pytest
import redis

from motet.core.distributed.worker_readiness import WorkerReadinessService


class _Counted(redis.Redis):
    """A real client that counts round trips: one per direct command, one per pipeline executed."""

    trips: List[str]

    def execute_command(self, *args: Any, **options: Any) -> Any:
        self.trips.append(str(args[0]).lower())
        return super().execute_command(*args, **options)

    def pipeline(self, transaction: bool = True, shard_hint: Any = None) -> Any:
        pipe = super().pipeline(transaction=transaction, shard_hint=shard_hint)
        execute = pipe.execute
        trips = self.trips

        def _execute(*args: Any, **kwargs: Any) -> Any:
            trips.append("pipeline")
            return execute(*args, **kwargs)

        pipe.execute = _execute  # type: ignore[method-assign]
        return pipe


@pytest.fixture
def service(monkeypatch: pytest.MonkeyPatch) -> Iterator[Tuple[WorkerReadinessService, _Counted, str]]:
    store = _Counted.from_url(os.environ.get("MOTET_REDIS_URL", "redis://localhost:6379/15"))
    store.trips = []
    try:
        store.ping()
    except redis.exceptions.ConnectionError:
        pytest.skip("no Valkey on MOTET_REDIS_URL")
    scope = f"rt-{uuid.uuid4().hex[:8]}"
    readiness = WorkerReadinessService.__new__(WorkerReadinessService)
    readiness.redis_client = store
    monkeypatch.setattr(readiness, "scope_of", lambda worker_id: scope, raising=False)
    monkeypatch.setattr(readiness, "registration_key", lambda worker_id, s: f"{s}:worker:registration:{worker_id}",
                        raising=False)
    monkeypatch.setattr(readiness, "registered_set", lambda s: f"{s}:worker:registered", raising=False)
    # A Valkey that has run the script before (a fresh one gets it whole once: the test below).
    from motet.core.distributed.readiness_scripts import ADJUST_ACTIVE_COMMANDS_SCRIPT

    store.script_load(ADJUST_ACTIVE_COMMANDS_SCRIPT)
    store.trips.clear()
    yield readiness, store, scope
    store.delete(f"{scope}:worker:registration:core_1", f"{scope}:worker:registered")
    store.close()


def _members(store: _Counted, scope: str) -> set:
    return {m.decode() if isinstance(m, bytes) else m for m in store.smembers(f"{scope}:worker:registered")}


def test_the_active_count_moves_in_one_round_trip_and_only_for_a_registered_worker(service: Any) -> None:
    readiness, store, scope = service
    key = f"{scope}:worker:registration:core_1"
    readiness.increment_active_commands("core_1")
    # Never invents a row for an unregistered worker, and takes back the id it added beside the script.
    assert store.trips == ["pipeline", "srem"] and not store.exists(key) and "core_1" not in _members(store, scope)

    store.hset(key, "state", "ready")
    store.trips.clear()
    readiness.increment_active_commands("core_1")
    readiness.increment_active_commands("core_1")
    assert store.trips == ["pipeline"] * 2  # the script and the set membership, one round trip each
    assert int(store.hget(key, "active_commands")) == 2 and store.hget(key, "last_heartbeat")
    # When a command last started or finished rides the same write: the idle sweep reads it.
    assert float(store.hget(key, "last_command_at")) > 0
    assert "core_1" in _members(store, scope)

    readiness.decrement_active_commands("core_1")
    readiness.decrement_active_commands("core_1")
    assert int(store.hget(key, "active_commands")) == 0
    store.trips.clear()
    readiness.decrement_active_commands("core_1")  # already at zero: the count never goes negative
    assert store.trips == ["pipeline"] and int(store.hget(key, "active_commands")) == 0


def test_a_valkey_that_has_not_loaded_the_script_gets_it_whole(service: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    readiness, store, scope = service
    key = f"{scope}:worker:registration:core_1"
    store.hset(key, "state", "ready")
    # A SHA no Valkey knows stands for a Valkey that started since (flushing the shared server's scripts would
    # reach other test processes).
    monkeypatch.setattr("motet.core.distributed.readiness_scripts.ADJUST_ACTIVE_COMMANDS_SHA", "0" * 40)
    store.trips.clear()
    readiness.increment_active_commands("core_1")
    assert store.trips == ["pipeline", "eval"] and int(store.hget(key, "active_commands")) == 1
    assert "core_1" in _members(store, scope)
