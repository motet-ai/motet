"""
Motet - MCP Proxy Restart Reader Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-09-23

Description:
    A restarted MCP child must be heard. The stdout/stderr readers leave
    their loops on EOF of the old pipe, so ``_restart_mcp_server`` has to
    end whatever is left of them before the new child starts and start
    fresh ones after it. Covers the health-monitor restart and the warm
    restore backstop, which share that method.

Dependencies:
    - motet.core.mcp.proxy.proxy: MotetMCPProxy and MCPServerConfig;
      _restart_mcp_server and _start_child_readers under test
    - MagicMock children with real asyncio.StreamReader stdout / stderr so EOF
      and fed lines drive the readers
    - MotetMCPStreamBridge (patched) and _publish_event (AsyncMock)

Usage:
    pytest tests/unit/core/mcp/proxy/test_proxy_restart_readers.py -q

Notes:
    - proxy_mod.asyncio.sleep is replaced with a zero-length sleep so the
      restart delay does not slow the tests.
    - _start_mcp_server is replaced by _start_as, which records the reader
      tasks it sees (both must be None) before installing the new child.
    - Tests cancel the readers they started through _stop_readers so no task
      outlives the test.
"""

from __future__ import annotations

import asyncio
from typing import Optional
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from motet.core.mcp.proxy import proxy as proxy_mod
from motet.core.mcp.proxy.proxy import MCPServerConfig, MotetMCPProxy

BRIDGE = "motet.core.mcp.proxy.proxy.MotetMCPStreamBridge"

_real_sleep = asyncio.sleep


async def _no_wait(_seconds: float) -> None:
    await _real_sleep(0)


def _child(pid: int, *, returncode: Optional[int] = None) -> MagicMock:
    proc = MagicMock()
    proc.pid = pid
    proc.returncode = returncode
    proc.stdout = asyncio.StreamReader()
    proc.stderr = asyncio.StreamReader()
    return proc


def _proxy() -> MotetMCPProxy:
    with patch(BRIDGE) as bridge_cls:
        bridge_cls.return_value = AsyncMock()
        proxy = MotetMCPProxy(
            MCPServerConfig(server_id="weather", command="echo", restart_delay_seconds=0),
            context_id="weather:global",
        )
    proxy._running = True
    return proxy


def _start_as(proxy: MotetMCPProxy, child: MagicMock, seen: Optional[list] = None) -> AsyncMock:
    async def _start() -> None:
        if seen is not None:
            seen.append((proxy._stdout_task, proxy._stderr_task))
        proxy.mcp_process = child

    return AsyncMock(side_effect=_start)


async def _stop_readers(proxy: MotetMCPProxy) -> None:
    proxy._running = False
    for task in (proxy._stdout_task, proxy._stderr_task):
        if task and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass


@pytest.mark.asyncio
async def test_restarted_child_is_heard_after_the_old_pipes_hit_eof(monkeypatch) -> None:
    monkeypatch.setattr(proxy_mod.asyncio, "sleep", _no_wait)
    proxy = _proxy()
    old = _child(111, returncode=-9)
    old.stdout.feed_eof()
    old.stderr.feed_eof()
    proxy.mcp_process = old
    proxy._start_child_readers()
    await asyncio.wait_for(asyncio.gather(proxy._stdout_task, proxy._stderr_task), timeout=2)

    new = _child(222)
    monkeypatch.setattr(proxy, "_start_mcp_server", _start_as(proxy, new))
    heard = asyncio.Event()
    responses: list = []

    async def _on_response(data: dict) -> None:
        responses.append(data)
        heard.set()

    monkeypatch.setattr(proxy, "_handle_jsonrpc_response", _on_response)
    monkeypatch.setattr(proxy, "_publish_event", AsyncMock())

    await proxy._restart_mcp_server()
    new.stdout.feed_data(b'{"jsonrpc": "2.0", "id": "r1", "result": {"ok": true}}\n')

    await asyncio.wait_for(heard.wait(), timeout=2)
    assert responses == [{"jsonrpc": "2.0", "id": "r1", "result": {"ok": True}}]
    assert proxy.stats.restart_count == 1
    assert not proxy._stdout_task.done() and not proxy._stderr_task.done()
    await _stop_readers(proxy)


@pytest.mark.asyncio
async def test_readers_of_the_old_child_end_before_the_new_child_starts(monkeypatch) -> None:
    monkeypatch.setattr(proxy_mod.asyncio, "sleep", _no_wait)
    proxy = _proxy()
    old = _child(111)  # pipes stay open: the readers are blocked, not finished
    proxy.mcp_process = old
    proxy._start_child_readers()
    old_tasks = (proxy._stdout_task, proxy._stderr_task)
    await _real_sleep(0)

    seen: list = []
    new = _child(222)
    monkeypatch.setattr(proxy, "_start_mcp_server", _start_as(proxy, new, seen))
    monkeypatch.setattr(proxy, "_publish_event", AsyncMock())

    await proxy._restart_mcp_server()

    # Nothing of the old readers is left to read the new stdout next to the handshake.
    assert all(task.done() for task in old_tasks)
    assert seen == [(None, None)]
    assert proxy._stdout_task not in old_tasks and not proxy._stdout_task.done()
    assert proxy.stats.errors == 0
    await _stop_readers(proxy)


@pytest.mark.asyncio
async def test_restart_while_stopping_starts_no_readers(monkeypatch) -> None:
    monkeypatch.setattr(proxy_mod.asyncio, "sleep", _no_wait)
    proxy = _proxy()
    proxy._running = False
    proxy.mcp_process = _child(111, returncode=1)
    monkeypatch.setattr(proxy, "_start_mcp_server", _start_as(proxy, _child(222)))
    monkeypatch.setattr(proxy, "_publish_event", AsyncMock())

    await proxy._restart_mcp_server()

    assert getattr(proxy, "_stdout_task", None) is None
    assert getattr(proxy, "_stderr_task", None) is None
