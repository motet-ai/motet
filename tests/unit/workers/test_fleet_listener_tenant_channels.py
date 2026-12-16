"""
Motet - Fleet Listener Tenant Channel Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-01

Description:
    The API's event observer manager (a fleet listener: no assignment) on
    a stack with tenant Valkeys. Its wildcard reaches only the platform's
    instance, so a tenant whose channel is on its own Valkey is heard only
    through a subscription to that channel. The vault client asks
    ``hears_vault_changes`` before it keeps a tenant's row: the first ask
    subscribes the channel (with the tenant's waking login, which the
    gateway parks while the Valkey sleeps), and the answer is True only
    once the subscription is confirmed. A tenant event then reaches the
    observers. A lost tenant connection drops that tenant (its copies go,
    its connection is closed, never reconnected) and the consumer goes on;
    a tenant nothing asked for in ten minutes is left; a tenant in the
    asleep set is not subscribed; a tenant whose channel is on the
    platform's instance is heard through the wildcard. A subscribe the
    gateway refuses closes that connection and costs no other tenant's
    copies; a silent reconnect (a confirmation repeated without being asked
    for) drops the tenant and subscribes it again through a freshly
    resolved URL, and on the platform's wildcard drops every copy; a tenant
    whose subscribe resolves another URL than the one it is heard on (its
    Valkey moved) is unheard and its copies dropped until the new
    subscription is confirmed; a connection closed before its subscribe was
    confirmed (a read error, a moved tenant) no longer awaits that
    confirmation, so a later reconnect is still noticed; a row changed while a read ran is not kept,
    while another tenant's change does not stop it; a consumer that recovers from read errors drops every
    copy once more. A gateway that never answers holds up no other
    tenant's subscribe and no event: its tenant's subscribe times out, the
    tenant backs off and is not heard (its rows are not kept) meanwhile.

Dependencies:
    - motet.core.workers.event_observer_manager: EventObserverManager
    - motet.core.distributed.plane_router: RoutingClient over stand-in pub/sub connections
    - motet.core.security.vault_cache_observer: hears_vault_changes, VaultCacheObserver

Usage:
    pytest tests/unit/workers/test_fleet_listener_tenant_channels.py -q

Notes:
    - Each stand-in connection confirms a (p)subscribe with the message a
      Valkey sends, answers from a queue and can be told to fail its next
      read; a URL in ``GATES`` answers a subscribe only once its gate is set,
      and one in ``UNCONFIRMED`` takes a subscribe without confirming it.
    - ``hears_tenant`` asks for a tenant each time it answers False, and an
      ask taken up after the first subscribe was sent starts a second one.
      A test that needs exactly one subscribe asks once and waits on
      ``tenants_heard``.
    - acme's waking login is ``fleet:acme``, its sweep login
      ``fleet-nowake:acme``; globex has no Valkey of its own (its channel
      is on the platform's instance).
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest

from motet.core.distributed.plane_router import RoutingClient
from motet.core.distributed.tenant_valkey_sleep import wakes_for
from motet.core.workers import event_observer_manager as eom
from motet.core.workers.observers import Event, EventFilter, Observer

PLATFORM_URL = "redis://platform:6379/0"
ACME_WAKING = "redis://fleet:acme:pw@gateway:6390/0"
ACME_SWEEP = "redis://fleet-nowake:acme:pw@gateway:6390/0"
ACME_MOVED = "redis://fleet:acme:pw@gateway-b:6390/0"
INITECH_WAKING = "redis://fleet:initech:pw@gateway-c:6390/0"
# URLs whose connections fail to connect (a gateway down mid-deploy).
REFUSED: set = set()
# URLs whose connect never answers (a gateway host gone silent).
BLACKHOLED: set = set()
# URLs whose subscribe is answered only once the event is set (a gateway slow to answer).
GATES: Dict[str, asyncio.Event] = {}
# URLs whose subscribe is sent but whose confirmation has not arrived.
UNCONFIRMED: set = set()
REPEAT = {"type": "subscribe", "channel": "acme:events:channel", "data": 1}


class _Conn:
    """One pub/sub connection: confirms what it is asked to (un)subscribe, answers from a queue."""

    def __init__(self, url: str, log: List[Any]) -> None:
        self.url, self.log = url, log
        self.queue: List[Dict[str, Any]] = []
        self.fail: Optional[BaseException] = None
        self.closed = False
        self.subscribed = True

    async def subscribe(self, *channels: Any, **_h: Any) -> None:
        self.log.append((self.url, "subscribe", channels))
        if self.url in BLACKHOLED:
            await asyncio.sleep(3600)
        if self.url in REFUSED:
            self.refused = True  # redis-py leaves the connection unset when its connect fails
            raise ConnectionError(f"connecting to {self.url} refused")
        if self.url in GATES:
            await GATES[self.url].wait()
        if self.url in UNCONFIRMED:
            return
        self.queue.extend({"type": "subscribe", "channel": c, "data": 1} for c in channels)

    async def psubscribe(self, *patterns: Any, **_h: Any) -> None:
        self.log.append((self.url, "psubscribe", patterns))
        self.queue.extend({"type": "psubscribe", "channel": p, "data": 1} for p in patterns)

    async def unsubscribe(self, *channels: Any) -> None:
        self.log.append((self.url, "unsubscribe", channels))

    async def punsubscribe(self, *patterns: Any) -> None:
        self.log.append((self.url, "punsubscribe", patterns))

    async def close(self) -> None:
        self.closed = True
        self.log.append((self.url, "close", ()))

    async def get_message(self, ignore_subscribe_messages: bool = False, timeout: Any = 0.0) -> Any:
        assert not self.closed, f"a closed connection to {self.url} was read (it would reconnect)"
        if getattr(self, "refused", False):
            raise RuntimeError("pubsub connection not set: did you forget to call subscribe() or psubscribe()?")
        if self.fail is not None:
            error, self.fail = self.fail, None
            raise error
        if self.queue:
            return self.queue.pop(0)
        if timeout:
            await asyncio.sleep(min(float(timeout), 0.005))
        return None


class _Recorder(Observer):
    def __init__(self) -> None:
        super().__init__(name="recorder")
        self.events: List[Event] = []
        self.missed: List[Optional[str]] = []

    def get_event_filter(self) -> EventFilter:
        return EventFilter(event_types=set(), tags=set())

    def on_event(self, event: Event) -> None:
        self.events.append(event)

    def on_events_missed(self, tenant_id: Optional[str]) -> None:
        self.missed.append(tenant_id)


@pytest.fixture()
def fleet(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    log: List[Any] = []
    conns: Dict[str, List[_Conn]] = {}

    def _open(url: str) -> _Conn:
        conn = _Conn(url, log)
        conns.setdefault(url, []).append(conn)
        return conn

    where = {"acme": ACME_WAKING}

    def _url_for(tenant_id: str) -> str:
        if tenant_id == "globex":
            return PLATFORM_URL  # no Valkey of its own
        if tenant_id == "initech":
            return INITECH_WAKING
        return where["acme"] if wakes_for(tenant_id) else ACME_SWEEP

    routed = RoutingClient(SimpleNamespace(pubsub=lambda **_k: _open(PLATFORM_URL)),
                           lambda url: SimpleNamespace(pubsub=lambda **_k: _open(url)), is_async=True,
                           platform_url=PLATFORM_URL, url_for_tenant=_url_for, strict=True)
    asleep: set = set()
    monkeypatch.setattr(eom, "get_pubsub_redis_client", lambda *_a, **_k: routed)
    monkeypatch.setattr(eom.EventObserverManager, "_resolve_channels", staticmethod(lambda: None))
    monkeypatch.setattr("motet.core.distributed.tenant_valkey_sleep.asleep_tenants", lambda **_k: frozenset(asleep))
    manager = eom.EventObserverManager()
    recorder = _Recorder()
    manager.register_observer(recorder)
    REFUSED.clear()
    BLACKHOLED.clear()
    GATES.clear()
    UNCONFIRMED.clear()
    return SimpleNamespace(manager=manager, recorder=recorder, log=log, conns=conns, asleep=asleep, where=where,
                           routed=routed)


async def _until(check: Any, seconds: float = 2.0) -> None:
    deadline = asyncio.get_running_loop().time() + seconds
    while not check():
        assert asyncio.get_running_loop().time() < deadline, "timed out"
        await asyncio.sleep(0.005)


def _event(tenant_id: str) -> Dict[str, Any]:
    payload = Event(event_type="vault.credential_changed", source="vault_service",
                    data={"credential_id": "oauth:google", "tenant_id": tenant_id}).to_dict()
    return {"type": "message", "channel": f"{tenant_id}:events:channel", "data": json.dumps(payload, default=str)}


def test_a_tenant_channel_is_heard_only_after_its_subscription_is_confirmed(fleet) -> None:
    async def scenario() -> None:
        manager = fleet.manager
        await manager.start_consuming()
        try:
            await _until(lambda: (PLATFORM_URL, "psubscribe", ("*:events:channel",)) in fleet.log)
            assert (ACME_WAKING, "psubscribe", ("*:events:channel",)) not in fleet.log  # the wildcard never reaches acme
            assert manager.hears_tenant("acme") is False  # the first ask subscribes; that read is not kept
            await _until(lambda: manager.hears_tenant("acme"))
            # Subscribed with acme's waking login (parkable at its gateway), never the sweep's.
            assert (ACME_WAKING, "subscribe", ("acme:events:channel",)) in fleet.log
            assert not any(entry[0] == ACME_SWEEP for entry in fleet.log)
            fleet.conns[ACME_WAKING][-1].queue.append(_event("acme"))
            await _until(lambda: fleet.recorder.events)
            assert fleet.recorder.events[0].data["tenant_id"] == "acme"
            # globex's channel is on the platform's instance: the wildcard hears it.
            assert manager.hears_tenant("globex") is True and manager.hears_tenant(None) is True
            assert manager.hears_tenant(None, unknown_home=True) is False
        finally:
            await manager.stop_consuming()

    asyncio.run(scenario())


def test_a_lost_tenant_connection_drops_that_tenant_and_the_consumer_goes_on(fleet) -> None:
    async def scenario() -> None:
        manager = fleet.manager
        await manager.start_consuming()
        try:
            manager.hears_tenant("acme")
            await _until(lambda: manager.hears_tenant("acme"))
            first = fleet.conns[ACME_WAKING][-1]
            first.fail = ConnectionError("gateway restarted")
            await _until(lambda: first.closed)
            assert fleet.recorder.missed == ["acme"]  # its copies went
            assert manager.running and manager.consumer_task is not None and not manager.consumer_task.done()
            # Heard again only through a new subscription, which its next read asks for.
            assert manager.hears_tenant("acme") is False
            await _until(lambda: manager.hears_tenant("acme"))
            assert len(fleet.conns[ACME_WAKING]) == 2
        finally:
            await manager.stop_consuming()

    asyncio.run(scenario())


def test_an_idle_tenant_is_left_and_an_asleep_one_is_not_subscribed(fleet, monkeypatch) -> None:
    async def scenario() -> None:
        manager = fleet.manager
        await manager.start_consuming()
        try:
            fleet.asleep.add("acme")
            assert manager.hears_tenant("acme") is False
            await asyncio.sleep(0.05)
            assert not any(entry[1] == "subscribe" for entry in fleet.log)  # asleep: nothing subscribed
            fleet.asleep.clear()
            manager.hears_tenant("acme")
            await _until(lambda: manager.hears_tenant("acme"))
            monkeypatch.setattr(eom, "TENANT_IDLE_SECONDS", 0.0)
            manager._next_idle_check = 0.0
            await _until(lambda: fleet.conns[ACME_WAKING][-1].closed)
            assert manager.tenants_heard() == [] and fleet.recorder.missed == ["acme"]
        finally:
            await manager.stop_consuming()

    asyncio.run(scenario())


def test_the_vault_client_keeps_a_tenant_row_only_once_its_channel_is_heard(fleet, monkeypatch) -> None:
    from motet.core.security import vault_cache_observer

    observer = vault_cache_observer.VaultCacheObserver()
    monkeypatch.setattr(vault_cache_observer, "_vault_cache_observer", observer)
    monkeypatch.setattr(eom, "get_event_observer_manager", lambda: fleet.manager)
    fleet.manager.register_observer(observer)

    async def scenario() -> None:
        await fleet.manager.start_consuming()
        try:
            assert vault_cache_observer.hears_vault_changes("acme") is False
            await _until(lambda: vault_cache_observer.hears_vault_changes("acme"))
            assert vault_cache_observer.hears_vault_changes(vault_cache_observer.UNKNOWN_HOME) is False
        finally:
            await fleet.manager.stop_consuming()
        assert vault_cache_observer.hears_vault_changes("acme") is False  # no consumer: nothing is heard

    asyncio.run(scenario())


def test_a_missed_tenant_drops_only_that_tenants_copies(monkeypatch) -> None:
    from motet.core.security import vault_cache_observer
    from motet.core.security.vault_client import VaultClient

    client = VaultClient(vault_service=SimpleNamespace())
    client._store_in_cache(client._make_cache_key("alice", "oauth:google", tenant_id="acme"), {"v": 1})
    client._store_in_cache(client._make_cache_key("bob", "oauth:google", tenant_id="globex"), {"v": 2})
    monkeypatch.setattr("motet.core.security.vault_client._vault_client", client)
    observer = vault_cache_observer.VaultCacheObserver()
    observer.on_events_missed("acme")
    assert [k[1] for k in client._local_cache] == ["globex"]
    observer.on_events_missed(None)
    assert client._local_cache == {}
    monkeypatch.setattr("motet.core.security.vault_client._vault_client", None)
    observer.on_events_missed(None)  # a process that never made a client builds none


def test_a_refused_tenant_subscribe_closes_that_connection_and_costs_no_one_else(fleet, monkeypatch) -> None:
    """A gateway down mid-deploy: the half-open connection is not read again, and no other copy is dropped."""
    monkeypatch.setattr(eom, "TENANT_SUBSCRIBE_RETRY_SECONDS", 0.0)  # no backoff: the next ask retries

    async def scenario() -> None:
        manager = fleet.manager
        await manager.start_consuming()
        try:
            REFUSED.add(ACME_WAKING)
            assert manager.hears_tenant("acme") is False
            await _until(lambda: fleet.conns.get(ACME_WAKING) and fleet.conns[ACME_WAKING][-1].closed)
            await asyncio.sleep(0.05)
            assert manager.delivery_failures == 0 and None not in fleet.recorder.missed
            assert manager.running and not manager.consumer_task.done()
            # The gateway is back: the next read's ask subscribes on a new connection.
            REFUSED.clear()
            manager.hears_tenant("acme")
            await _until(lambda: manager.hears_tenant("acme"))
            assert len(fleet.conns[ACME_WAKING]) == 2
        finally:
            await manager.stop_consuming()

    asyncio.run(scenario())


def test_a_silent_reconnect_drops_the_tenant_and_subscribes_it_where_its_valkey_is_now(fleet) -> None:
    """redis-py reconnects inside a read and subscribes again: the repeated confirmation is the only sign."""
    async def scenario() -> None:
        manager = fleet.manager
        await manager.start_consuming()
        try:
            # One ask, so one subscribe: a second ask before the confirmation is
            # read would start a subscribe of its own, which could resolve the
            # moved URL below and drop the tenant before the repeat is read.
            manager.hears_tenant("acme")
            await _until(lambda: manager.tenants_heard() == ["acme"])
            first = fleet.conns[ACME_WAKING][-1]
            fleet.where["acme"] = ACME_MOVED  # it slept on one host and woke on another
            first.queue.append({"type": "subscribe", "channel": "acme:events:channel", "data": 1})
            await _until(lambda: first.closed)
            assert fleet.recorder.missed == ["acme"]
            assert not first.queue  # the repeated confirmation was read: that is what dropped it
            await _until(lambda: manager.hears_tenant("acme"))
            assert (ACME_MOVED, "subscribe", ("acme:events:channel",)) in fleet.log
            # A reconnect of the platform's wildcard: every copy goes.
            fleet.conns[PLATFORM_URL][-1].queue.append({"type": "psubscribe", "channel": "*:events:channel", "data": 1})
            await _until(lambda: None in fleet.recorder.missed)
        finally:
            await manager.stop_consuming()

    asyncio.run(scenario())


def test_a_tenant_whose_valkey_moved_is_unheard_until_its_new_subscription_is_confirmed(fleet) -> None:
    """An ask from before a confirmation, taken up after it, resolves the URL the tenant's Valkey moved to."""
    async def scenario() -> None:
        manager = fleet.manager
        await manager.start_consuming()
        try:
            manager.hears_tenant("acme")
            await _until(lambda: manager.tenants_heard() == ["acme"])
            first = fleet.conns[ACME_WAKING][-1]
            fleet.where["acme"] = ACME_MOVED  # it slept on one host and woke on another
            GATES[ACME_MOVED] = gate = asyncio.Event()  # the new gateway has not answered yet
            with manager._tenant_lock:  # the ask hears_tenant left before the confirmation was read
                manager._tenants_requested.add("acme")
            await _until(lambda: first.closed)
            # Unheard, and its copies dropped, before the new subscribe is answered.
            assert fleet.recorder.missed == ["acme"]
            assert manager.tenants_heard() == [] and manager.hears_tenant("acme") is False
            assert (ACME_MOVED, "subscribe", ("acme:events:channel",)) in fleet.log
            gate.set()
            await _until(lambda: manager.tenants_heard() == ["acme"])
            assert fleet.recorder.missed == ["acme"]  # dropped once
            fleet.conns[ACME_MOVED][-1].queue.append(_event("acme"))
            await _until(lambda: fleet.recorder.events)
            assert fleet.recorder.events[0].data["tenant_id"] == "acme"
        finally:
            await manager.stop_consuming()

    asyncio.run(scenario())


