"""
Motet - Task response stream TTL tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-01

Description:
    Every write to a task response stream leaves it with a TTL. The stream
    (``{tenant}:task:{task_id}:response`` and its ``:{loop_id}`` children)
    must expire however it was first written: by an event before
    ``ensure_stream`` ran, by an event after it expired, by a buffered token
    flush, or by the ``task_cancelled`` event a cancel writes. Between TTL
    refreshes an event is one ``XADD NOMKSTREAM`` with no EXPIRE, and it
    never leaves a stream without a TTL.

Dependencies:
    - tests.fixtures.memory_redis: in-memory Valkey with stream TTLs
    - motet.core.commands.context: MotetContext stream writers
    - motet.core.distributed.task_control: the cancel event writer

Usage:
    pytest tests/unit/core/commands/test_task_stream_ttl.py -q

Notes:
    - Envelope encryption is stubbed: these tests are about the key's TTL,
      not the event body.
"""

from __future__ import annotations

import time
from typing import Any, Dict

import pytest

from motet.core.commands.context import MotetContext
from motet.core.commands.context import streaming
from motet.core.distributed import task_control as tc
from motet.core.distributed.redis_manager import get_portal_redis_client
from motet.core.distributed.tenant_keys import TASK_RESPONSE_STREAM_TTL_SECONDS, task_response_stream
from tests.fixtures.memory_redis import MemoryRedis

TENANT = "acme"
TASK = "t-1"
STREAM = task_response_stream(TENANT, TASK)


@pytest.fixture(autouse=True)
def _plain_envelope(monkeypatch: pytest.MonkeyPatch) -> None:
    def _encode(*, message_data: Dict[str, Any], include_plaintext: Dict[str, Any], **_kw: Any) -> Dict[str, Any]:
        return {**include_plaintext, "_envelope": "sealed"}

    monkeypatch.setattr(streaming, "encode_encrypted_message_data", _encode)


def _context(redis: MemoryRedis) -> MotetContext:
    return MotetContext(redis=redis, task_id=TASK, command_id="c-1", tenant_id=TENANT, project_id="default")


def _expire_now(redis: MemoryRedis, key: str) -> None:
    redis._expires[key] = time.time() - 1


def test_first_event_sets_the_default_ttl() -> None:
    redis = MemoryRedis()
    _context(redis).stream_event("command_start", command_type="core.tool_execution")

    assert redis.xlen(STREAM) == 1
    assert 0 < redis.ttl(STREAM) <= TASK_RESPONSE_STREAM_TTL_SECONDS


def test_ensure_stream_before_the_first_event_still_leaves_a_ttl() -> None:
    redis = MemoryRedis()
    motet = _context(redis)
    motet.ensure_stream(ttl_seconds=3600)  # the key does not exist yet: EXPIRE alone is a no-op
    assert redis.ttl(STREAM) == -2

    motet.stream_event("start", command_type="agent_turn")
    assert 0 < redis.ttl(STREAM) <= 3600


def test_event_after_expiry_recreates_the_stream_with_a_ttl() -> None:
    redis = MemoryRedis()
    motet = _context(redis)
    motet.stream_event("start")
    _expire_now(redis, STREAM)
    assert redis.ttl(STREAM) == -2

    motet.stream_event("end")
    assert redis.xlen(STREAM) == 1
    assert 0 < redis.ttl(STREAM) <= TASK_RESPONSE_STREAM_TTL_SECONDS


def test_ensure_stream_ttl_applies_to_later_events_on_that_key() -> None:
    redis = MemoryRedis()
    motet = _context(redis)
    motet.ensure_stream(ttl_seconds=120)
    motet.stream_event("start")
    assert 0 < redis.ttl(STREAM) <= 120

    motet.ensure_stream(ttl_seconds=600)
    assert 120 < redis.ttl(STREAM) <= 600


def test_loop_stream_gets_a_ttl() -> None:
    redis = MemoryRedis()
    loop_stream = task_response_stream(TENANT, TASK, loop_id="core.default.spawn-1")
    _context(redis).stream_event("reasoning_step", stream_key=loop_stream, step=1)

    assert redis.xlen(loop_stream) == 1
    assert 0 < redis.ttl(loop_stream) <= TASK_RESPONSE_STREAM_TTL_SECONDS


def test_buffered_token_flush_sets_the_ttl() -> None:
    redis = MemoryRedis()
    motet = _context(redis)
    motet.stream_token("hello ")
    motet.stream_token("world")
    motet.flush_token_buffer()

    assert redis.xlen(STREAM) >= 1
    assert 0 < redis.ttl(STREAM) <= TASK_RESPONSE_STREAM_TTL_SECONDS


