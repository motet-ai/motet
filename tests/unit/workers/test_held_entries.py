"""
Motet - Tests: a worker never starts an entry it is still running a second time

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-08

Description:
    A worker's listen reclaims entries left unacknowledged past the broker's
    idle timeout. A command that runs longer than that timeout is still
    unacknowledged, so these tests hold the listen to three things: an entry
    the worker is running is skipped when a reclaim hands it back, it is
    re-claimed on a timer so no other consumer takes it, and it can be
    reclaimed again once it is acknowledged.

Dependencies:
    - motet.core.workers.taskiq_app: StampedStreamBroker's listen loop
    - pytest: monkeypatch for the Redis client and the broker's streams

Usage:
    pytest tests/unit/workers/test_held_entries.py -q

Notes:
    - The Valkey is a fake connection: one fresh read, then reclaims that
      return whatever the test queued.
"""

from __future__ import annotations

import asyncio
from typing import Any, Dict, List, Tuple

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError

from motet.core.workers import taskiq_app

pytestmark = pytest.mark.unit

STREAM = "acme:worker.core_1"
Entry = Tuple[bytes, Dict[bytes, bytes]]


def _entry(entry_id: str) -> Entry:
    return entry_id.encode(), {b"data": b"{}"}


class _Lock:
    async def acquire(self) -> bool:
        return True

    async def release(self) -> None:
        return None


class _Pipe:
    def __init__(self, conn: "_Conn") -> None:
        self.conn = conn

    def lock(self, *_a: Any, **_kw: Any) -> _Lock:
        return _Lock()

    async def xautoclaim(self, **_kw: Any) -> None:
        return None

    async def execute(self) -> List[Any]:
        reclaimed = self.conn.reclaims.pop(0) if self.conn.reclaims else []
        return [True, [b"0-0", reclaimed, []], True]


class _Conn:
    """Each read returns the next queued batch of fresh entries; each reclaim the next queued batch of idle ones."""

    def __init__(self, broker: Any, fresh: List[List[Entry]], reclaims: List[List[Entry]]) -> None:
        self.broker, self.fresh, self.reclaims = broker, fresh, reclaims
        self.claims: List[Tuple[str, List[str]]] = []
        self.acked: List[str] = []
        self.fail_claims = False

    async def __aenter__(self) -> "_Conn":
        return self

    async def __aexit__(self, *_exc: Any) -> None:
        return None

    def pipeline(self) -> _Pipe:
        return _Pipe(self)

    async def xreadgroup(self, *_a: Any, **_kw: Any) -> Any:
        if not self.fresh:
            self.broker.queue_name = "stop"
            return []
        return [(STREAM.encode(), self.fresh.pop(0))]

    async def xclaim(self, stream: str, _group: str, _consumer: str, **kw: Any) -> List[Any]:
        if self.fail_claims:
            raise RedisConnectionError("the Valkey is restarting")
        self.claims.append((stream, list(kw["message_ids"])))
        return []

    async def xack(self, _stream: str, _group: str, entry_id: Any) -> int:
        self.acked.append(taskiq_app.redis_text(entry_id))
        return 1


@pytest.fixture
def listen(monkeypatch: pytest.MonkeyPatch) -> Any:
    broker = taskiq_app.broker
    monkeypatch.setattr(broker, "queue_name", STREAM)
    monkeypatch.setattr(broker, "additional_streams", {})
    monkeypatch.setattr(broker, "_held", None)
    monkeypatch.setattr(taskiq_app, "AUTOCLAIM_EVERY_S", 0.0)

    def _listen(conn: _Conn, *, ack: bool = False) -> List[str]:
        monkeypatch.setattr(taskiq_app, "Redis", lambda connection_pool=None: conn)
        pool = object()
        monkeypatch.setattr(broker, "_pool_for", lambda stream: pool if stream != "stop" else object())
        delivered: List[str] = []

        async def _drain() -> None:
            async for message in broker._listen_on(pool):
                delivered.append("delivered")
                if ack:
                    await message.ack()

        asyncio.run(_drain())
        return delivered

    return _listen


def test_an_entry_still_running_here_is_not_delivered_again_when_a_reclaim_hands_it_back(listen: Any) -> None:
    broker = taskiq_app.broker
    conn = _Conn(broker, fresh=[[_entry("1-0")], [_entry("2-0")]], reclaims=[[_entry("1-0")], [_entry("1-0"), _entry("9-0")]])
    delivered = listen(conn)
    # 1-0 and 2-0 fresh, 9-0 from a lost consumer; 1-0 never a second time
    assert len(delivered) == 3
    assert broker._held == {STREAM: {"1-0", "2-0", "9-0"}}


def test_an_acknowledged_entry_is_no_longer_held(listen: Any) -> None:
    broker = taskiq_app.broker
    conn = _Conn(broker, fresh=[[_entry("1-0")], [_entry("2-0")]], reclaims=[[], [_entry("1-0")]])
    delivered = listen(conn, ack=True)
    # acknowledged, then handed back by a reclaim (its acknowledgement was lost): it runs again
    assert len(delivered) == 3
    assert conn.acked == ["1-0", "2-0", "1-0"]
    assert not broker._held


def test_a_worker_re_claims_what_it_is_running_on_a_timer(listen: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    broker = taskiq_app.broker
    monkeypatch.setattr(taskiq_app, "HELD_REFRESH_S", 0.0)
    conn = _Conn(broker, fresh=[[_entry("1-0")], [_entry("2-0")]], reclaims=[])
    listen(conn)
    # the timer starts at the first pass that finds an entry held, and the next pass re-claims
    assert conn.claims == [(STREAM, ["1-0", "2-0"])]


def test_a_refused_re_claim_does_not_end_the_listen(listen: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    broker = taskiq_app.broker
    monkeypatch.setattr(taskiq_app, "HELD_REFRESH_S", 0.0)
    conn = _Conn(broker, fresh=[[_entry("1-0")], [_entry("2-0")]], reclaims=[])
    conn.fail_claims = True
    assert len(listen(conn)) == 2