def _subscribe_sent(fleet: SimpleNamespace, url: str) -> bool:
    """Whether acme's subscribe on ``url`` was sent and its task has ended."""
    return (url, "subscribe", ("acme:events:channel",)) in fleet.log and not fleet.manager._subscribing


def test_a_confirmation_lost_with_its_connection_does_not_hide_a_later_reconnect(fleet) -> None:
    """A connection that fails before its subscribe is confirmed: that confirmation is no longer awaited."""
    async def scenario() -> None:
        manager = fleet.manager
        await manager.start_consuming()
        try:
            UNCONFIRMED.add(ACME_WAKING)
            manager.hears_tenant("acme")
            await _until(lambda: _subscribe_sent(fleet, ACME_WAKING))
            first = fleet.conns[ACME_WAKING][-1]
            first.fail = ConnectionError("gateway restarted")  # before the confirmation is read
            await _until(lambda: first.closed)
            assert fleet.recorder.missed == ["acme"] and manager.tenants_heard() == []
            UNCONFIRMED.clear()
            manager.hears_tenant("acme")
            await _until(lambda: manager.tenants_heard() == ["acme"])
            second = fleet.conns[ACME_WAKING][-1]
            assert second is not first
            # A silent reconnect of the new connection: the confirmation the first
            # one never gave does not stand in for this repeat.
            second.queue.append(dict(REPEAT))
            await _until(lambda: second.closed)
            assert fleet.recorder.missed == ["acme", "acme"]
        finally:
            await manager.stop_consuming()

    asyncio.run(scenario())


