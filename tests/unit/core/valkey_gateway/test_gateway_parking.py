"""
Motet - Valkey gateway: parked subscriptions (unit)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-03

Description:
    A fleet connection that only listens does not keep its tenant's Valkey
    awake. It is not counted as use, a quiesce parks it (after the Valkey
    has handed over what it already sent) and keeps its client connected,
    and while it is parked the gateway answers its PING and its
    (un)subscribes itself, with a Valkey's counts, and wakes nothing. On
    wake its subscriptions are restored before any other connection's
    command reaches the Valkey, on both protocols, and the client sees no
    second confirmation. A subscribe to a sleeping tenant parks at once. A
    restore that fails, and a Valkey that left this host, end the parked
    client's connection. A seat's subscription, a fleet connection that
    holds more than subscriptions, and every connection with the switch
    off keep the Valkey awake. Listeners that do not answer their park are
    waited for together, and a listener parked by a quiesce that is let go
    is subscribed again at once.

Dependencies:
    - motet.core.valkey_gateway.server / front / parking
    - tests.unit.core.valkey_gateway.test_gateway_front: the stack with a hand-off directory
    - tests.unit.core.valkey_gateway.test_gateway_planes: the raw client

Usage:
    pytest tests/unit/core/valkey_gateway/test_gateway_parking.py -q
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Any, List, Tuple
from urllib.parse import urlsplit

import pytest

from motet.core.valkey_gateway import resp
from motet.core.valkey_gateway.commands import CommandTable
from motet.core.valkey_gateway.parking import Subscriptions, local_reply, pong
from motet.core.valkey_gateway.server import Gateway, GatewayConfig

from .test_gateway_front import Stack, _wakes
from .test_gateway_planes import Client, FakeValkey

pytestmark = pytest.mark.unit

CHANNEL, OTHER = b"acme:events:channel", b"acme:records:changed"


def _run(coro: Any) -> Any:
    return asyncio.run(coro)


class PubSubValkey(FakeValkey):
    """A fake Valkey with pub/sub: confirmations with counts, the subscribed PING, RESP3 pushes and PUBLISH."""

    def __init__(self, name: str) -> None:
        super().__init__(name)
        self.listeners: List[Tuple[asyncio.StreamWriter, List[bytes], List[bool]]] = []

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        parser = resp.command_parser()
        subscribed: List[bytes] = []
        resp3 = [False]
        self.listeners.append((writer, subscribed, resp3))
        while True:
            data = await reader.read(65536)
            if not data:
                break
            parser.feed(data)
            for args in parser.commands():
                self.seen.append(args)
                name = args[0].upper()
                prefix = b">" if resp3[0] else b"*"
                if name == b"HELLO":
                    resp3[0] = args[1:2] == [b"3"]
                    writer.write(resp.simple("OK"))
                elif name in (b"SUBSCRIBE", b"UNSUBSCRIBE"):
                    for channel in args[1:] or list(subscribed):
                        if name == b"SUBSCRIBE" and channel not in subscribed:
                            subscribed.append(channel)
                        if name == b"UNSUBSCRIBE" and channel in subscribed:
                            subscribed.remove(channel)
                        writer.write(prefix + b"3\r\n" + resp.bulk(name.lower()) + resp.bulk(channel)
                                     + resp.integer(len(subscribed)))
                elif name == b"PING" and subscribed and not resp3[0]:
                    writer.write(resp.array([resp.bulk(b"pong"), resp.bulk(args[1] if len(args) > 1 else b"")]))
                elif name == b"PING":
                    writer.write(resp.bulk(args[1]) if len(args) > 1 else resp.simple("PONG"))
                elif name == b"PUBLISH":
                    writer.write(resp.integer(self.publish(args[1], args[2])))
                else:
                    writer.write(resp.bulk(f"{self.name}:{args[0].decode().upper()}".encode()))
            await writer.drain()
        writer.close()

    def publish(self, channel: bytes, data: bytes) -> int:
        heard = 0
        for writer, subscribed, resp3 in self.listeners:
            if channel in subscribed and not writer.is_closing():
                writer.write((b">" if resp3[0] else b"*") + b"3\r\n" + resp.bulk(b"message") + resp.bulk(channel)
                             + resp.bulk(data))
                heard += 1
        return heard


async def _stack(tmp_path: Path, *, asleep: bool = False, park: bool = True) -> Stack:
    platform, tenant = FakeValkey("platform"), PubSubValkey("tenant")
    platform_url, tenant_url = await platform.start(), await tenant.start()
    gw = Gateway(GatewayConfig(listen_host="127.0.0.1", listen_port=0, upstream_url=platform_url,
                               tenant_valkey_dir=str(tmp_path), mode="enforce", wake_timeout_seconds=5.0,
                               park_subscriptions=park))
    gw.table = CommandTable.recorded()
    gw._server = await asyncio.start_server(gw._session, "127.0.0.1", 0)
    stack = Stack(gw, platform, tenant, tmp_path, int(urlsplit(tenant_url).port or 0))
    stack.asleep() if asleep else stack.awake()
    return stack


async def _listener(stack: Stack, *channels: bytes, resp3: bool = False) -> Client:
    client = await stack.client()
    if resp3:
        await client.send([b"HELLO", b"3"])
        await client.read(1)
    await client.send([b"SUBSCRIBE", *(channels or (CHANNEL,))])
    await client.read(len(channels) or 1)
    return client


async def _sleep(stack: Stack) -> Any:
    """Quiesce acme's Valkey and mark it asleep, as the host agent does around a hibernate."""
    answer = await stack.gw.front.quiesce("acme")
    if answer.get("ok"):
        stack.asleep()
        stack.gw.front.resume("acme")
    return answer


