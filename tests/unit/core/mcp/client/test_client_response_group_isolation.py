"""
Motet - Motet MCP Client Response Group Isolation Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    Unit tests for MotetMCPClient response waiting behavior to ensure
    per-request consumer groups are created and cleaned up safely — once
    each, and with neither round trip on the caller's path to its answer.

Dependencies:
    - pytest: test runner
    - motet.core.mcp.client: class under test

Usage:
    pytest tests/unit/core/mcp/client/test_client_response_group_isolation.py

Notes:
    - _FakeRedis records XGROUP CREATE / DESTROY and counts XREADGROUP;
      _AnsweringRedis delivers one entry on the first read, and
      decode_mcp_stream_fields is monkeypatched to yield the decoded message.
    - Group destroys run on the module-level _ConsumerGroupReaper thread;
      tests call _group_reaper.flush() before asserting on destroys, and the
      reaper registers an atexit drain so a short-lived process still
      destroys its groups. A full queue runs the destroy inline.
    - _xreadgroup calls the sync client directly, or awaits the async client
      through the sync portal under run_sync_command_with_portal.
    - A real response sealed for another request (wrong AAD) under this
      request's id fails the wait at once with RecordUnreadable and is
      acknowledged; another request's such entry is not this request's
      answer.
"""

from __future__ import annotations

import threading

import pytest

from motet.core.mcp.client import (
    _REAPER_QUEUE_MAX,
    MotetMCPClient,
    _ConsumerGroupReaper,
    _group_reaper,
)


class _FakeRedis:
    def __init__(self) -> None:
        self.xgroup_create_calls = []
        self.xgroup_destroy_calls = []
        self.xreadgroup_calls = 0

    def xgroup_create(self, stream, group_name, id, mkstream):
        self.xgroup_create_calls.append((stream, group_name, id, mkstream))
        return True

    def xreadgroup(self, group_name, consumer_name, streams, count, block):
        self.xreadgroup_calls += 1
        return []

    def xgroup_destroy(self, stream, group_name):
        self.xgroup_destroy_calls.append((stream, group_name))
        return 1


def test_a_request_creates_its_group_once_and_cleans_it_up():
    """Publish-side create, wait, reaped destroy: one XGROUP CREATE for the pair."""
    client = MotetMCPClient(client_id="mgr-test")
    redis_client = _FakeRedis()

    request_id = "req-abc"
    stream = "worker:mcp-responses:test:global"
    client._prepare_response_group(request_id, stream, redis_client)
    with pytest.raises(TimeoutError):
        client._wait_for_response_sync(
            request_id=request_id,
            response_stream=stream,
            timeout_ms=5,
            redis_client=redis_client,
        )

    # The wait used to create the group a second time, for a BUSYGROUP round trip.
    assert len(redis_client.xgroup_create_calls) == 1
    created_stream, group_name, start_id, mkstream = redis_client.xgroup_create_calls[0]
    assert created_stream == stream
    assert group_name == f"client-{client.client_id}-{request_id}"
    assert start_id == "$"
    assert mkstream is True

    assert _group_reaper.flush(timeout=5.0)
    assert redis_client.xgroup_destroy_calls == [(stream, group_name)]


def test_the_waiter_creates_no_group_of_its_own():
    """A group created after publishing would miss a response that beat us to the stream."""
    client = MotetMCPClient(client_id="mgr-test")
    redis_client = _FakeRedis()

    with pytest.raises(TimeoutError):
        client._wait_for_response_sync(
            request_id="req-no-prepare",
            response_stream="worker:mcp-responses:test:global",
            timeout_ms=5,
            redis_client=redis_client,
        )

    assert redis_client.xgroup_create_calls == []


def test_the_caller_does_not_wait_for_the_destroy(monkeypatch) -> None:
    """The answer is already in hand; the destroy round trip belongs off the hot path."""
    import time

    released = threading.Event()
    destroyed = threading.Event()

    class _SlowDestroyRedis(_AnsweringRedis):
        def xgroup_destroy(self, stream, group_name):
            released.wait(timeout=5.0)
            destroyed.set()
            return super().xgroup_destroy(stream, group_name)

    monkeypatch.setattr(
        "motet.core.mcp.client.decode_mcp_stream_fields",
        lambda **_k: {
            "service_id": "github",
            "instance_key": "github:t:default:u",
            "tenant_id": "t",
            "project_id": "default",
            "request_id": "req-slow-destroy",
            "jsonrpc_response": {"jsonrpc": "2.0", "id": "req-slow-destroy", "result": {"ok": True}},
        },
    )
    client = MotetMCPClient(client_id="mgr-test")
    redis_client = _SlowDestroyRedis("req-slow-destroy")

    t0 = time.monotonic()
    result = client._wait_for_response_sync(
        request_id="req-slow-destroy",
        response_stream="s-responses",
        timeout_ms=5000,
        redis_client=redis_client,
    )
    returned_after = time.monotonic() - t0

    # The destroy is still blocked, and the caller already has its result.
    assert result == {"ok": True}
    assert returned_after < 1.0
    assert not destroyed.is_set()

    released.set()
    assert _group_reaper.flush(timeout=5.0)
    assert redis_client.xgroup_destroy_calls == [("s-responses", "client-mgr-test-req-slow-destroy")]


