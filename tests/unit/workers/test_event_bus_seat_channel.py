"""
Motet - EventBus channel tests: seats never publish on the platform channel

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-21

Description:
    A process that serves one tenant (a tenant worker) publishes every
    event on its tenant's channel,
    whatever tenant the event names; a blank worker publishes none; the
    platform worker and other fleet processes follow the event's tenant (the platform
    channel when it has none, or when it is the shared MCP discovery identity).

Dependencies:
    - motet.core.workers.events: EventBus

Usage:
    pytest tests/unit/workers/test_event_bus_seat_channel.py -q
"""

from __future__ import annotations

import pytest

from motet.core.workers.events import EventBus

pytestmark = pytest.mark.unit


class _Redis:
    def __init__(self) -> None:
        self.published = []

    def publish(self, channel, payload):
        self.published.append(channel)
        return 1


@pytest.mark.parametrize("assignment,expected", [
    (None, ["motet:events:channel"]),
    ("platform", ["motet:events:channel"]),
    ("acme", ["acme:events:channel"]),
    ("unassigned", []),
])
def test_untenanted_events_follow_the_worker(monkeypatch, assignment, expected) -> None:
    monkeypatch.setattr("motet.core.workers.worker_assignment.get_worker_assignment", lambda: assignment)
    monkeypatch.setattr("motet.core.workers.events.portal_redis_call", lambda op, **kw: op(kw["sync_client"]))
    bus = EventBus()
    bus._redis = _Redis()
    bus.publish({"event_type": "circuit_breaker_opened", "data": {}})
    assert bus._redis.published == expected
    bus._redis.published.clear()
    bus.publish({"event_type": "x", "data": {"tenant_id": "discovery-tenant"}})
    # A fleet worker follows the event's tenant, and the shared discovery identity's is the platform's channel (it
    # has no tenant plane of its own, so the gateway would refuse its own); a seat keeps to its own channel.
    assert bus._redis.published == {None: ["motet:events:channel"],
                                    "platform": ["motet:events:channel"],
                                    "acme": ["acme:events:channel"],
                                    "unassigned": []}[assignment]