def _upstream(stack: Stack, *names: bytes) -> List[List[bytes]]:
    return [args for args in stack.tenant.seen if args[0].upper() in names]


def test_the_subscriptions_count_and_confirm_as_a_valkey_does() -> None:
    subs = Subscriptions()
    assert subs.apply("subscribe", [b"a", b"b"]) == [(b"subscribe", b"a", 1), (b"subscribe", b"b", 2)]
    assert subs.apply("psubscribe", [b"p*"]) == [(b"psubscribe", b"p*", 3)]
    assert subs.apply("ssubscribe", [b"s"]) == [(b"ssubscribe", b"s", 1)]  # shard channels count on their own
    assert subs.apply("subscribe", [b"a"]) == [(b"subscribe", b"a", 3)]  # again: no second entry
    assert subs.commands() == [[b"SUBSCRIBE", b"a", b"b"], [b"PSUBSCRIBE", b"p*"], [b"SSUBSCRIBE", b"s"]]
    assert subs.apply("unsubscribe", [b"zzz"]) == [(b"unsubscribe", b"zzz", 3)]
    assert subs.apply("unsubscribe", []) == [(b"unsubscribe", b"a", 2), (b"unsubscribe", b"b", 1)]
    assert subs.apply("unsubscribe", []) == [(b"unsubscribe", None, 1)]  # nothing left of that family
    assert subs.apply("punsubscribe", [b"p*"]) == [(b"punsubscribe", b"p*", 0)] and subs.total() == 1
    subs.clear()
    assert not subs and subs.commands() == []


def test_the_local_replies_are_the_wire_forms_of_each_protocol() -> None:
    assert local_reply(Subscriptions(), "subscribe", [b"a"], resp3=False) == b"*3\r\n$9\r\nsubscribe\r\n$1\r\na\r\n:1\r\n"
    assert local_reply(Subscriptions(), "subscribe", [b"a"], resp3=True).startswith(b">3\r\n")
    assert local_reply(Subscriptions(), "unsubscribe", [], resp3=False) == b"*3\r\n$11\r\nunsubscribe\r\n$-1\r\n:0\r\n"
    assert pong(None, subscribed=True) == b"*2\r\n$4\r\npong\r\n$0\r\n\r\n"
    assert pong(b"x", subscribed=True) == b"*2\r\n$4\r\npong\r\n$1\r\nx\r\n"
    assert pong(None, subscribed=False) == b"+PONG\r\n" and pong(b"x", subscribed=False) == b"$1\r\nx\r\n"