def test_a_full_reaper_queue_falls_back_to_running_inline() -> None:
    """Back-pressure, not unbounded memory: the caller pays rather than the queue growing."""
    reaper = _ConsumerGroupReaper()
    blocked = threading.Event()
    ran: list[tuple] = []

    # Fill the queue with work the (not yet started) thread cannot drain.
    for i in range(_REAPER_QUEUE_MAX):
        reaper._queue.put_nowait((lambda *_a: blocked.wait(0), None, "s", f"g{i}"))

    reaper.destroy(lambda *args: ran.append(args), None, "s", "overflow")
    assert ran == [(None, "s", "overflow")]


def test_prepare_response_group_creates_group_before_publish():
    client = MotetMCPClient(client_id="mgr-test")
    redis_client = _FakeRedis()

    client._prepare_response_group(
        request_id="req-fast",
        response_stream="worker:mcp-responses:test:global",
        redis_client=redis_client,
    )

    assert redis_client.xgroup_create_calls == [
        (
            "worker:mcp-responses:test:global",
            "client-mgr-test-req-fast",
            "$",
            True,
        )
    ]


def test_xreadgroup_uses_sync_client_without_portal() -> None:
    client = MotetMCPClient(client_id="mgr-test")
    redis_client = _FakeRedis()
    assert client._xreadgroup(
        redis_client,
        "g",
        "c",
        {"s": ">"},
        count=10,
        block=1000,
    ) == []
    assert redis_client.xreadgroup_calls == 1


def test_xreadgroup_awaits_async_client_with_portal(monkeypatch) -> None:
    import asyncio
    from unittest.mock import MagicMock

    from motet.core.workers.sync_portal import run_sync_command_with_portal

    seen: list[str] = []

    class _AsyncRedis:
        async def xreadgroup(self, *_a, **_k):
            seen.append("async")
            return []

    monkeypatch.setattr(
        "motet.core.distributed.redis_manager.get_redis_client",
        lambda *_a, **_k: _AsyncRedis(),
    )
    client = MotetMCPClient(client_id="mgr-test")
    redis_client = MagicMock()
    redis_client.xreadgroup.side_effect = AssertionError("sync xreadgroup on portal")

    def _cmd():
        return client._xreadgroup(
            redis_client, "g", "c", {"s": ">"}, count=10, block=1000
        )

    assert asyncio.run(run_sync_command_with_portal(_cmd)) == []
    assert seen == ["async"]


class _AnsweringRedis(_FakeRedis):
    """Delivers one response entry for the awaited request on the first read."""

    def __init__(self, request_id: str) -> None:
        super().__init__()
        self._entry = {
            "message_type": "responses",
            "request_id": request_id,
            "tenant_id": "t",
            "project_id": "default",
            "service_id": "github",
            "_envelope": "{}",
        }
        self.xack_calls = []

    def xreadgroup(self, group_name, consumer_name, streams, count, block):
        self.xreadgroup_calls += 1
        if self.xreadgroup_calls == 1:
            return [(next(iter(streams)), [("1-0", self._entry)])]
        return []

    def xack(self, stream, group_name, message_id):
        self.xack_calls.append(message_id)
        return 1


def _answering(monkeypatch, request_id: str, jsonrpc_response: dict) -> _AnsweringRedis:
    monkeypatch.setattr(
        "motet.core.mcp.client.decode_mcp_stream_fields",
        lambda **_k: {
            "service_id": "github",
            "instance_key": "github:t:default:u",
            "tenant_id": "t",
            "project_id": "default",
            "request_id": request_id,
            "jsonrpc_response": jsonrpc_response,
        },
    )
    return _AnsweringRedis(request_id)


