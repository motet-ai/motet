"""
Motet - Motet MCP Proxy Elicitation Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-17

Description:
    Unit tests for server-initiated MCP request handling in MotetMCPProxy,
    focused on full elicitation support.

Dependencies:
    - pytest: Test runner
    - unittest.mock: AsyncMock and patch support
    - motet.core.mcp.proxy.proxy: Class under test

Usage:
    pytest tests/unit/core/mcp/proxy/test_proxy_elicitation.py

Notes:
    - The proxy fixture patches MotetMCPStreamBridge and swaps in _FakeProcess,
      whose stdin records the JSON-RPC written back to the server.
    - A question is handed to the one running call's worker and answered
      by ``answer_ask``; with nobody to hand it to, the server is told the
      person declined. No answer is ever made up.
    - The initialize handshake advertises protocolVersion 2025-11-25 and the
      ``form`` elicitation mode; a fed StreamReader answers it.
"""

from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, patch

import pytest

from motet.core.mcp.proxy.proxy import (
    MotetMCPProxy,
    MCPServerConfig,
    _Pending,
)


class _FakeStdin:
    def __init__(self) -> None:
        self.writes: list[bytes] = []

    def write(self, data: bytes) -> None:
        self.writes.append(data)

    async def drain(self) -> None:
        return None


class _FakeProcess:
    def __init__(self) -> None:
        self.stdin = _FakeStdin()
        self.stdout = AsyncMock()
        self.stderr = AsyncMock()
        self.returncode = None
        self.pid = 4242

    def terminate(self) -> None:
        self.returncode = 0


@pytest.fixture
def proxy() -> MotetMCPProxy:
    config = MCPServerConfig(server_id="weather", command="echo", args=["ok"])
    with patch(
        "motet.core.mcp.proxy.proxy.MotetMCPStreamBridge"
    ) as bridge_cls:
        bridge = AsyncMock()
        bridge_cls.return_value = bridge
        created = MotetMCPProxy(config=config, context_id="weather:global")
        created.mcp_process = _FakeProcess()
        return created


def _running(proxy: MotetMCPProxy, request_id: str) -> None:
    """Have the proxy wait on a tools/call it wrote to its server."""
    proxy._pending_requests[request_id] = _Pending(started=0.0, is_call=True)


FORM = {"mode": "form", "message": "Need details", "requestedSchema": {
    "type": "object", "properties": {"name": {"type": "string"}, "age": {"type": "integer"}}, "required": ["name"]}}


async def _asked(proxy: MotetMCPProxy, params: dict, request_id: str = "elic-1") -> dict:
    """Send the server's question and wait for what the proxy answers the server."""
    await proxy._handle_server_request({"jsonrpc": "2.0", "id": request_id, "method": "elicitation/create",
                                        "params": params})
    for task in list(proxy._asking):
        await task
    return json.loads(proxy.mcp_process.stdin.writes[-1].decode("utf-8").strip())


def _events(proxy: MotetMCPProxy) -> list:
    return [(call.args[1].event_type, call.args[1].event_data)
            for call in proxy.stream_bridge.publish_message.call_args_list]


@pytest.mark.asyncio
async def test_a_question_is_never_answered_for_the_person(proxy: MotetMCPProxy):
    """With nobody to hand the question to, the server is told the person declined: no answer is made up."""
    for reason, prepare in (
            ("nothing carries questions", lambda: None),
            ("no call is running", lambda: setattr(proxy, "carries_asks", True)),
            ("two calls are running", lambda: [_running(proxy, "call-1"), _running(proxy, "call-2")]),
    ):
        prepare()
        answer = await _asked(proxy, FORM)
        assert answer == {"jsonrpc": "2.0", "id": "elic-1", "result": {"action": "decline"}}, reason
    proxy._pending_requests.clear()
    _running(proxy, "call-1")
    # A URL to open, a nested form and a form with too many fields are not shown to anyone.
    for params in ({"mode": "url", "message": "Authorize", "url": "https://example.com/connect"},
                   {**FORM, "requestedSchema": {"type": "object", "properties": {"a": {"type": "object"}}}},
                   {**FORM, "requestedSchema": {"type": "object", "properties": {
                       f"f{n}": {"type": "string"} for n in range(13)}}}):
        assert (await _asked(proxy, params))["result"] == {"action": "decline"}
    assert not [kind for kind, _data in _events(proxy) if kind == "elicitation"]


@pytest.mark.asyncio
async def test_a_question_goes_to_the_one_running_call_and_the_persons_answer_to_the_server(proxy: MotetMCPProxy):
    proxy.carries_asks = True
    _running(proxy, "call-1")
    await proxy._handle_server_request({"jsonrpc": "2.0", "id": "elic-2", "method": "elicitation/create",
                                        "params": FORM})
    for _ in range(50):
        if proxy._asks:
            break
        await asyncio.sleep(0.01)
    [(kind, asked)] = [e for e in _events(proxy) if e[0] == "elicitation"]
    assert (asked["request_id"], asked["message"], asked["schema"]) == ("call-1", "Need details",
                                                                       FORM["requestedSchema"])
    assert proxy.mcp_process.stdin.writes == []  # the server waits; the reader went on reading
    assert proxy.answer_ask("no-such-ask", "accept", {}) is False
    assert proxy.answer_ask(asked["ask_id"], "accept", {"name": "octocat"}) is True
    for task in list(proxy._asking):
        await task
    answer = json.loads(proxy.mcp_process.stdin.writes[-1].decode("utf-8").strip())
    assert answer == {"jsonrpc": "2.0", "id": "elic-2", "result": {"action": "accept", "content": {"name": "octocat"}}}
    assert proxy.answer_ask(asked["ask_id"], "decline") is False  # answered once