def test_a_listener_is_not_use_and_a_quiesce_parks_it(tmp_path: Path) -> None:
    async def go() -> None:
        stack = await _stack(tmp_path)
        listener = await _listener(stack)
        front = stack.gw.front
        assert front._in_use() == {} and not front.active  # neither the link nor the SUBSCRIBE counts
        assert await _sleep(stack) == {"ok": True, "detached": 0, "parked": 1}
        (session,) = front.parked["acme"]
        assert session.parked and not session.links and "acme" not in front.linked
        # The Valkey was asked for what it had already sent before the link closed.
        assert _upstream(stack, b"PING")[0][1].startswith(b"motet-park-")
        # The client is still connected and still subscribed, and its health check wakes nothing.
        await listener.send([b"PING"], [b"PING", b"hi"])
        assert await listener.read(2) == [[b"pong", b""], [b"pong", b"hi"]]
        assert _wakes(stack.platform) == 0 and len(_upstream(stack, b"PING")) == 1
        await stack.gw.close()
    _run(go())


def test_a_message_sent_before_the_park_reaches_the_client(tmp_path: Path) -> None:
    async def go() -> None:
        stack = await _stack(tmp_path)
        listener = await _listener(stack)
        stack.tenant.publish(CHANNEL, b"last")  # on the wire when the quiesce begins
        assert (await _sleep(stack))["parked"] == 1
        assert await listener.read(1) == [[b"message", CHANNEL, b"last"]]
        await stack.gw.close()
    _run(go())


def test_a_parked_connections_subscribes_are_answered_here_with_a_valkeys_counts(tmp_path: Path) -> None:
    async def go() -> None:
        stack = await _stack(tmp_path)
        listener = await _listener(stack)
        await _sleep(stack)
        before = list(stack.tenant.seen)
        await listener.send([b"SUBSCRIBE", OTHER], [b"UNSUBSCRIBE", CHANNEL], [b"UNSUBSCRIBE", b"acme:nope"])
        assert await listener.read(3) == [[b"subscribe", OTHER, 2], [b"unsubscribe", CHANNEL, 1],
                                          [b"unsubscribe", b"acme:nope", 1]]
        assert stack.tenant.seen == before and _wakes(stack.platform) == 0
        # Another tenant's channel is refused, parked or not.
        await listener.send([b"SUBSCRIBE", b"globex:events:channel"])
        (refused,) = await listener.read(1)
        assert "NOPERM" in str(refused)
        # Its last subscription gone, nothing is parked: the connection is an ordinary idle one again.
        await listener.send([b"UNSUBSCRIBE"])
        assert await listener.read(1) == [[b"unsubscribe", OTHER, 0]]
        assert "acme" not in stack.gw.front.parked
        await listener.send([b"PING"])
        assert await listener.read(1) == [b"PONG"]
        await stack.gw.close()
    _run(go())


@pytest.mark.parametrize("resp3", [False, True])
def test_a_wake_restores_the_listener_before_a_publish_goes_up(tmp_path: Path, resp3: bool) -> None:
    async def go() -> None:
        stack = await _stack(tmp_path)
        listener = await _listener(stack, CHANNEL, OTHER, resp3=resp3)
        await _sleep(stack)
        await listener.send([b"UNSUBSCRIBE", OTHER])  # while parked: the restore subscribes to what is left
        await listener.read(1)
        publisher = await stack.client()
        await publisher.send([b"PUBLISH", CHANNEL, b"hello"])
        await asyncio.sleep(0.2)
        assert _wakes(stack.platform) == 1 and _upstream(stack, b"PUBLISH") == []
        mark = len(stack.tenant.seen)
        stack.awake()
        assert await publisher.read(1) == [1]  # one subscriber heard it: the restored listener
        after = [args for args in stack.tenant.seen[mark:] if args[0].upper() in (b"SUBSCRIBE", b"PUBLISH")]
        assert after == [[b"SUBSCRIBE", CHANNEL], [b"PUBLISH", CHANNEL, b"hello"]]
        # The message, and no second confirmation of a subscription the client already holds.
        assert await listener.read(1) == [[b"message", CHANNEL, b"hello"]]
        await asyncio.sleep(0.1)
        assert listener.replies == [] and "acme" not in stack.gw.front.parked
        (session,) = stack.gw.front.linked["acme"][:1]
        assert session.link_holds("tenant") == ["subscription"]
        # Restored, it is an ordinary subscribed connection: its next subscribe goes up and counts from there.
        await listener.send([b"SUBSCRIBE", OTHER])
        assert await listener.read(1) == [[b"subscribe", OTHER, 2]]
        assert stack.tenant.seen[-1] == [b"SUBSCRIBE", OTHER]
        await stack.gw.close()
    _run(go())


