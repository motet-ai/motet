"""
Motet - Tests: MCP servers that could not start

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-16

Description:
    The organization's record of MCP server instances that did not start
    (``motet.core.mcp.start_failures``), who writes and clears it (the
    worker's ensure of a link, the follower reading a seat's events), and
    what a server's status says from it (``server_control.server_statuses``).

Dependencies:
    - tests.fixtures.memory_redis: the tenant's Valkey stand-in

Usage:
    pytest tests/unit/core/mcp/test_start_failures.py -q

Notes:
    - A failure is recorded per instance, so one person's server that did
      not start does not hide that another person's runs.
"""

from types import SimpleNamespace
from typing import Any, List

import pytest

from motet.core.mcp import start_failures
from motet.core.mcp import stream_link_client as client
from tests.fixtures.memory_redis import MemoryRedis


@pytest.fixture
def redis(monkeypatch: pytest.MonkeyPatch) -> MemoryRedis:
    store = MemoryRedis()
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", lambda *a, **k: store)
    return store


def test_a_failure_is_kept_per_instance_newest_first_and_cut_short(redis: MemoryRedis) -> None:
    start_failures.record_failed_start("acme", "weather", "weather:acme:u1", "did not start:\n exit 1 " + "x" * 900)
    start_failures.record_failed_start("acme", "weather", "weather:acme:u2", RuntimeError("no such command"))
    found = start_failures.failed_starts("acme", ["weather", "other"])
    assert list(found) == ["weather"]
    assert [row["instance_key"] for row in found["weather"]] == ["weather:acme:u2", "weather:acme:u1"]
    assert found["weather"][0]["error"] == "no such command"
    assert len(found["weather"][1]["error"]) == start_failures.ERROR_MAX_CHARS and "\n" not in found["weather"][1]["error"]
    assert redis.ttl(start_failures.start_failed_key("acme", "weather")) > 6 * 86400
    # One instance serves again: the other's failure stays. A restart of the server forgets them all.
    start_failures.clear_failed_start("acme", "weather", "weather:acme:u2")
    assert [row["instance_key"] for row in start_failures.failed_starts("acme", ["weather"])["weather"]] == [
        "weather:acme:u1"]
    start_failures.clear_failed_start("acme", "weather")
    assert start_failures.failed_starts("acme", ["weather"]) == {}
    assert start_failures.failed_starts("acme", []) == {}


def test_a_record_that_cannot_be_written_never_fails_the_call_that_noticed(monkeypatch: pytest.MonkeyPatch) -> None:
    def _down(*_a: Any, **_k: Any) -> Any:
        raise ConnectionError("valkey is away")

    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", _down)
    start_failures.record_failed_start("acme", "weather", "weather:acme", "x")
    start_failures.clear_failed_start("acme", "weather", "weather:acme")


def test_a_seats_error_event_is_recorded_and_its_restart_clears_it(redis: MemoryRedis) -> None:
    opened: List[Any] = []

    def _open(raw: Any) -> Any:
        opened.append(raw)
        return {"event_type": "error", "event_data": {"error": "the server stopped and was not restarted", "status": "failed"}}

    link = SimpleNamespace(tenant_id="acme", service_id="weather", instance_key="weather:acme", open_event=_open)
    client._note_serving(link, [("1-0", {b"event_type": b"progress"}), ("2-0", {"event_type": "health_check"})])
    assert opened == [] and start_failures.failed_starts("acme", ["weather"]) == {}  # neither is opened
    client._note_serving(link, [("3-0", {"event_type": "error"})])
    assert start_failures.failed_starts("acme", ["weather"])["weather"][0]["error"] == (
        "the server stopped and was not restarted")
    client._note_serving(link, [("4-0", {"event_type": "restarted"})])
    assert start_failures.failed_starts("acme", ["weather"]) == {}