def test_a_confirmation_lost_to_a_move_does_not_hide_a_later_reconnect(fleet) -> None:
    """A tenant that moves before its first subscribe is confirmed: the old connection's confirmation is not awaited."""
    async def scenario() -> None:
        manager = fleet.manager
        await manager.start_consuming()
        try:
            UNCONFIRMED.add(ACME_WAKING)
            manager.hears_tenant("acme")
            await _until(lambda: _subscribe_sent(fleet, ACME_WAKING))
            first = fleet.conns[ACME_WAKING][-1]
            fleet.where["acme"] = ACME_MOVED  # it slept on one host and woke on another
            assert manager.hears_tenant("acme") is False  # not heard yet: asks again, and resolves the new URL
            await _until(lambda: manager.tenants_heard() == ["acme"])
            assert first.closed and fleet.recorder.missed == ["acme"]
            second = fleet.conns[ACME_MOVED][-1]
            second.queue.append(dict(REPEAT))  # a silent reconnect where it is heard now
            await _until(lambda: second.closed)
            assert fleet.recorder.missed == ["acme", "acme"]
        finally:
            await manager.stop_consuming()

    asyncio.run(scenario())


def test_a_row_changed_while_its_read_ran_is_not_kept(monkeypatch) -> None:
    from motet.core.commands.base import CommandContext
    from motet.core.security import vault_cache_observer
    from motet.core.security.vault_client import VaultClient
    from motet.core.security.vault_service import CredentialAccessResponse

    observer = vault_cache_observer.VaultCacheObserver()
    calls: List[int] = []

    def _retrieve(request: Any) -> Any:
        calls.append(1)
        if len(calls) == 1:
            observer.on_events_missed("acme")  # the tenant is dropped while this read runs
        return CredentialAccessResponse(success=True, credential_data={"token": "t"})

    client = VaultClient(vault_service=SimpleNamespace(retrieve_credential=_retrieve))
    monkeypatch.setattr("motet.core.security.vault_client._vault_client", client)
    monkeypatch.setattr(vault_cache_observer, "hears_vault_changes", lambda tenant: True)
    context = CommandContext(task_id="t", conversation_id="", tenant_id="acme", principal_id="alice")
    client.get_credential("zoom_oauth", context)
    assert client._local_cache == {}  # dropped mid-read: not kept
    client.get_credential("zoom_oauth", context)
    client.get_credential("zoom_oauth", context)
    assert len(calls) == 2  # the second read was kept


