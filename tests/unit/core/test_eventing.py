"""
Motet - Event Bus and Observer Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    Unit tests for the event bus and its observers: EventObserverManager
    registration and notification, StreamingObserver stopping on its
    terminal event, EventBus routing tenant events to the tenant channel
    and the rest to the platform channel, and the manager consuming
    pattern-subscribed messages.

Dependencies:
    - pytest / pytest-asyncio: test framework
    - unittest.mock: Redis client and pubsub stand-ins
    - motet.core.workers.events / event_observer_manager / observers

Usage:
    pytest tests/unit/core/test_eventing.py -q

Notes:
    - No test reaches Redis: the bus and the manager get MagicMock clients.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from motet.core.distributed.tenant_keys import EVENT_BUS_PSUBSCRIBE_PATTERN
from motet.core.workers.event_observer_manager import EventObserverManager
from motet.core.workers.events import EventBus


@pytest.mark.asyncio
async def test_event_observer_manager_notifies_registered_observers():
    """A registered observer receives matching events until it is unregistered."""
    event_manager = EventObserverManager()
    
    # Create test observer that implements the Observer interface
    class TestObserver:
        def __init__(self):
            self.name = "test_observer"
            self.events = []
        
        def get_event_filter(self):
            """Return event filter for this observer."""
            from motet.core.workers.observers import EventFilter
            return EventFilter(event_types={"test"})
        
        def handle_event_safely(self, event):
            """Handle event safely - required by Observer interface."""
            try:
                self.events.append(event)
                return True
            except Exception:
                return False
    
    observer = TestObserver()
    
    # Register observer
    event_manager.register_observer(observer)
    assert observer in event_manager.observers
    
    # Test event notification using the private method (for testing purposes)
    from motet.core.workers.events import Event
    test_event = Event(
        event_type="test",
        data={"test_data": "test_value"},
        source="test_source"
    )
    await event_manager._notify_observers(test_event)
    
    # Verify observer received the event
    assert len(observer.events) == 1
    assert observer.events[0].event_type == "test"
    
    # Unregister observer
    event_manager.unregister_observer(observer)
    assert observer not in event_manager.observers


@pytest.mark.asyncio
async def test_streaming_observer_integration():
    """Test StreamingObserver deactivates on matching stop event."""
    from motet.core.workers.observers import StreamingObserver, Event

    streaming_observer = StreamingObserver(
        name="test_streaming",
        task_id="test_task_123",
        stream_until_event="command_completed",
        target_command_type="agent_turn"
    )

    assert streaming_observer._active

    test_event = Event(
        event_type="command_completed",
        data={"command_type": "agent_turn", "task_id": "test_task_123"},
        source="test_source"
    )

    # Patch the observers logger to avoid structlog conflict where
    # logger.debug(..., event=...) collides with structlog's positional `event` arg.
    with patch("motet.core.workers.observers.logger"):
        streaming_observer.on_event(test_event)

    assert not streaming_observer._active


def test_event_bus_publish_routes_tenant_vs_platform() -> None:
    """Tenant-attributed events use {tid}:events:channel; others stay platform."""
    bus = EventBus()
    fake_redis = MagicMock()
    bus._redis = fake_redis

    bus.publish({
        "kind": "command_started",
        "data": {"tenant_id": "acme", "command_id": "c1"},
    })
    channel, payload = fake_redis.publish.call_args[0]
    assert channel == "acme:events:channel"
    assert json.loads(payload)["data"]["tenant_id"] == "acme"

    fake_redis.reset_mock()
    bus.publish({"kind": "circuit_breaker", "state": "open"})
    channel, payload = fake_redis.publish.call_args[0]
    assert channel == "motet:events:channel"

    fake_redis.reset_mock()
    bus.publish({"kind": "command_started", "data": {"command_id": "c2"}})
    channel, _payload = fake_redis.publish.call_args[0]
    assert channel == "motet:events:channel"

    stats = bus.get_stats()
    assert stats["redis_channel"] == "motet:events:channel"


def test_event_observer_manager_uses_psubscribe_pattern() -> None:
    manager = EventObserverManager()
    assert manager.redis_pattern == EVENT_BUS_PSUBSCRIBE_PATTERN


def test_unreadable_assignment_subscribes_to_the_platform_channel_not_the_wildcard() -> None:
    """An assignment read error never widens the subscription to every tenant's events."""
    with patch("motet.core.workers.worker_assignment.worker_event_channels",
               side_effect=RuntimeError("assignment unreadable")):
        channels = EventObserverManager._resolve_channels()
    assert channels == ["motet:events:channel"]


