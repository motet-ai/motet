"""
Motet - Command Reclaim Integration Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-09-28

Description:
    On real Valkey, the reclaim script pulls a caller's command back from a
    worker stream only while the worker's consumer group has not delivered
    it: an entry queued before the group exists or after its last delivery
    goes, a delivered one stays, and a worker reading and a caller
    reclaiming the same entry never both get it. The platform's failure of
    a dead seat's commands skips acknowledged entries.

Dependencies:
    - Valkey at MOTET_REDIS_URL (the Docker test stack)
    - motet.core.distributed.command_reclaim

Usage:
    docker-compose -f tests/docker-compose.test.yml run --rm test-runner \\
        python -m pytest tests/integration/test_command_reclaim.py -q

Notes:
    - Entries carry a Taskiq-shaped message: the waiter id is its task_id.
    - The failed-outcome writer is recorded, not run (the outcome store is
      covered by its own tests).
"""

from __future__ import annotations

import json
import threading
import uuid

import pytest

pytestmark = [pytest.mark.integration, pytest.mark.requires_redis]


def _message(waiter: str) -> dict:
    envelope = {"envelope": {"command_id": f"c-{waiter}", "command_type": "x", "tenant_id": "acme"}}
    return {"data": json.dumps({"task_id": waiter, "task_name": "process", "args": [json.dumps(envelope)],
                                "labels": {}, "kwargs": {}})}


@pytest.fixture
def stream():
    from motet.core.distributed.redis_manager import get_sync_redis_client

    redis = get_sync_redis_client("command_reclaim_it")
    worker = f"it-{uuid.uuid4().hex[:8]}"
    yield redis, worker, f"worker.{worker}"
    redis.delete(f"worker.{worker}")


def test_only_an_undelivered_command_is_pulled_back(stream) -> None:
    from motet.core.distributed.command_reclaim import reclaim_undelivered

    redis, worker, key = stream
    assert reclaim_undelivered(worker, "w0", redis) is False  # no stream
    redis.xadd(key, _message("early"))
    assert reclaim_undelivered(worker, "early", redis) is True  # queued before the seat ever listened
    for waiter in ("w1", "w2"):
        redis.xadd(key, _message(waiter))
    redis.xgroup_create(key, "motet", id="0")
    redis.xreadgroup("motet", "seat", {key: ">"}, count=1)  # w1 delivered
    redis.xadd(key, _message("w3"))
    assert reclaim_undelivered(worker, "w1", redis) is False
    assert reclaim_undelivered(worker, "w2", redis) is True
    assert reclaim_undelivered(worker, "w3", redis) is True
    assert reclaim_undelivered(worker, "unknown", redis) is False
    assert redis.xlen(key) == 1


def test_a_worker_reading_and_a_caller_reclaiming_never_both_get_it(stream) -> None:
    from motet.core.distributed.command_reclaim import reclaim_undelivered

    redis, worker, key = stream
    redis.xgroup_create(key, "motet", id="$", mkstream=True)
    waiters = [f"r{i}" for i in range(200)]
    for waiter in waiters:
        redis.xadd(key, _message(waiter))
    read: list = []
    reclaimed: list = []

    def _read() -> None:
        while True:
            got = redis.xreadgroup("motet", "seat", {key: ">"}, count=7)
            if not got:
                return
            read.extend(json.loads(fields.get(b"data") or fields.get("data"))["task_id"] for _, fields in got[0][1])

    reader = threading.Thread(target=_read)
    reader.start()
    for waiter in reversed(waiters):
        if reclaim_undelivered(worker, waiter, redis):
            reclaimed.append(waiter)
    reader.join()
    assert set(read).isdisjoint(reclaimed)
    assert set(read) | set(reclaimed) == set(waiters)


def test_retiring_a_dead_seat_fails_what_is_open_and_skips_what_finished(stream, monkeypatch) -> None:
    from motet.core.distributed.command_reclaim import fail_delivered_commands, fail_worker_commands

    redis, worker, key = stream
    failed: list = []
    monkeypatch.setattr("motet.core.workers.command_tasks._persist_missing_wait_outcome",
                        lambda identity, waiter_id, state=None, error=None: failed.append(identity["command_id"]))
    for waiter in ("done", "running", "queued"):
        redis.xadd(key, _message(waiter))
    redis.xgroup_create(key, "motet", id="0")
    delivered = redis.xreadgroup("motet", "seat", {key: ">"}, count=2)
    redis.xack(key, "motet", delivered[0][1][0][0])  # "done" finished
    assert fail_delivered_commands(worker, redis_client=redis) == ["c-running"]
    assert fail_worker_commands(worker, redis_client=redis) == {"failed": ["c-queued"]}
    assert failed == ["c-running", "c-queued"] and not redis.exists(key)