def test_a_consumer_that_recovers_from_read_errors_drops_every_copy_again(monkeypatch) -> None:
    """Copies kept while reads failed may be stale: one drop at the error, one when reads work again."""
    class _Flaky:
        def __init__(self) -> None:
            self.failures = 1

        async def subscribe(self, *channels: Any) -> None:
            return None

        async def unsubscribe(self, *channels: Any) -> None:
            return None

        async def aclose(self) -> None:
            return None

        async def close(self) -> None:
            return None

        async def get_message(self, ignore_subscribe_messages: bool = False, timeout: Any = 0.0) -> Any:
            if self.failures:
                self.failures -= 1
                raise ConnectionError("reset")
            await asyncio.sleep(0.005)
            return None

    flaky = _Flaky()
    monkeypatch.setattr(eom, "get_pubsub_redis_client", lambda *_a, **_k: SimpleNamespace(pubsub=lambda: flaky))
    monkeypatch.setattr(eom.EventObserverManager, "_resolve_channels",
                        staticmethod(lambda: ["acme:events:channel", "motet:events:channel"]))
    manager = eom.EventObserverManager()
    recorder = _Recorder()
    manager.register_observer(recorder)

    async def scenario() -> None:
        await manager.start_consuming()
        try:
            await _until(lambda: len(recorder.missed) == 2, seconds=5.0)
            assert recorder.missed == [None, None]
        finally:
            await manager.stop_consuming()

    asyncio.run(scenario())