def test_a_subscribe_to_a_sleeping_tenant_parks_at_once_and_the_sweep_restores_it(tmp_path: Path) -> None:
    async def go() -> None:
        stack = await _stack(tmp_path, asleep=True)
        listener = await stack.client()
        await listener.send([b"SUBSCRIBE", CHANNEL])
        assert await listener.read(1) == [[b"subscribe", CHANNEL, 1]]
        assert stack.tenant.seen == [] and _wakes(stack.platform) == 0 and stack.gw.front.parked["acme"]
        # The Valkey wakes for someone else's reasons with nobody waiting at this gateway: the sweep restores.
        stack.awake()
        stack.gw.front.forget("acme")
        await stack.gw.front.sweep_parked()
        assert _upstream(stack, b"SUBSCRIBE") == [[b"SUBSCRIBE", CHANNEL]]
        stack.tenant.publish(CHANNEL, b"later")
        assert await listener.read(1) == [[b"message", CHANNEL, b"later"]]
        await stack.gw.close()
    _run(go())


def test_a_parked_connections_own_command_wakes_the_valkey_and_keeps_its_subscription(tmp_path: Path) -> None:
    async def go() -> None:
        stack = await _stack(tmp_path)
        listener = await _listener(stack, resp3=True)  # RESP3: commands are allowed beside a subscription
        await _sleep(stack)
        await listener.send([b"GET", b"acme:mem:m1"])
        await asyncio.sleep(0.2)
        assert _wakes(stack.platform) == 1
        mark = len(stack.tenant.seen)
        stack.awake()
        assert await listener.read(1) == [b"tenant:GET"]
        assert [args[0] for args in stack.tenant.seen[mark:] if args[0] in (b"SUBSCRIBE", b"GET")] == [b"SUBSCRIBE", b"GET"]
        await stack.gw.close()
    _run(go())


def test_a_restore_that_fails_ends_the_clients_connection(tmp_path: Path) -> None:
    async def go() -> None:
        stack = await _stack(tmp_path)
        listener = await _listener(stack)
        await _sleep(stack)
        assert stack.tenant.server is not None
        stack.tenant.server.close()  # the hand-off says awake at an address nothing answers
        stack.awake()
        stack.gw.front.forget("acme")
        await stack.gw.front.sweep_parked()
        assert await asyncio.wait_for(listener.reader.read(65536), 2) == b""
        assert "acme" not in stack.gw.front.parked
        await stack.gw.close()
    _run(go())


def test_a_valkey_that_left_this_host_ends_its_parked_clients(tmp_path: Path) -> None:
    async def go() -> None:
        stack = await _stack(tmp_path)
        listener = await _listener(stack)
        await _sleep(stack)
        os.unlink(tmp_path / "acme.json")  # it woke on another host: this gateway's hand-off is gone
        stack.gw.front.forget("acme")
        await stack.gw.front.sweep_parked()
        assert await asyncio.wait_for(listener.reader.read(65536), 2) == b""
        assert "acme" not in stack.gw.front.parked
        await stack.gw.close()
    _run(go())


def test_a_listener_whose_valkey_does_not_answer_the_park_is_closed_not_parked(tmp_path: Path, monkeypatch) -> None:
    from motet.core.valkey_gateway import server

    async def go() -> None:
        stack = await _stack(tmp_path)
        listener = await _listener(stack)
        monkeypatch.setattr(server, "PARK_BARRIER_SECONDS", 0.1)
        (session,) = stack.gw.front.linked["acme"]
        session.links["tenant"][1].write = lambda data: None  # the PING never reaches the Valkey
        assert await stack.gw.front.quiesce("acme") == {"ok": True, "detached": 0, "closed": 1}
        assert await asyncio.wait_for(listener.reader.read(65536), 2) == b""
        await stack.gw.close()
    _run(go())


def test_a_fleet_connection_that_holds_more_than_a_subscription_still_keeps_the_valkey_awake(tmp_path: Path) -> None:
    async def go() -> None:
        stack = await _stack(tmp_path)
        listener = await _listener(stack, resp3=True)
        await listener.send([b"WATCH", b"acme:mem:m1"])
        await listener.read(1)
        stack.gw.front.quiesce_seconds = 0.2
        answer = await stack.gw.front.quiesce("acme")
        assert answer["ok"] is False and "subscription+watch" in answer["error"]
        assert list(stack.gw.front._in_use()) == ["acme"]
        await stack.gw.close()
    _run(go())