@pytest.mark.asyncio
async def test_event_observer_manager_psubscribes_and_handles_pmessage() -> None:
    manager = EventObserverManager()
    received = []

    class _Observer:
        name = "pattern_observer"

        def get_event_filter(self):
            from motet.core.workers.observers import EventFilter
            return EventFilter()

        def handle_event_safely(self, event):
            received.append(event)
            return True

    manager.register_observer(_Observer())
    payload = json.dumps({
        "kind": "command_started",
        "data": {"tenant_id": "acme"},
    })
    messages = [
        {
            "type": "pmessage",
            "pattern": EVENT_BUS_PSUBSCRIBE_PATTERN,
            "channel": "acme:events:channel",
            "data": payload,
        },
        None,
    ]

    async def _get_message(timeout=1.0):
        if messages:
            return messages.pop(0)
        manager.running = False
        return None

    pubsub = AsyncMock()
    pubsub.get_message = _get_message
    manager.redis_client = MagicMock()
    manager.redis_client.pubsub = MagicMock(return_value=pubsub)
    manager.running = True
    await manager._consume_events()

    pubsub.psubscribe.assert_awaited_with(EVENT_BUS_PSUBSCRIBE_PATTERN)
    pubsub.punsubscribe.assert_awaited_with(EVENT_BUS_PSUBSCRIBE_PATTERN)
    assert len(received) == 1
    assert received[0].event_type == "command_started"
    assert received[0].data["tenant_id"] == "acme"




class _BlockingPubSub:
    """A pub/sub whose message wait lasts until it is cancelled or its 1 s timeout passes."""

    def __init__(self) -> None:
        self.waits = 0
        self.closed = False
        self.waiting = threading.Event()

    async def subscribe(self, *channels: str) -> None:
        return None

    async def unsubscribe(self, *channels: str) -> None:
        return None

    async def get_message(self, timeout: float = 1.0):
        self.waits += 1
        self.waiting.set()
        await asyncio.sleep(timeout)
        return None

    async def close(self) -> None:
        self.closed = True


def _consumer_on_its_own_thread(manager: EventObserverManager) -> "tuple[asyncio.AbstractEventLoop, threading.Thread]":
    """Start ``manager`` consuming on a loop that runs on another thread, as a worker seat's observer thread does."""
    loop = asyncio.new_event_loop()

    def _run() -> None:
        asyncio.set_event_loop(loop)
        loop.run_until_complete(manager.start_consuming())
        loop.run_forever()
        loop.close()

    thread = threading.Thread(target=_run, daemon=True, name="test-observer-loop")
    thread.start()
    return loop, thread


def _blocking_manager(monkeypatch: pytest.MonkeyPatch) -> "tuple[EventObserverManager, _BlockingPubSub]":
    from motet.core.workers import event_observer_manager as observer_mod

    manager = EventObserverManager()
    manager.channels = ["motet:events:channel"]
    pubsub = _BlockingPubSub()
    manager.redis_client = MagicMock()
    manager.redis_client.pubsub = MagicMock(return_value=pubsub)
    monkeypatch.setattr(observer_mod, "_event_observer_manager", manager)
    monkeypatch.setattr(observer_mod, "_dropped_closed", None)
    monkeypatch.setattr(observer_mod, "_saved_observers", [])
    return manager, pubsub