class _Counting(MemoryRedis):
    """Counts EXPIREs and the XADDs sent with NOMKSTREAM."""

    def __init__(self) -> None:
        super().__init__()
        self.expires = 0
        self.nomkstream = 0

    def expire(self, key: str, seconds: int, *args: Any, **kwargs: Any) -> Any:
        self.expires += 1
        return super().expire(key, seconds, *args, **kwargs)

    def xadd(self, key: str, fields: Dict[str, Any], maxlen: Any = None, **kw: Any) -> Any:
        self.nomkstream += 1 if kw.get("nomkstream") else 0
        return super().xadd(key, fields, maxlen=maxlen, **kw)


def test_events_between_refreshes_send_no_expire() -> None:
    redis = _Counting()
    motet = _context(redis)
    for step in range(5):
        motet.stream_event("reasoning_step", step=step)

    assert redis.xlen(STREAM) == 5
    assert (redis.expires, redis.nomkstream) == (1, 4)
    assert 0 < redis.ttl(STREAM) <= TASK_RESPONSE_STREAM_TTL_SECONDS


def test_an_event_past_the_refresh_interval_sets_the_ttl_again(monkeypatch: pytest.MonkeyPatch) -> None:
    redis = _Counting()
    motet = _context(redis)
    motet.stream_event("start")
    redis.expire(STREAM, 100)  # as if most of the hour had passed
    set_at, ttl = motet._stream_ttl_set[STREAM]
    motet._stream_ttl_set[STREAM] = (set_at - streaming.TTL_REFRESH_MAX_SECONDS - 1, ttl)

    motet.stream_event("end")
    assert redis.xlen(STREAM) == 2
    assert 100 < redis.ttl(STREAM) <= TASK_RESPONSE_STREAM_TTL_SECONDS


def test_an_event_between_refreshes_never_recreates_a_stream_without_a_ttl() -> None:
    redis = _Counting()
    motet = _context(redis)
    motet.stream_event("start")
    redis.delete(STREAM)  # deleted, or expired, since this context set its TTL

    motet.stream_event("end")
    assert redis.nomkstream == 1  # tried without creating, then written with its EXPIRE
    assert redis.xlen(STREAM) == 1
    assert 0 < redis.ttl(STREAM) <= TASK_RESPONSE_STREAM_TTL_SECONDS


def test_a_clock_set_back_does_not_skip_the_expire() -> None:
    redis = _Counting()
    motet = _context(redis)
    motet.stream_event("start")
    set_at, ttl = motet._stream_ttl_set[STREAM]
    motet._stream_ttl_set[STREAM] = (set_at + 3600, ttl)  # the wall clock went back an hour

    motet.stream_event("end")
    assert redis.expires == 2


def test_a_short_ttl_refreshes_within_a_quarter_of_it() -> None:
    assert streaming._ttl_refresh_seconds(3600) == 60
    assert streaming._ttl_refresh_seconds(120) == 30
    assert streaming._ttl_refresh_seconds(3) == 0  # every event carries its EXPIRE

    redis = _Counting()
    motet = _context(redis)
    motet.ensure_stream(ttl_seconds=3)
    motet.stream_event("start")
    motet.stream_event("end")
    assert (redis.nomkstream, redis.xlen(STREAM)) == (0, 2)
    assert 0 < redis.ttl(STREAM) <= 3


def test_another_ttl_for_the_key_is_set_at_the_next_event() -> None:
    redis = _Counting()
    motet = _context(redis)
    motet.stream_event("start")
    motet._stream_ttls[STREAM] = 120  # ensure_stream's record, without its own EXPIRE

    motet.stream_event("end")
    assert 0 < redis.ttl(STREAM) <= 120


def test_task_cancelled_event_sets_the_ttl(monkeypatch: pytest.MonkeyPatch) -> None:
    redis = MemoryRedis()
    monkeypatch.setattr(
        "motet.core.distributed.redis_manager.get_portal_redis_client",
        lambda *_a, **_k: get_portal_redis_client(sync_client=redis),
    )

    tc._emit_task_cancelled_stream(TASK, reason="user", principal_id="ada", source="api", tenant_id=TENANT)

    assert redis.xrange(STREAM)[0][1]["event"] == "task_cancelled"
    assert 0 < redis.ttl(STREAM) <= TASK_RESPONSE_STREAM_TTL_SECONDS