def test_a_silent_gateway_holds_up_no_other_tenant_and_its_tenant_backs_off(fleet, monkeypatch) -> None:
    monkeypatch.setattr(eom, "TENANT_SUBSCRIBE_TIMEOUT_SECONDS", 2.0)

    async def scenario() -> None:
        manager = fleet.manager
        await manager.start_consuming()
        try:
            manager.hears_tenant("initech")
            await _until(lambda: manager.hears_tenant("initech"))
            BLACKHOLED.add(ACME_WAKING)
            manager.hears_tenant("acme")
            await _until(lambda: "acme" in manager._subscribing)  # under way, and never answers
            # Events go on arriving while acme's subscribe hangs.
            started = asyncio.get_running_loop().time()
            fleet.conns[INITECH_WAKING][-1].queue.append(_event("initech"))
            fleet.conns[PLATFORM_URL][-1].queue.append(_event("globex"))
            await _until(lambda: len(fleet.recorder.events) == 2, seconds=0.5)
            assert asyncio.get_running_loop().time() - started < 0.5  # well inside acme's 2 s subscribe timeout
            # acme's subscribe times out: it backs off, is not heard, and asks during the backoff start nothing.
            await _until(lambda: "acme" in manager._tenant_retry, seconds=4.0)
            for _ in range(5):
                assert manager.hears_tenant("acme") is False
                await asyncio.sleep(0.02)
            assert len(fleet.conns[ACME_WAKING]) == 1 and fleet.conns[ACME_WAKING][0].closed
            assert manager.tenants_heard() == ["initech"]
        finally:
            await manager.stop_consuming()

    asyncio.run(scenario())