def test_a_snapshot_drop_interrupts_a_consumer_waiting_for_a_message(monkeypatch: pytest.MonkeyPatch) -> None:
    """A seat's quiesce waits for the consumer's socket to close: that is at once, not the 1 s message wait."""
    from motet.core.workers import event_observer_manager as observer_mod

    manager, pubsub = _blocking_manager(monkeypatch)
    loop, thread = _consumer_on_its_own_thread(manager)
    try:
        assert pubsub.waiting.wait(5.0)
        assert not manager.closed.is_set()
        began = time.monotonic()
        assert observer_mod._drop_for_snapshot() is True
        assert observer_mod.wait_dropped_consumer_closed(5.0) is True
        assert time.monotonic() - began < 0.5
        assert pubsub.closed and pubsub.waits == 1 and manager.running is False
        assert observer_mod._event_observer_manager is None
    finally:
        loop.call_soon_threadsafe(loop.stop)
        thread.join(5.0)


def test_a_consumer_delivering_an_event_finishes_it_before_a_drop_stops_it(monkeypatch: pytest.MonkeyPatch) -> None:
    """The interrupt reaches a message wait only: an observer in the middle of an event is not cancelled."""
    from motet.core.workers import event_observer_manager as observer_mod
    from motet.core.workers.observers import Event, EventFilter

    manager, pubsub = _blocking_manager(monkeypatch)
    handling, release, handled = threading.Event(), threading.Event(), []

    class _SlowObserver:
        name = "slow"

        def get_event_filter(self) -> EventFilter:
            return EventFilter()

        def handle_event_safely(self, event: Event) -> bool:
            handling.set()
            release.wait(5.0)
            handled.append(event.event_type)
            return True

    manager.register_observer(_SlowObserver())
    payload = json.dumps({"kind": "command_started", "data": {"tenant_id": "acme"}})

    async def _one_message(timeout: float = 1.0):
        pubsub.waits += 1
        return {"type": "message", "channel": "motet:events:channel", "data": payload}

    pubsub.get_message = _one_message  # type: ignore[method-assign]
    loop, thread = _consumer_on_its_own_thread(manager)
    try:
        assert handling.wait(5.0)
        assert observer_mod._drop_for_snapshot() is True
        assert observer_mod.wait_dropped_consumer_closed(0.05) is False  # still delivering
        release.set()
        assert observer_mod.wait_dropped_consumer_closed(5.0) is True
        assert handled == ["command_started"] and pubsub.closed and pubsub.waits == 1
    finally:
        release.set()
        loop.call_soon_threadsafe(loop.stop)
        thread.join(5.0)


@pytest.mark.asyncio
async def test_a_coroutine_waits_for_a_dropped_consumer_on_its_own_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    """A seat's consumer can run on the loop that quiesces it, so the wait has to yield to it."""
    from motet.core.workers import event_observer_manager as observer_mod

    manager, pubsub = _blocking_manager(monkeypatch)
    await manager.start_consuming()
    while not pubsub.waits:
        await asyncio.sleep(0)
    assert observer_mod._drop_for_snapshot() is True
    began = time.monotonic()
    assert await observer_mod.await_dropped_consumer_closed(5.0) is True
    assert time.monotonic() - began < 0.5 and pubsub.closed


@pytest.mark.asyncio
async def test_no_consumer_and_a_consumer_that_never_ran_count_as_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.workers import event_observer_manager as observer_mod

    monkeypatch.setattr(observer_mod, "_event_observer_manager", None)
    monkeypatch.setattr(observer_mod, "_dropped_closed", None)
    assert observer_mod._drop_for_snapshot() is False
    assert observer_mod.wait_dropped_consumer_closed(5.0) is True
    assert await observer_mod.await_dropped_consumer_closed(5.0) is True

    manager, _pubsub = _blocking_manager(monkeypatch)  # registered, never started: it holds no socket
    assert observer_mod._drop_for_snapshot() is True
    assert observer_mod.wait_dropped_consumer_closed(5.0) is True


@pytest.mark.asyncio
async def test_a_wait_for_a_consumer_that_does_not_close_ends_at_its_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.workers import event_observer_manager as observer_mod
    from motet.core.workers.concurrency_primitives import WorkerEvent

    monkeypatch.setattr(observer_mod, "_dropped_closed", WorkerEvent())
    assert observer_mod.wait_dropped_consumer_closed(0.02) is False
    assert await observer_mod.await_dropped_consumer_closed(0.02) is False