@pytest.mark.asyncio
async def test_a_question_is_cancelled_when_its_call_ends_or_nobody_answers(proxy: MotetMCPProxy, monkeypatch):
    from motet.core.mcp.proxy import proxy as proxy_module

    proxy.carries_asks = True
    _running(proxy, "call-1")
    await proxy._handle_server_request({"jsonrpc": "2.0", "id": "elic-3", "method": "elicitation/create",
                                        "params": FORM})
    for _ in range(50):
        if proxy._asks:
            break
        await asyncio.sleep(0.01)
    proxy._cancel_asks_of("call-1")
    for task in list(proxy._asking):
        await task
    assert json.loads(proxy.mcp_process.stdin.writes[-1])["result"] == {"action": "cancel"}

    monkeypatch.setattr(proxy_module, "ASK_WAIT_SECONDS", 0.05)
    assert (await _asked(proxy, FORM, "elic-4"))["result"] == {"action": "cancel"}


@pytest.mark.asyncio
async def test_unknown_server_request_returns_method_not_found(proxy: MotetMCPProxy):
    request = {
        "jsonrpc": "2.0",
        "id": "srv-unknown-1",
        "method": "foo/bar",
        "params": {},
    }

    await proxy._handle_server_request(request)

    writes = proxy.mcp_process.stdin.writes
    response = json.loads(writes[-1].decode("utf-8").strip())
    assert response["id"] == "srv-unknown-1"
    assert response["error"]["code"] == -32601


@pytest.mark.asyncio
async def test_initialize_advertises_elicitation_modes_and_protocol(proxy: MotetMCPProxy, monkeypatch):
    stdout = asyncio.StreamReader()
    stdout.feed_data(b'{"jsonrpc":"2.0","id":"init-ok","result":{"capabilities":{}}}\n')
    proxy.mcp_process.stdout = stdout
    proxy.mcp_process.stderr.read = AsyncMock(return_value=b"")

    await proxy._send_mcp_initialization()

    writes = proxy.mcp_process.stdin.writes
    assert len(writes) == 2  # initialize + notifications/initialized

    initialize = json.loads(writes[0].decode("utf-8").strip())
    assert initialize["method"] == "initialize"
    assert initialize["params"]["protocolVersion"] == "2025-11-25"
    assert initialize["params"]["capabilities"]["elicitation"] == {"form": {}}
    # Only what this client serves is declared: no sampling, and roots without change notices.
    assert set(initialize["params"]["capabilities"]) == {"roots", "elicitation"}
    assert initialize["params"]["capabilities"]["roots"] == {}


@pytest.mark.asyncio
async def test_a_servers_roots_request_is_answered_with_no_roots(proxy: MotetMCPProxy):
    await proxy._handle_server_request({"jsonrpc": "2.0", "id": "roots-1", "method": "roots/list"})
    response = json.loads(proxy.mcp_process.stdin.writes[-1].decode("utf-8").strip())
    assert response == {"jsonrpc": "2.0", "id": "roots-1", "result": {"roots": []}}


@pytest.mark.asyncio
async def test_a_servers_sampling_request_is_refused_and_was_never_offered(proxy: MotetMCPProxy):
    await proxy._handle_server_request({"jsonrpc": "2.0", "id": "s-1", "method": "sampling/createMessage",
                                        "params": {"messages": []}})
    response = json.loads(proxy.mcp_process.stdin.writes[-1].decode("utf-8").strip())
    assert response["id"] == "s-1" and response["error"]["code"] == -32601


def _call_message(request_id: str) -> dict:
    return {"message_id": f"{request_id}-0", "message_data": {
        "id": request_id, "service_id": "weather", "instance_key": "weather:global", "stream_type": "requests",
        "timestamp": 1640995200, "worker_id": "worker-a", "timeout_ms": 30000,
        "jsonrpc_request": {"jsonrpc": "2.0", "id": request_id, "method": "tools/call",
                            "params": {"name": "forecast", "arguments": {}}}}}


@pytest.mark.asyncio
async def test_a_call_whose_write_failed_is_not_waited_on(proxy: MotetMCPProxy):
    """A call the server never received is no running call: the next call's question is that call's alone."""
    proxy.carries_asks = True

    def _broken(_data: bytes) -> None:
        raise BrokenPipeError("the server's stdin is closed")

    working = proxy.mcp_process.stdin.write
    proxy.mcp_process.stdin.write = _broken
    await proxy._handle_request_message(_call_message("call-lost"))
    assert proxy._asked_call() is None

    proxy.mcp_process.stdin.write = working
    await proxy._handle_request_message(_call_message("call-1"))
    assert proxy._asked_call() == "call-1"


@pytest.mark.asyncio
async def test_a_restart_forgets_the_calls_the_old_server_held(proxy: MotetMCPProxy):
    """The server that held a call is gone: its question has nobody to answer, and the call is not one a later
    question could belong to."""
    proxy.carries_asks = True
    proxy.server_config.restart_delay_seconds = 0
    await proxy._handle_request_message(_call_message("call-old"))
    await proxy._handle_server_request({"jsonrpc": "2.0", "id": "elic-1", "method": "elicitation/create",
                                        "params": FORM})
    assert proxy._asked_call() == "call-old"

    with patch.object(proxy, "_start_mcp_server", AsyncMock()), \
            patch.object(proxy, "_cancel_child_readers", AsyncMock()), \
            patch("motet.core.mcp.proxy.proxy.asyncio.sleep", AsyncMock()):
        proxy._running = False
        await proxy._restart_mcp_server()
    for task in list(proxy._asking):
        await task

    assert proxy._asked_call() is None
    assert not proxy._asks  # the question asked through the old call was closed