def test_another_tenants_change_does_not_stop_a_read_from_being_kept(monkeypatch) -> None:
    from motet.core.commands.base import CommandContext
    from motet.core.security import vault_cache_observer
    from motet.core.security.vault_client import VaultClient
    from motet.core.security.vault_service import CredentialAccessResponse

    observer = vault_cache_observer.VaultCacheObserver()
    during: List[Any] = []

    def _retrieve(request: Any) -> Any:
        if during:
            during.pop(0)()
        return CredentialAccessResponse(success=True, credential_data={"token": "t"})

    client = VaultClient(vault_service=SimpleNamespace(retrieve_credential=_retrieve))
    monkeypatch.setattr("motet.core.security.vault_client._vault_client", client)
    monkeypatch.setattr("motet.core.security.vault_client.get_vault_client", lambda config=None: client)
    monkeypatch.setattr(vault_cache_observer, "hears_vault_changes", lambda tenant: True)
    acme = CommandContext(task_id="t", conversation_id="", tenant_id="acme", principal_id="alice")
    changed = Event(event_type="vault.credential_changed", source="vault_service",
                    data={"credential_id": "other_oauth", "tenant_id": "globex"})
    during.append(lambda: observer.on_event(changed))  # globex's row changes while acme's read runs
    client.get_credential("zoom_oauth", acme)
    assert len(client._local_cache) == 1  # kept: another tenant's change
    client.clear_cache()
    during.append(lambda: observer.on_event(Event(event_type="vault.credential_changed", source="vault_service",
                                                  data={"credential_id": "zoom_oauth", "tenant_id": "acme"})))
    client.get_credential("zoom_oauth", acme)
    assert client._local_cache == {}  # its own home changed while it ran: not kept


