"""
Motet - MCP watcher pubsub ownership tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-03

Description:
    The watcher's pubsub reads on a connection of its own, and only the
    watcher thread reads and closes it. Closed from another thread while
    the watcher read it, the connection went back to the shared pool, the
    pubsub's retry reconnected it, and with the hiredis parser the watcher
    then read replies meant for the next command on that pool: a worker
    seat's retire at hibernate lost its reply and outlasted the quiesce.

    The real-Valkey test runs the watcher thread itself, stops it the way
    a seat's hibernate does, and holds the shared pool's next commands to
    their own replies, with the hiredis parser.

Dependencies:
    - redis / hiredis: the pool and the parser the race needs
    - motet.core.workers.mcp_watcher: the watcher thread, its stop and its own client
    - motet.core.distributed.plane_router: a routed client's channel resolution
    - motet.core.distributed.snapshot_state: the watcher's snapshot reset

Usage:
    pytest tests/unit/workers/test_mcp_watcher_pubsub_ownership.py -q

Notes:
    - The real-Valkey test is ``requires_redis`` and uses ``MOTET_REDIS_URL``
      (its own channel and keys, removed after).
"""

from __future__ import annotations

import os
import threading
import time
import uuid
from typing import Any, List
from unittest.mock import Mock

import pytest
import redis
from redis._parsers import _HiredisParser

from motet.core.distributed.plane_router import RoutingClient
from motet.core.distributed.snapshot_state import registered
from motet.core.workers import mcp_watcher as mcp


@pytest.fixture(autouse=True)
def _watcher_state():
    """Leave the module's watcher state as it was."""
    pid, thread = mcp._mcp_watcher_started_pid, mcp._mcp_watcher_thread
    yield
    mcp._mcp_watcher_started_pid, mcp._mcp_watcher_thread = pid, thread
    mcp._mcp_watcher_stop.clear()


def test_own_client_copies_the_pool_with_one_connection_and_no_health_check() -> None:
    shared = redis.Redis.from_url("redis://seat:secret@valkey.example:6390/0", socket_timeout=120,
                                  health_check_interval=30, decode_responses=True)
    client, own = mcp._own_pubsub_client(shared, "acme:mcp:signals")
    assert own is True
    pool = client.connection_pool
    assert pool is not shared.connection_pool
    assert pool.max_connections == 1
    assert pool.connection_class is shared.connection_pool.connection_class
    handler = "maint_notifications_pool_handler"  # each pool makes its own
    copied = {k: v for k, v in pool.connection_kwargs.items() if k != handler}
    expected = {k: v for k, v in shared.connection_pool.connection_kwargs.items() if k != handler}
    assert copied == {**expected, "health_check_interval": 0}


def test_own_client_for_a_routed_client_is_the_channels_instance() -> None:
    platform = redis.Redis.from_url("redis://platform.example:6379/0")
    tenant = redis.Redis.from_url("redis://tenant.example:6390/0")
    routed = RoutingClient(platform, lambda url: tenant, is_async=False, platform_url="redis://platform.example:6379/0",
                           url_for_tenant=lambda _tenant: "redis://tenant.example:6390/0")
    client, own = mcp._own_pubsub_client(routed, "acme:mcp:signals")
    assert own is True
    assert client.connection_pool.connection_kwargs["host"] == "tenant.example"


def test_a_client_without_a_pool_is_used_as_it_is() -> None:
    plain = Mock(spec=["pubsub"])
    client, own = mcp._own_pubsub_client(plain, "acme:mcp:signals")
    assert client is plain and own is False


def test_the_snapshot_reset_closes_a_live_watchers_sockets() -> None:
    assert "mcp_watcher_pubsub" in registered()
    client = Mock()
    with mcp._watcher_clients_lock:
        mcp._watcher_clients.add(client)
    try:
        assert mcp._drop_watcher_clients_for_snapshot() is True
        client.connection_pool.disconnect.assert_called_once_with()
    finally:
        with mcp._watcher_clients_lock:
            mcp._watcher_clients.discard(client)
    assert mcp._drop_watcher_clients_for_snapshot() is False


@pytest.mark.requires_redis
def test_a_stopped_watcher_leaves_the_shared_pools_replies_alone(monkeypatch) -> None:
    """Stop the real watcher thread while it reads, then hold the shared pool's commands to their own replies."""
    url = os.environ.get("MOTET_REDIS_URL", "redis://localhost:6379/0")
    pool = redis.ConnectionPool.from_url(url, parser_class=_HiredisParser, socket_timeout=3, health_check_interval=30,
                                         retry_on_timeout=True, decode_responses=True)
    shared = redis.Redis(connection_pool=pool)
    run = uuid.uuid4().hex[:8]
    channel, key, members = f"test:mcpwatch:{run}:signals", f"test:mcpwatch:{run}:k", f"test:mcpwatch:{run}:s"
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", lambda *_a: shared)
    monkeypatch.setattr("motet.core.mcp.server_control.signals_channel", lambda _tenant: channel)
    monkeypatch.setattr(mcp, "_load_configured_service_ids", lambda: [])
    monkeypatch.setattr(mcp, "_ready_service_ids", lambda: set())
    monkeypatch.setattr(mcp, "_STOP_POLL_SECONDS", 0.2)

    wrong: List[Any] = []
    try:
        for trial in range(6):
            mcp._mcp_watcher_stop.clear()
            thread = threading.Thread(target=mcp._mcp_tool_watcher, args=("w", Mock(), "acme"), daemon=True)
            mcp._mcp_watcher_thread = thread
            thread.start()
            deadline = time.monotonic() + 5
            while dict(shared.pubsub_numsub(channel)).get(channel, 0) < 1:
                assert time.monotonic() < deadline, "the watcher never subscribed"
                time.sleep(0.02)
            time.sleep(0.1)  # in its steady-state read

            mcp.stop_mcp_watcher()
            assert not thread.is_alive()

            for i in range(4):
                started = time.monotonic()
                replies = [shared.delete(key), shared.set(key, f"{trial}-{i}"), shared.get(key), shared.srem(members, "w")]
                if replies != [0, True, f"{trial}-{i}", 0] or time.monotonic() - started > 1:
                    wrong.append((trial, i, replies, round(time.monotonic() - started, 2)))
                shared.delete(key)
        assert wrong == []
        assert dict(shared.pubsub_numsub(channel)).get(channel, 0) == 0
        assert not mcp._watcher_clients
    finally:
        shared.delete(key, members)
        pool.disconnect()
