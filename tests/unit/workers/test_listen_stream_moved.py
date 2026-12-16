"""
Motet - A claimed blank's listen survives its blank stream's retirement (unit)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-03

Description:
    A claimed blank's listen loop may be blocked in XREADGROUP on its blank
    stream when the platform retires that stream after the claim. The read
    fails with NOGROUP; since the claim already moved the queue to the
    tenant stream, the loop reads the tenant stream next instead of
    crashing the receiver. A NOGROUP on the stream it still reads is raised.

Dependencies:
    - motet.core.workers.taskiq_app: the broker's listen loop

Usage:
    pytest tests/unit/workers/test_listen_stream_moved.py -q
"""

from __future__ import annotations

import asyncio
from typing import Any, Dict, List

import pytest
from redis.exceptions import ResponseError

from motet.core.workers import taskiq_app

pytestmark = pytest.mark.unit


class _Conn:
    """XREADGROUP fails with NOGROUP once (the blank stream retired), then serves the tenant stream."""

    def __init__(self, broker: Any, moved_to: str) -> None:
        self.broker, self.moved_to = broker, moved_to
        self.reads: List[Dict[str, str]] = []

    async def __aenter__(self) -> "_Conn":
        return self

    async def __aexit__(self, *_exc: Any) -> None:
        return None

    async def xreadgroup(self, group: str, consumer: str, streams: Dict[str, str], **_kw: Any) -> Any:
        self.reads.append(dict(streams))
        if len(self.reads) == 1:
            self.broker.queue_name = self.moved_to  # the claim moved it while the read was blocked
            raise ResponseError(f"NOGROUP No such key '{next(iter(streams))}' or consumer group 'motet'")
        self.broker.queue_name = "stop"  # ends the loop after the tenant stream's read
        return []


def _run(broker: Any, conn: _Conn, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(taskiq_app, "Redis", lambda connection_pool=None: conn)
    pool = object()
    monkeypatch.setattr(broker, "_pool_for", lambda stream: pool if stream != "stop" else object())

    async def _drain() -> None:
        async for _ in broker._listen_on(pool):
            pass

    asyncio.run(_drain())


def test_a_read_blocked_on_the_retired_blank_stream_moves_to_the_tenant_stream(monkeypatch) -> None:
    broker = taskiq_app.broker
    monkeypatch.setattr(broker, "queue_name", "worker.core_blank_1")
    monkeypatch.setattr(broker, "additional_streams", {})
    conn = _Conn(broker, "acme:worker.core_blank_1")
    _run(broker, conn, monkeypatch)
    assert [list(r) for r in conn.reads] == [["worker.core_blank_1"], ["acme:worker.core_blank_1"]]


def test_a_nogroup_on_the_stream_it_still_reads_is_raised(monkeypatch) -> None:
    broker = taskiq_app.broker
    monkeypatch.setattr(broker, "queue_name", "acme:worker.core_1")
    monkeypatch.setattr(broker, "additional_streams", {})
    conn = _Conn(broker, "acme:worker.core_1")  # the queue did not move
    with pytest.raises(ResponseError):
        _run(broker, conn, monkeypatch)