def test_a_tenant_asked_for_again_before_its_confirmation_is_not_taken_for_a_reconnect(fleet) -> None:
    """Two subscribes in flight give two confirmations, both expected: no drop, no copy lost."""
    async def scenario() -> None:
        manager = fleet.manager
        await manager.start_consuming()
        try:
            # A second ask's subscribe, sent before the first is read.
            manager._expect("acme:events:channel", url=ACME_WAKING)
            manager.hears_tenant("acme")
            await _until(lambda: fleet.conns.get(ACME_WAKING))
            conn = fleet.conns[ACME_WAKING][-1]
            conn.queue.append({"type": "subscribe", "channel": "acme:events:channel", "data": 1})
            await _until(lambda: manager.hears_tenant("acme"))
            await asyncio.sleep(0.05)
            assert fleet.recorder.missed == [] and not conn.closed and manager.hears_tenant("acme")
        finally:
            await manager.stop_consuming()

    asyncio.run(scenario())


def test_a_failed_subscribe_takes_back_its_expected_confirmation(fleet, monkeypatch) -> None:
    """Otherwise the next good subscribe leaves one confirmation expected and hides the next reconnect."""
    monkeypatch.setattr(eom, "TENANT_SUBSCRIBE_RETRY_SECONDS", 0.0)

    async def scenario() -> None:
        manager = fleet.manager
        await manager.start_consuming()
        try:
            REFUSED.add(ACME_WAKING)
            manager.hears_tenant("acme")
            await _until(lambda: "acme" in manager._tenant_retry)
            assert not [key for key in manager._expected if key[1] == "acme:events:channel"]
            REFUSED.clear()
            manager.hears_tenant("acme")
            await _until(lambda: manager.hears_tenant("acme"))
            good = fleet.conns[ACME_WAKING][-1]
            good.queue.append({"type": "subscribe", "channel": "acme:events:channel", "data": 1})  # a silent reconnect
            await _until(lambda: good.closed)
            assert "acme" in fleet.recorder.missed
        finally:
            await manager.stop_consuming()

    asyncio.run(scenario())