def test_with_the_switch_off_a_listener_keeps_the_valkey_awake(tmp_path: Path) -> None:
    async def go() -> None:
        stack = await _stack(tmp_path, park=False)
        listener = await _listener(stack)
        front = stack.gw.front
        assert front._in_use() == {"acme": "held by fleet:acme SUBSCRIBE acme:events:channel"}
        assert front.active == {"acme": "fleet:acme SUBSCRIBE acme:events:channel"}
        front.quiesce_seconds = 0.2
        answer = await front.quiesce("acme")
        assert answer["ok"] is False and "holds subscription" in answer["error"]
        # And a subscribe to a sleeping tenant wakes it, as any command does.
        stack.asleep()
        front.forget("acme")
        late = await stack.client()
        await late.send([b"SUBSCRIBE", CHANNEL])
        await asyncio.sleep(0.2)
        assert _wakes(stack.platform) == 1 and "acme" not in front.parked
        assert not listener.writer.is_closing()
        await stack.gw.close()
    _run(go())


def test_a_seats_subscription_is_never_parkable() -> None:
    from types import SimpleNamespace

    from motet.core.valkey_gateway.rules import FLEET_ROLE, Identity
    from motet.core.valkey_gateway.server import Session

    def _session(role: str) -> Session:
        gateway = SimpleNamespace(config=GatewayConfig(), front=SimpleNamespace())
        session = Session(gateway, None, None)  # type: ignore[arg-type]
        session.ident = Identity(seat_id="s", tenant_id="acme", role=role, source="lease")
        session.sub_counts["tenant"] = 1
        return session

    assert _session(FLEET_ROLE).parkable() and not _session("worker").parkable()


def test_listeners_that_do_not_answer_their_park_are_waited_for_together(tmp_path: Path, monkeypatch) -> None:
    """G404: each park's wait runs at once with the others', so a quiesce is not 1 s longer per listener."""
    from motet.core.valkey_gateway import server

    async def go() -> None:
        stack = await _stack(tmp_path)
        listeners = [await _listener(stack) for _ in range(4)]
        monkeypatch.setattr(server, "PARK_BARRIER_SECONDS", 0.3)
        for session in stack.gw.front.linked["acme"]:
            session.links["tenant"][1].write = lambda data: None  # no PING reaches the Valkey
        started = asyncio.get_running_loop().time()
        assert await stack.gw.front.quiesce("acme") == {"ok": True, "detached": 0, "closed": 4}
        assert asyncio.get_running_loop().time() - started < 0.6
        for listener in listeners:
            assert await asyncio.wait_for(listener.reader.read(65536), 2) == b""
        await stack.gw.close()
    _run(go())


def test_a_listener_parked_by_a_quiesce_that_is_let_go_is_restored(tmp_path: Path, monkeypatch) -> None:
    """G404: a quiesce let go after it parked a listener subscribes it again at once; it hears the next publish."""
    from motet.core.valkey_gateway import server

    async def go() -> None:
        stack = await _stack(tmp_path)
        quick = await _listener(stack, CHANNEL)
        slow_client = await _listener(stack, OTHER)  # kept: a client dropped here would close its connection
        monkeypatch.setattr(server, "PARK_BARRIER_SECONDS", 2.0)
        front = stack.gw.front
        slow = front.linked["acme"][1]  # linked in the order they subscribed
        slow.links["tenant"][1].write = lambda data: None  # its park waits the whole 2 s
        answer = await front._control_request({"op": "quiesce", "tenant": "acme", "limit": 0.3})
        assert answer == {"ok": False, "error": "quiesce did not finish within 0.3 s; let go"}
        assert "acme" not in front.quiescing
        for _ in range(50):
            if len(front.linked.get("acme", ())) == 2:
                break
            await asyncio.sleep(0.02)
        (session,) = [s for s in front.linked["acme"] if s is not slow]
        assert not session.parked and "tenant" in session.links and not slow.closed and not slow_client.replies
        assert stack.tenant.publish(CHANNEL, b"hello") == 1
        assert await quick.read(1) == [[b"message", CHANNEL, b"hello"]]
        await stack.gw.close()
    _run(go())
