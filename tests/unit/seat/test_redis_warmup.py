"""
Motet - Seat guest: the golden's loopback Redis warm-up

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-09-26

Description:
    The golden runs the wake's Redis client code against a throwaway
    loopback server before its cut. Pins: real redis-py clients (sync and
    asyncio, RESP2 and RESP3) get replies of the right type for the
    commands the wake sends; the Redis URLs are restored afterwards; a
    failing run is logged, not raised; the golden's worker path runs the
    reconnect and the group declare inside the warm-up.

Dependencies:
    - redis-py (the seat's client)
    - motet.core.seat.redis_warmup, motet.core.seat.worker

Usage:
    pytest tests/unit/seat/test_redis_warmup.py -q
"""

from __future__ import annotations

import asyncio
import os

import pytest
import redis
import redis.asyncio as aredis

from motet.core.seat import redis_warmup
from motet.core.seat.redis_warmup import warm_redis_paths

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("protocol", [2, 3])
def test_the_loopback_server_answers_the_wake_commands_in_either_protocol(protocol: int) -> None:
    server = redis_warmup._LoopbackRedis()
    try:
        r = redis.Redis(port=server.port, username="golden", password="warmup", protocol=protocol, socket_timeout=2)
        assert r.ping() is True
        assert r.hset("worker:registration:x", mapping={"a": "1"}) == 1
        assert r.sadd("worker:ready", "x") == 1 and r.expire("k", 5) is True
        assert r.get("missing") is None and r.hget("h", "f") is None
        assert not r.hgetall("h") and not r.smembers("s")

        async def _async() -> None:
            c = aredis.Redis(port=server.port, protocol=protocol, socket_timeout=2)
            assert await c.xgroup_create("worker.x", "g", id="0", mkstream=True) is True
            assert not await c.xreadgroup("g", "c", {"worker.x": ">"}, block=50)
            await c.aclose()

        asyncio.run(_async())
    finally:
        server.close()


def test_warm_up_restores_the_urls_and_survives_a_failing_run(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOTET_REDIS_URL", "redis://10.0.0.1:6390/0")
    monkeypatch.delenv("MOTET_TASKIQ_BROKER_URL", raising=False)
    seen = {}

    def _run() -> None:
        seen["url"] = os.environ["MOTET_REDIS_URL"]
        assert redis.Redis.from_url(os.environ["MOTET_REDIS_URL"], socket_timeout=2).ping()
        raise RuntimeError("boom")

    lines = []
    warm_redis_paths(_run, log=lines.append)
    assert seen["url"].startswith("redis://golden:warmup@127.0.0.1:")
    assert os.environ["MOTET_REDIS_URL"] == "redis://10.0.0.1:6390/0"
    assert "MOTET_TASKIQ_BROKER_URL" not in os.environ
    assert any(line.startswith("REDIS_WARMUP_WARN RuntimeError") for line in lines)
    assert any(line.startswith("REDIS_PATHS_WARMED") for line in lines)


def test_the_golden_runs_the_wake_reconnect_and_group_declare_on_the_loopback(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.seat import worker

    calls = []
    monkeypatch.setattr(worker, "_reconnect_after_resume",
                        lambda: calls.append(("reconnect", os.environ["MOTET_REDIS_URL"].split("@")[0])))
    monkeypatch.setattr(worker, "_bind_listen_broker", lambda wid: calls.append(("bind", wid)))
    monkeypatch.setattr("motet.core.workers.worker_utils.get_worker_id", lambda: "core_fc_golden_blank")

    async def _declare() -> None:
        calls.append(("groups", None))

    monkeypatch.setattr("motet.core.workers.taskiq_app.broker._declare_consumer_group", _declare)
    worker._warm_wake_path()
    assert calls == [("reconnect", "redis://golden:warmup"), ("bind", "core_fc_golden_blank"), ("groups", None)]