def test_a_subscribe_for_a_connection_already_read_is_sent_between_reads(fleet) -> None:
    async def scenario() -> None:
        manager = fleet.manager
        await manager.start_consuming()
        try:
            manager.hears_tenant("acme")
            await _until(lambda: manager.hears_tenant("acme"))
            conn = fleet.conns[ACME_WAKING][-1]
            with manager._tenant_lock:
                manager._tenants_requested.add("acme")  # asked again: its connection is already read
            await _until(lambda: [e for e in fleet.log if e == (ACME_WAKING, "subscribe", ("acme:events:channel",))][1:])
            await asyncio.sleep(0.05)
            assert len(fleet.conns[ACME_WAKING]) == 1 and not conn.closed
            assert fleet.recorder.missed == [] and manager.hears_tenant("acme")
        finally:
            await manager.stop_consuming()

    asyncio.run(scenario())


def test_each_subscribe_and_unsubscribe_is_logged_with_its_host_never_its_login(fleet, monkeypatch) -> None:
    from structlog.testing import capture_logs

    async def scenario() -> None:
        manager = fleet.manager
        await manager.start_consuming()
        try:
            manager.hears_tenant("acme")
            await _until(lambda: manager.hears_tenant("acme"))
            monkeypatch.setattr(eom, "TENANT_IDLE_SECONDS", 0.0)
            manager._next_idle_check = 0.0
            await _until(lambda: fleet.conns[ACME_WAKING][-1].closed)
        finally:
            await manager.stop_consuming()

    with capture_logs() as logs:
        asyncio.run(scenario())
    lines = [(e["event"], e.get("tenant_id"), e.get("host"), e.get("reason")) for e in logs
             if e["event"] in ("event_observer_tenant_subscribed", "event_observer_tenant_unsubscribed")]
    assert lines == [("event_observer_tenant_subscribed", "acme", "gateway:6390", None),
                     ("event_observer_tenant_unsubscribed", "acme", "gateway:6390", "idle")]
    assert not any("pw" in str(e) for e in logs)


def test_a_subscribe_still_connecting_at_shutdown_is_cancelled_and_awaited(fleet) -> None:
    async def scenario() -> None:
        manager = fleet.manager
        await manager.start_consuming()
        BLACKHOLED.add(ACME_WAKING)
        manager.hears_tenant("acme")
        await _until(lambda: "acme" in manager._subscribing)
        task = manager._subscribing["acme"]
        await manager.stop_consuming()
        assert task.done() and fleet.conns[ACME_WAKING][-1].closed  # its half-made connection was closed

    asyncio.run(scenario())
