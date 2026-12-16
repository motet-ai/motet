"""
Motet - Event hub and the events stream on it

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-29

Description:
    The hub holds one pub/sub connection for many clients: it subscribes a
    channel on its first client and unsubscribes after its last, gives each
    client only its channels' messages, drops a client that stops reading,
    and after losing Valkey subscribes again and sends every client a
    resync. ``GET /api/v1/events`` on it keeps its contract (the caller's
    tenant, person and project, ``event_kinds``; an event naming no person
    or project only to a tenant admin) and adds
    ``records.changed`` for a client that asks for it, for the organization
    ``tenant_id`` names when the caller may see it.

Dependencies:
    - motet.interfaces.api.shared.event_hub
    - motet.interfaces.api.v1.events (through TestClient, with a scripted hub)

Usage:
    pytest tests/unit/interfaces/api/test_event_hub.py -q
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, Dict, Iterator, List, Optional, Set

import pytest

from motet.interfaces.api.shared import event_hub
from motet.interfaces.api.v1 import events as events_api
from motet.interfaces.api.shared.event_hub import RESYNC, EventHub, Subscription


class _PubSub:
    """A pub/sub connection: records SUBSCRIBE / UNSUBSCRIBE, serves queued messages, can fail once."""

    def __init__(self, server: "_Server") -> None:
        self.server = server

    async def subscribe(self, *channels: str) -> None:
        self.server.subscribed |= set(channels)
        self.server.calls.append(("subscribe", tuple(channels)))

    async def unsubscribe(self, *channels: str) -> None:
        self.server.subscribed -= set(channels)
        self.server.calls.append(("unsubscribe", tuple(channels)))

    async def get_message(self, ignore_subscribe_messages: bool = True, timeout: float = 0.5) -> Optional[Dict]:
        if self.server.fail_next:
            self.server.fail_next = False
            raise ConnectionError("valkey restarted")
        if self.server.messages:
            channel, data = self.server.messages.pop(0)
            if channel in self.server.subscribed:
                return {"type": "message", "channel": channel, "data": data}
        await asyncio.sleep(0.01)
        return None

    async def close(self) -> None:
        self.server.closed += 1


class _Server:
    def __init__(self) -> None:
        self.subscribed: Set[str] = set()
        self.calls: List[Any] = []
        self.messages: List[Any] = []
        self.connections = 0
        self.closed = 0
        self.fail_next = False

    def client(self) -> Any:
        server = self

        class _Client:
            def pubsub(self) -> _PubSub:
                server.connections += 1
                return _PubSub(server)

        return _Client()


async def _settle(rounds: int = 20) -> None:
    for _ in range(rounds):
        await asyncio.sleep(0.02)


async def test_one_connection_serves_many_clients_and_follows_their_channels() -> None:
    server = _Server()
    hub = EventHub(client_factory=server.client)
    a = await hub.subscribe({"acme:events:channel"})
    b = await hub.subscribe({"acme:events:channel", "acme:records:changed"})
    await _settle()
    assert server.connections == 1 and server.subscribed == {"acme:events:channel", "acme:records:changed"}
    server.messages += [("acme:records:changed", "r1"), ("acme:events:channel", "e1")]
    await _settle()
    assert await b.get(0.1) == ("acme:records:changed", "r1")
    assert await b.get(0.1) == ("acme:events:channel", "e1")
    assert await a.get(0.1) == ("acme:events:channel", "e1") and await a.get(0.05) is None
    await hub.unsubscribe(b)
    await _settle()
    assert server.subscribed == {"acme:events:channel"}  # the records channel had no client left
    await hub.unsubscribe(a)
    assert server.closed >= 1 and hub._task is None


async def test_a_client_that_arrives_while_the_last_one_leaves_is_served() -> None:
    server = _Server()
    hub = EventHub(client_factory=server.client)
    first = await hub.subscribe({"acme:events:channel"})
    await _settle()
    leaving = asyncio.create_task(hub.unsubscribe(first))
    await asyncio.sleep(0)  # the loop is being stopped
    second = await hub.subscribe({"acme:events:channel"})
    await leaving
    await _settle()
    server.messages.append(("acme:events:channel", "e1"))
    await _settle()
    assert await second.get(0.1) == ("acme:events:channel", "e1")
    await hub.unsubscribe(second)


async def test_a_client_is_ready_once_its_channels_are_subscribed() -> None:
    server = _Server()
    hub = EventHub(client_factory=server.client)
    sub = await hub.subscribe({"acme:records:changed"})
    assert not sub.ready.is_set()  # nothing subscribed yet: a message now would be missed
    assert await sub.wait_ready(1.0) and "acme:records:changed" in server.subscribed
    await hub.unsubscribe(sub)


async def test_a_lost_connection_resubscribes_and_resyncs_every_client(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(event_hub, "RECONNECT_MAX_SECONDS", 0.05)
    server = _Server()
    hub = EventHub(client_factory=server.client)
    sub = await hub.subscribe({"acme:records:changed"})
    await _settle()
    server.fail_next = True
    await _settle(40)
    assert server.connections == 2 and server.subscribed == {"acme:records:changed"}
    assert await sub.get(0.1) == RESYNC
    await hub.unsubscribe(sub)


async def test_a_client_that_stops_reading_is_dropped(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(event_hub, "QUEUE_SIZE", 2)
    sub = Subscription({"c"})
    for n in range(3):
        sub.offer(("c", str(n)))
    assert sub.dropped and sub.queue.qsize() == 2


class _ScriptedSub(Subscription):
    """Hands out its items, then ends the stream (``dropped``) once they are read."""

    def __init__(self, channels: Set[str], items: List[Any]) -> None:
        super().__init__(channels)
        self.items = list(items)
        self.ready.set()  # the scripted hub "subscribed" at once

    async def get(self, timeout: float) -> Optional[Any]:
        if self.items:
            return self.items.pop(0)
        self.dropped = True
        return None


class _ScriptedHub:
    def __init__(self, items: List[Any]) -> None:
        self.items, self.asked = items, []

    async def subscribe(self, channels: Set[str]) -> Subscription:
        self.asked.append(set(channels))
        return _ScriptedSub(channels, self.items)

    async def unsubscribe(self, sub: Subscription) -> None:
        return None


ADA = {"X-Principal-Id": "ada", "X-Tenant-Id": "acme", "X-Project-Id": "default"}


def _bus(kind: str, **data: Any) -> str:
    return json.dumps({"kind": kind, "data": {"tenant_id": "acme", **data}})


@pytest.fixture
def stream(monkeypatch: pytest.MonkeyPatch, memory_records: Dict[str, Any]) -> Iterator[Any]:
    from fastapi.testclient import TestClient

    monkeypatch.setenv("MOTET_ALLOW_INSECURE_PRINCIPAL_HEADERS", "true")
    memory_records["tenant"].seed("acme", "research")
    memory_records["tenant"].seed("globex")
    memory_records["tenant"].seed("operator")
    from motet.interfaces.http import create_app

    client = TestClient(create_app())

    def _run(items: List[Any], query: str = "", headers: Dict[str, str] = ADA) -> Any:
        hub = _ScriptedHub(items)
        monkeypatch.setattr("motet.interfaces.api.v1.events.get_event_hub", lambda: hub)
        resp = client.get(f"/api/v1/events{query}", headers=headers)
        if resp.status_code != 200:
            return resp.status_code, []
        body = resp.text
        assert body.startswith(": connected\n\n")  # a first byte before any event
        events = [json.loads(line[5:]) for line in body.splitlines() if line.startswith("data:")]
        return hub.asked, events

    yield _run


def test_the_stream_keeps_its_tenant_person_and_kind_filters(stream: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    items = [
        ("acme:events:channel", _bus("a_completed", principal_id="ada", project_id="default")),
        ("acme:events:channel", _bus("b_completed", principal_id="bob")),  # another person's
        ("acme:events:channel", json.dumps({"kind": "c", "data": {"tenant_id": "globex"}})),  # another tenant's
        ("acme:events:channel", _bus("d", project_id="research")),  # another project's
        ("acme:events:channel", json.dumps({"kind": "f", "data": {"tenant_id": "acme"},  # bob's, named in provenance
                                            "provenance": {"principal_id": "bob", "project_id": "default"}})),
        ("acme:events:channel", _bus("e")),  # the organization's own: names no person or project
    ]
    asked, events = stream(items)
    assert asked == [{"acme:events:channel"}]  # no records channel unless asked
    assert [e["kind"] for e in events] == ["a_completed"]  # a member gets no event that names no one
    asked, events = stream(list(items), "?event_kinds=e")
    assert events == []
    monkeypatch.setattr(events_api, "is_tenant_admin", lambda principal, tenant_id: True)
    _, events = stream(list(items))
    assert [e["kind"] for e in events] == ["a_completed", "e"]  # a tenant admin gets the organization's


def test_records_changed_reaches_a_client_that_asks_for_it(stream: Any) -> None:
    records = json.dumps({"records": ["runs"], "task_ids": ["t1"], "at": "2026-10-27T00:00:00+00:00"})
    items = [("acme:records:changed", records), RESYNC,
             ("acme:events:channel", _bus("e", principal_id="ada", project_id="default"))]
    asked, events = stream(list(items), "?event_kinds=records.changed")
    assert asked == [{"acme:records:changed"}]  # only records.changed: the event channel is not needed
    assert [(e["kind"], e["data"]["records"], e["data"]["resync"]) for e in events] == [
        ("records.changed", ["runs"], False), ("records.changed", [], True)]
    assert events[0]["data"]["task_ids"] == ["t1"] and events[0]["data"]["tenant_id"] == "acme"
    asked, events = stream(list(items), "?event_kinds=records.changed,e")
    assert asked == [{"acme:events:channel", "acme:records:changed"}]
    assert [e["kind"] for e in events] == ["records.changed", "records.changed", "e"]
    _, events = stream(list(items))
    assert [e["kind"] for e in events] == ["e"]  # a client that did not ask sees no records.changed


def test_records_changed_follows_another_organization_only_for_a_platform_admin(stream: Any) -> None:
    records = json.dumps({"records": ["approvals"], "task_ids": [], "at": "2026-10-27T00:00:00+00:00"})
    asked, events = stream([("acme:records:changed", records)], "?event_kinds=records.changed&tenant_id=acme")
    assert asked == [{"acme:records:changed"}] and events[0]["data"]["tenant_id"] == "acme"  # its own
    assert stream([], "?event_kinds=records.changed&tenant_id=globex") == (403, [])
    admin = {"X-Principal-Id": "root", "X-Tenant-Id": "operator", "X-Project-Id": "default", "X-Roles": "motet-admin"}
    asked, events = stream([("globex:records:changed", records)], "?event_kinds=records.changed&tenant_id=globex",
                           admin)
    assert asked == [{"globex:records:changed"}]
    assert [(e["kind"], e["data"]["tenant_id"]) for e in events] == [("records.changed", "globex")]
    asked, _ = stream([], "?event_kinds=records.changed,e&tenant_id=globex", admin)
    assert asked == [{"operator:events:channel", "globex:records:changed"}]  # other events stay its own