def test_a_tool_error_answer_is_raised_not_waited_out(monkeypatch) -> None:
    """The server answered with a JSON-RPC error; that is the caller's answer, not a timeout."""
    import time

    from motet.core.mcp.client import MCPToolError

    client = MotetMCPClient(client_id="mgr-test")
    redis_client = _answering(
        monkeypatch, "req-err", {"jsonrpc": "2.0", "id": "req-err", "error": {"code": -32602, "message": 'unknown tool "get_me"'}}
    )
    t0 = time.monotonic()
    with pytest.raises(MCPToolError, match="unknown tool"):
        client._wait_for_response_sync(
            request_id="req-err", response_stream="s-responses", timeout_ms=5000, redis_client=redis_client
        )
    assert time.monotonic() - t0 < 1.0
    assert redis_client.xack_calls == ["1-0"]
    assert _group_reaper.flush(timeout=5.0)
    assert redis_client.xgroup_destroy_calls


def test_a_result_answer_is_returned(monkeypatch) -> None:
    client = MotetMCPClient(client_id="mgr-test")
    redis_client = _answering(monkeypatch, "req-ok", {"jsonrpc": "2.0", "id": "req-ok", "result": {"ok": True}})
    assert client._wait_for_response_sync(
        request_id="req-ok", response_stream="s-responses", timeout_ms=5000, redis_client=redis_client
    ) == {"ok": True}


def test_a_short_lived_process_still_destroys_its_groups() -> None:
    """Measured on dev: six calls from six short-lived processes left five
    groups behind, because each process exited before the reaper's next turn.
    Deferring the destroy must not mean losing it."""
    import atexit

    reaper = _ConsumerGroupReaper()
    registered: list = []
    real_register = atexit.register
    try:
        atexit.register = lambda fn, *a, **k: registered.append((fn, a)) or fn
        destroyed: list = []
        reaper.destroy(lambda *args: destroyed.append(args), None, "s", "g")
        assert registered, "the reaper must arrange to drain at exit"
    finally:
        atexit.register = real_register

    # What was registered is the drain itself, and running it settles the queue.
    fn, args = registered[0]
    assert fn(*args) is True
    assert destroyed == [(None, "s", "g")]


class _SealedAnswerRedis(_AnsweringRedis):
    """Delivers one real sealed response entry on the first read."""

    def __init__(self, entry: dict) -> None:
        super().__init__(entry["request_id"])
        self._entry = entry


def _sealed_response(monkeypatch, stream: str, *, plaintext_request_id: str, sealed_for: str) -> dict:
    """A response entry whose envelope is sealed for ``sealed_for`` (its AAD names that request)."""
    from motet.core.mcp.protocol import MCPResponseMessage
    from motet.core.mcp.stream_encryption import encode_mcp_stream_fields
    from tests.fixtures.sealed_command_store import KeyService

    keys = KeyService()
    monkeypatch.setattr("motet.core.security.encryption_service.get_encryption_service", lambda: keys)
    message = MCPResponseMessage(service_id="github", instance_key="github:t:default:u", request_id=sealed_for,
                                 jsonrpc_response={"jsonrpc": "2.0", "id": sealed_for, "result": {"ok": True}})
    fields = encode_mcp_stream_fields(stream_name=stream, message=message, tenant_id="t", project_id="default",
                                      message_type="responses")
    return {**fields, "request_id": plaintext_request_id}


def _responses_stream() -> str:
    from motet.core.mcp.protocol import StreamType, Visibility, generate_stream_name

    return generate_stream_name("github", Visibility.PROJECT, "github:t:default", StreamType.RESPONSES,
                                routing_prefix="mgr-test")


def test_our_response_that_does_not_open_fails_at_once_instead_of_timing_out(monkeypatch) -> None:
    import time

    from motet.core.security.record_errors import RecordUnreadable

    stream = _responses_stream()
    entry = _sealed_response(monkeypatch, stream, plaintext_request_id="req-mine", sealed_for="req-someone-else")
    client = MotetMCPClient(client_id="mgr-test")
    redis_client = _SealedAnswerRedis(entry)

    t0 = time.monotonic()
    with pytest.raises(RecordUnreadable, match="wrong key or AAD"):
        client._wait_for_response_sync(request_id="req-mine", response_stream=stream, timeout_ms=10_000,
                                       redis_client=redis_client)
    assert time.monotonic() - t0 < 5.0
    assert redis_client.xack_calls == ["1-0"]


def test_another_requests_entry_that_does_not_open_is_not_our_answer(monkeypatch) -> None:
    stream = _responses_stream()
    entry = _sealed_response(monkeypatch, stream, plaintext_request_id="req-theirs", sealed_for="req-else")
    client = MotetMCPClient(client_id="mgr-test")
    with pytest.raises(TimeoutError):
        client._wait_for_response_sync(request_id="req-mine", response_stream=stream, timeout_ms=50,
                                       redis_client=_SealedAnswerRedis(entry))
