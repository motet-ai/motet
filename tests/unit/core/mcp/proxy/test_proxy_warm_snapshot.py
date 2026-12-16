"""
Motet - MCP Proxy Warm Snapshot Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    pause_streams / resume_streams keep the MCP child and its pipes while
    every Redis-facing task ends (a snapshot of the seat that runs the
    proxy), and the one-shot child restart backstop after a resume.

Dependencies:
    - motet.core.mcp.proxy.proxy: MotetMCPProxy; pause_streams, resume_streams,
      _maybe_restart_child_after_resume, _instance_streams, _refresh_stream_ttls, stop
    - motet.core.mcp.protocol: STREAM_TTL_SECONDS, LifecycleDuration, StreamType
    - MotetMCPStreamBridge (patched AsyncMock) and a MagicMock child process

Usage:
    pytest tests/unit/core/mcp/proxy/test_proxy_warm_snapshot.py -q

Notes:
    - Redis-facing loops are tasks awaiting an Event forever; pause must
      cancel them and leave the stdout reader and the child alone.
    - resume budgets one child restart (_restart_after_resume_budget).
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from motet.core.mcp.proxy.proxy import MCPServerConfig, MotetMCPProxy

BRIDGE = "motet.core.mcp.proxy.proxy.MotetMCPStreamBridge"


def _bridge() -> AsyncMock:
    bridge = AsyncMock()
    bridge.client_id = "proxy-weather_bridge"
    return bridge


def _proxy(bridge: AsyncMock) -> MotetMCPProxy:
    with patch(BRIDGE) as bridge_cls:
        bridge_cls.return_value = bridge
        proxy = MotetMCPProxy(
            MCPServerConfig(server_id="weather", command="echo"), context_id="weather:global"
        )
    proc = MagicMock()
    proc.pid = 4242
    proc.returncode = None
    proxy.mcp_process = proc
    return proxy


async def _forever() -> None:
    await asyncio.Event().wait()


@pytest.mark.asyncio
async def test_pause_streams_ends_redis_tasks_and_keeps_child(monkeypatch) -> None:
    bridge = _bridge()
    proxy = _proxy(bridge)
    proxy._running = True
    proxy._request_task = asyncio.create_task(_forever())
    proxy._health_task = asyncio.create_task(_forever())
    stdout_task = asyncio.create_task(_forever())
    proxy._stdout_task = stdout_task
    tasks = [proxy._request_task, proxy._health_task]

    await proxy.pause_streams()

    assert all(t.cancelled() for t in tasks)
    assert proxy._request_task is None and proxy._health_task is None
    # Pipes and the child are guest-local: the stdout reader and process stay.
    assert not stdout_task.done()
    proxy.mcp_process.terminate.assert_not_called()
    bridge.shutdown.assert_awaited_once()
    assert proxy.stats.status == "paused"
    stdout_task.cancel()


@pytest.mark.asyncio
async def test_resume_streams_rebuilds_bridge_and_budgets_one_restart(monkeypatch) -> None:
    proxy = _proxy(_bridge())
    proxy._streams_paused = True
    monkeypatch.setattr(proxy, "_process_requests", _forever)
    monkeypatch.setattr(proxy, "_health_monitor", _forever)
    new_bridge = _bridge()
    with patch(BRIDGE) as bridge_cls:
        bridge_cls.return_value = new_bridge
        await proxy.resume_streams()
    bridge_cls.assert_called_once_with("proxy-weather_bridge")
    new_bridge.initialize.assert_awaited_once()
    assert new_bridge.create_consumer_group.await_count == 1
    assert proxy._restart_after_resume_budget == 1
    assert proxy._resumed_at is not None
    assert proxy._streams_paused is False and proxy._running is True
    for task in (proxy._request_task, proxy._health_task):
        assert task is not None and not task.done()
        task.cancel()


@pytest.mark.asyncio
async def test_resume_restarts_child_that_died_in_the_freeze(monkeypatch) -> None:
    proxy = _proxy(_bridge())
    proxy._streams_paused = True
    proxy.mcp_process.returncode = -9
    restart = AsyncMock()
    monkeypatch.setattr(proxy, "_restart_mcp_server", restart)
    for name in ("_process_requests", "_health_monitor"):
        monkeypatch.setattr(proxy, name, _forever)
    with patch(BRIDGE) as bridge_cls:
        bridge_cls.return_value = _bridge()
        await proxy.resume_streams()
    restart.assert_awaited_once()
    # The immediate restart consumed the post-resume budget.
    assert proxy._restart_after_resume_budget == 0
    for task in (proxy._request_task, proxy._health_task):
        task.cancel()


@pytest.mark.asyncio
async def test_first_transport_error_after_resume_restarts_child_once(monkeypatch) -> None:
    proxy = _proxy(_bridge())
    restart = AsyncMock()
    monkeypatch.setattr(proxy, "_restart_mcp_server", restart)
    proxy._restart_after_resume_budget = 1
    assert not proxy._is_child_transport_error(ValueError("bad json"))
    assert await proxy._maybe_restart_child_after_resume(ValueError("bad json")) is False
    assert await proxy._maybe_restart_child_after_resume(
        RuntimeError("MCP server stdin closed: [Errno 32] Broken pipe")
    ) is True
    restart.assert_awaited_once()
    # Once per resume.
    assert await proxy._maybe_restart_child_after_resume(BrokenPipeError()) is False
    restart.assert_awaited_once()


@pytest.mark.asyncio
async def test_streams_are_held_while_the_proxy_lives_and_left_to_expire_on_stop(monkeypatch) -> None:
    from motet.core.mcp.protocol import STREAM_TTL_SECONDS, LifecycleDuration, StreamType

    bridge = _bridge()
    with patch(BRIDGE) as bridge_cls:
        bridge_cls.return_value = bridge
        proxy = MotetMCPProxy(
            MCPServerConfig(server_id="playwright", command="echo"),
            context_id="playwright:acme:default:user-1:conversation:conv-1",
        )
    owned = proxy._instance_streams()
    assert sorted(t.value for t in owned.values()) == ["events", "requests", "responses"]

    await proxy._refresh_stream_ttls()
    bridge.refresh_stream_ttls.assert_awaited_once_with(
        list(owned), STREAM_TTL_SECONDS[LifecycleDuration.CONVERSATION]
    )

    await proxy.stop()
    bridge.retire_streams.assert_awaited_once_with(owned)
    assert owned[proxy.request_stream] is StreamType.REQUESTS


def test_every_lifecycle_has_a_stream_ttl() -> None:
    """A proxy reads idle_timeout instances as permanent; "no TTL" there leaks per-user streams after a crash."""
    from motet.core.mcp.protocol import STREAM_TTL_SECONDS, LifecycleDuration

    assert all(STREAM_TTL_SECONDS.get(lifecycle) for lifecycle in LifecycleDuration)
