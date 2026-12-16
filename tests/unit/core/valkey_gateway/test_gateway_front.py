"""
Motet - Valkey gateway: the front of sleeping tenant Valkeys (unit)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-03

Description:
    The hand-off's asleep state keeps the password, so a fleet login works
    while a Valkey sleeps. A command for a sleeping tenant waits, the front
    asks the platform to wake it (once per burst), and the command goes up
    when the hand-off says awake; a sweep's login (``fleet-nowake``) is
    answered ``ASLEEP`` and keeps its connection; a wake that takes too long
    is an error reply. ``SCRIPT LOAD`` for a sleeping tenant is answered
    with the SHA and wakes nothing. A quiesce detaches idle tenant links
    (the client stays connected, and its next command waits), refuses
    while a waking connection holds a WATCH or waits on a reply and
    names it, and when forced closes that connection instead. A sweep's
    reply in flight is waited for; a sweep still holding the link after the
    wait is closed, never a reason to stay awake; a connection whose client
    is gone holds nothing. Commands from waking logins
    keep the tenant's activity key alive, with what used it as its value; a
    sweep's do not, nor does a sweep's reply in flight or a closed
    connection's. The agent's control socket answers one JSON line.
    A link still opening when a quiesce begins is not used, a command sent
    while a quiesce detaches waits for the wake, and a link taken away
    while it owes a reply closes its client. A quiesce that cannot answer
    within its limit, or whose asker hung up, is let go, and a detach lets
    its caller's cancel through.

Dependencies:
    - motet.core.valkey_gateway.server / front / handoff
    - tests.unit.core.valkey_gateway.test_gateway_planes: the fake Valkeys and the raw client

Usage:
    pytest tests/unit/core/valkey_gateway/test_gateway_front.py -q
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest

from motet.core.valkey_gateway.commands import CommandTable
from motet.core.valkey_gateway.front import WAKES_KEY, activity_key
from motet.core.valkey_gateway.handoff import (
    ASLEEP, HandoffUrls, TenantValkeyAsleep, write_asleep, write_handoff,
)
from motet.core.valkey_gateway.server import Gateway, GatewayConfig

from .test_gateway_planes import Client, FakeValkey, _text

pytestmark = pytest.mark.unit


def _run(coro: Any) -> Any:
    return asyncio.run(coro)


def test_an_asleep_handoff_keeps_the_password_and_holds_no_address(tmp_path: Path) -> None:
    write_asleep(str(tmp_path), "acme", password="pw-acme")
    urls = HandoffUrls(str(tmp_path))
    entry = urls.entry("acme")
    assert (entry.state, entry.url, entry.password) == (ASLEEP, "", "pw-acme")
    with pytest.raises(TenantValkeyAsleep):
        urls("acme")
    assert urls.entry("globex").state == "absent"


class Stack:
    def __init__(self, gw: Gateway, platform: FakeValkey, tenant: FakeValkey, directory: Path, tenant_port: int):
        self.gw, self.platform, self.tenant, self.dir, self.tenant_port = gw, platform, tenant, directory, tenant_port

    def awake(self) -> None:
        write_handoff(str(self.dir), "acme", host="127.0.0.1", port=self.tenant_port, password="pw-acme")

    def asleep(self) -> None:
        write_asleep(str(self.dir), "acme", password="pw-acme")

    async def client(self, user: bytes = b"fleet:acme") -> Client:
        reader, writer = await asyncio.open_connection("127.0.0.1", self.gw.port)
        client = Client(reader, writer)
        await client.send([b"AUTH", user, b"pw-acme"])
        assert await client.read(1) == [b"OK"]
        return client


async def _stack(tmp_path: Path, *, asleep: bool) -> Stack:
    platform, tenant = FakeValkey("platform"), FakeValkey("tenant")
    platform_url, tenant_url = await platform.start(), await tenant.start()
    gw = Gateway(GatewayConfig(listen_host="127.0.0.1", listen_port=0, upstream_url=platform_url,
                               tenant_valkey_dir=str(tmp_path), mode="enforce", wake_timeout_seconds=5.0))
    gw.table = CommandTable.recorded()
    gw._server = await asyncio.start_server(gw._session, "127.0.0.1", 0)
    stack = Stack(gw, platform, tenant, tmp_path, int(urlsplit(tenant_url).port or 0))
    stack.asleep() if asleep else stack.awake()
    return stack


def _wakes(platform: FakeValkey) -> int:
    return sum(1 for args in platform.seen if args[:3] == [b"LPUSH", WAKES_KEY.encode(), b"acme"])


def test_a_command_for_a_sleeping_tenant_waits_for_its_wake(tmp_path: Path) -> None:
    async def go() -> None:
        stack = await _stack(tmp_path, asleep=True)
        client = await stack.client()
        await client.send([b"GET", b"acme:mem:m1"], [b"SET", b"acme:mem:m2", b"v"])
        await asyncio.sleep(0.3)
        assert stack.tenant.seen == [] and client.replies == []
        assert _wakes(stack.platform) == 1  # once per burst, not per command
        stack.awake()
        assert await client.read(2) == [b"tenant:GET", b"tenant:SET"]
        await stack.gw.close()
    _run(go())


def test_a_sweep_is_told_its_tenant_sleeps_and_a_slow_wake_is_an_error(tmp_path: Path) -> None:
    async def go() -> None:
        stack = await _stack(tmp_path, asleep=True)
        sweep = await stack.client(b"fleet-nowake:acme")
        await sweep.send([b"GET", b"acme:mem:m1"], [b"SCRIPT", b"LOAD", b"return 1"])
        asleep, sha = await sweep.read(2)
        assert _text(asleep).startswith("ASLEEP") and sha == hashlib.sha1(b"return 1").hexdigest().encode()
        assert _wakes(stack.platform) == 0 and stack.tenant.seen == []
        stack.gw.front.wake_timeout = 0.3
        client = await stack.client()
        await client.send([b"GET", b"acme:mem:m1"])
        (late,) = await client.read(1)
        assert "did not wake" in _text(late)
        stack.awake()
        await client.send([b"GET", b"acme:mem:m1"])  # the connection stayed
        assert await client.read(1) == [b"tenant:GET"]
        await stack.gw.close()
    _run(go())


def test_a_quiesce_detaches_idle_links_and_refuses_while_one_is_in_use(tmp_path: Path) -> None:
    async def go() -> None:
        stack = await _stack(tmp_path, asleep=False)
        client = await stack.client()
        await client.send([b"GET", b"acme:mem:m1"])
        assert await client.read(1) == [b"tenant:GET"]
        assert await stack.gw.front.quiesce("acme") == {"ok": True, "detached": 1}
        # Held while it hibernates; asleep, it is woken; awake, the command goes up.
        await client.send([b"GET", b"acme:mem:m1"])
        await asyncio.sleep(0.2)
        assert client.replies == [] and _wakes(stack.platform) == 0
        stack.asleep()
        stack.gw.front.resume("acme")
        await asyncio.sleep(0.2)
        assert _wakes(stack.platform) == 1
        stack.awake()
        assert await client.read(1) == [b"tenant:GET"]
        # A connection that holds a WATCH beside its subscription is in use (one that only listens is parked:
        # test_gateway_parking).
        listener = await stack.client()
        await listener.send([b"WATCH", b"acme:mem:m1"])
        await listener.read(1)
        stack.gw.front.quiesce_seconds = 0.2
        answer = await stack.gw.front.quiesce("acme")
        assert answer["ok"] is False and "busy" in answer["error"] and "acme" not in stack.gw.front.quiescing
        # Forced (a step-up): the holding client's connection is closed; it reconnects and waits.
        assert await stack.gw.front.quiesce("acme", force=True) == {"ok": True, "detached": 1, "closed": 1}
        assert await asyncio.wait_for(listener.reader.read(65536), 2) == b""
        await stack.gw.close()
    _run(go())


def test_a_connection_made_just_after_a_park_reads_the_hand_off_not_the_cache(tmp_path: Path) -> None:
    """The park rewrote the hand-off within the cache window: a new connection is held (or told), never sent on."""
    async def go() -> None:
        stack = await _stack(tmp_path, asleep=False)
        first = await stack.client()
        await first.send([b"GET", b"acme:mem:m1"])
        assert await first.read(1) == [b"tenant:GET"]  # the hand-off says awake, and is cached
        assert await stack.gw.front.quiesce("acme") == {"ok": True, "detached": 1}
        stack.asleep()  # the park: the Valkey stops, its hand-off says asleep
        stack.gw.front.resume("acme")  # the control socket's "asleep"

        sweep = await stack.client(b"fleet-nowake:acme")
        await sweep.send([b"GET", b"acme:mem:m1"])
        (answer,) = await sweep.read(1)
        assert _text(answer).startswith("ASLEEP")
        assert stack.tenant.seen.count([b"GET", b"acme:mem:m1"]) == 1
        await stack.gw.close()
    _run(go())


def test_a_tenant_link_that_fails_on_a_cached_address_reads_the_hand_off_again(tmp_path: Path) -> None:
    """The cached hand-off names a Valkey that has gone (moved, removed): one fresh read, and the command is served."""
    async def go() -> None:
        stack = await _stack(tmp_path, asleep=False)
        write_handoff(str(stack.dir), "acme", host="127.0.0.1", port=1, password="pw-acme")  # nothing listens
        stack.gw.front.handoff.entry("acme", fresh=True)  # cached
        stack.awake()  # the file now names the live Valkey
        client = await stack.client()
        await client.send([b"GET", b"acme:mem:m1"])
        assert await client.read(1) == [b"tenant:GET"]
        await stack.gw.close()
    _run(go())


def test_waking_logins_keep_the_activity_key_alive_and_sweeps_do_not(tmp_path: Path) -> None:
    async def go() -> None:
        stack = await _stack(tmp_path, asleep=False)
        sweep = await stack.client(b"fleet-nowake:acme")
        await sweep.send([b"GET", b"acme:mem:m1"])
        await sweep.read(1)
        await stack.gw.front.flush()
        assert not any(a[0] == b"SET" for a in stack.platform.seen)
        client = await stack.client()
        await client.send([b"GET", b"acme:mem:m1"])
        await client.read(1)
        await stack.gw.front.flush()
        (written,) = [a for a in stack.platform.seen if a[0] == b"SET"]
        assert written[1] == activity_key("acme").encode() and written[3:] == [b"EX", b"300"]
        await stack.gw.close()
    _run(go())


def test_the_control_socket_answers_one_json_line(tmp_path: Path) -> None:
    async def go() -> None:
        stack = await _stack(tmp_path, asleep=False)
        path = f"/tmp/gwctl-{os.getpid()}.sock"
        await stack.gw.front.serve_control(path)
        try:
            reader, writer = await asyncio.open_unix_connection(path)
            writer.write(json.dumps({"op": "quiesce", "tenant": "acme"}).encode() + b"\n")
            assert json.loads(await reader.readline()) == {"ok": True, "detached": 0}
            assert "acme" in stack.gw.front.quiescing
            reader, writer = await asyncio.open_unix_connection(path)
            writer.write(json.dumps({"op": "resume", "tenant": "acme"}).encode() + b"\n")
            assert json.loads(await reader.readline()) == {"ok": True} and not stack.gw.front.quiescing
            assert oct(os.stat(path).st_mode & 0o777) == "0o600"
        finally:
            await stack.gw.close()
            if os.path.exists(path):  # the listener removes its own socket file where asyncio does that
                os.unlink(path)
    _run(go())


def test_close_ends_connected_sessions_and_bounds_its_wait_for_a_listener(tmp_path: Path, monkeypatch) -> None:
    from motet.core.valkey_gateway import front as front_mod

    async def go() -> None:
        stack = await _stack(tmp_path, asleep=False)
        client = await stack.client()
        await client.send([b"GET", b"acme:mem:m1"])
        await client.read(1)
        assert stack.gw.sessions
        # A connected session does not keep close from ending: it is closed before the listener is awaited.
        await asyncio.wait_for(stack.gw.close(), 1)
        assert not stack.gw.sessions

        # A listener that never reports closed is dropped at the limit.
        monkeypatch.setattr(front_mod, "SERVER_CLOSE_WAIT_S", 0.05)
        aborted = []

        class _Stuck:
            async def wait_closed(self) -> None:
                await asyncio.Event().wait()

            def abort_clients(self) -> None:
                aborted.append(True)

        await asyncio.wait_for(front_mod.wait_server_closed(_Stuck(), "sessions"), 1)
        assert aborted == [True]
    _run(go())


def test_a_sweep_waiting_on_a_reply_keeps_no_valkey_in_use() -> None:
    """Only a waking connection's reply in flight counts; the key's value says what used the tenant."""
    from types import SimpleNamespace

    from motet.core.valkey_gateway.front import TenantFront
    from motet.core.valkey_gateway.server import TENANT_LINK

    def _session(tenant: str, wakes: bool, why: str, closed: bool = False) -> Any:
        return SimpleNamespace(links={TENANT_LINK: object()}, _link_tenant=lambda: tenant, _wakes=lambda: wakes,
                               link_busy=lambda link: True, parkable=lambda: False, _why=why, closed=closed)

    front = TenantFront(SimpleNamespace(), None)  # type: ignore[arg-type]
    for session in (_session("acme", False, "fleet-nowake:acme SMEMBERS acme:worker:ready"),
                    _session("globex", True, "fleet:globex BLPOP globex:cmd:wake:1"),
                    _session("initech", True, "core_1 BLPOP initech:x", closed=True)):
        front.link_opened(session)
    assert front._in_use() == {"globex": "held by fleet:globex BLPOP globex:cmd:wake:1"}


def test_an_idle_fleet_connections_ping_wakes_nothing(tmp_path: Path) -> None:
    async def go() -> None:
        stack = await _stack(tmp_path, asleep=True)
        client = await stack.client()
        await client.send([b"PING"])
        assert await client.read(1) == [b"PONG"]
        assert stack.tenant.seen == [] and _wakes(stack.platform) == 0 and not stack.gw.front.active
        await stack.gw.close()
    _run(go())


def test_a_ping_on_an_open_tenant_link_is_not_use(tmp_path: Path) -> None:
    async def go() -> None:
        stack = await _stack(tmp_path, asleep=False)
        client = await stack.client()
        await client.send([b"GET", b"acme:mem:m1"])
        await client.read(1)
        stack.gw.front.active.clear()
        await client.send([b"PING"])
        assert await client.read(1) == [b"tenant:PING"] and not stack.gw.front.active
        await stack.gw.close()
    _run(go())


def test_a_sweep_still_holding_its_tenant_after_the_wait_is_closed_and_the_tenant_sleeps(tmp_path: Path) -> None:
    """A sweep's subscription, blocking read, MULTI or WATCH never keeps a Valkey awake: it is cut, not busy."""
    from structlog.testing import capture_logs

    async def go() -> None:
        stack = await _stack(tmp_path, asleep=False)
        client = await stack.client()
        await client.send([b"GET", b"acme:mem:m1"])
        assert await client.read(1) == [b"tenant:GET"]
        sweep = await stack.client(b"fleet-nowake:acme")
        await sweep.send([b"SUBSCRIBE", b"acme:events:channel"])
        await sweep.read(1)
        stack.gw.front.quiesce_seconds = 0.2
        with capture_logs() as logs:
            assert await stack.gw.front.quiesce("acme") == {"ok": True, "detached": 1, "closed": 1}
        assert await asyncio.wait_for(sweep.reader.read(65536), 2) == b""
        (line,) = [e for e in logs if e["event"] == "valkey_gateway_quiesced_sweeps_closed"]
        (holder,) = line["holders"]
        assert (holder["seat_id"], holder["source"], holder["holds"]) == (
            "fleet-nowake:acme", "fleet_nowake", ["subscription"])
        assert holder["last"] == "SUBSCRIBE acme:events:channel"
        await stack.gw.close()
    _run(go())


def test_a_sweeps_reply_in_flight_is_waited_for_before_the_links_detach(tmp_path: Path) -> None:
    """A sweep's write in flight finishes and is answered: only what still holds after the wait is cut."""
    async def go() -> None:
        stack = await _stack(tmp_path, asleep=False)
        sweep = await stack.client(b"fleet-nowake:acme")
        await sweep.send([b"GET", b"acme:mem:m1"])
        assert await sweep.read(1) == [b"tenant:GET"]
        stack.tenant.delay = 0.3
        await sweep.send([b"SET", b"acme:mem:m2", b"v"])
        await asyncio.sleep(0.05)
        stack.gw.front.quiesce_seconds = 2.0
        assert await stack.gw.front.quiesce("acme") == {"ok": True, "detached": 1}
        assert await sweep.read(1) == [b"tenant:SET"]
        assert [b"SET", b"acme:mem:m2", b"v"] in stack.tenant.seen
        await stack.gw.close()
    _run(go())


def test_a_waking_connection_waiting_on_a_reply_keeps_its_tenant_awake_and_is_named(tmp_path: Path) -> None:
    """The guarantee holds: a waking login's reply in flight makes the quiesce busy, and the answer names it."""
    from structlog.testing import capture_logs

    async def go() -> None:
        stack = await _stack(tmp_path, asleep=False)
        client = await stack.client()
        await client.send([b"GET", b"acme:mem:m1"])
        assert await client.read(1) == [b"tenant:GET"]
        stack.tenant.delay = 1.0
        await client.send([b"SET", b"acme:mem:m2", b"v"])
        await asyncio.sleep(0.05)
        stack.gw.front.quiesce_seconds = 0.2
        with capture_logs() as logs:
            answer = await stack.gw.front.quiesce("acme")
        assert answer == {"ok": False, "error": "busy: 1 connection(s) in use: fleet:acme (fleet) holds reply; "
                                                 "last SET acme:mem:m2"}
        assert "acme" not in stack.gw.front.quiescing
        (line,) = [e for e in logs if e["event"] == "valkey_gateway_quiesce_busy"]
        assert line["busy"] == 1 and line["holders"][0]["why"] == "fleet:acme GET acme:mem:m1"
        assert await client.read(1) == [b"tenant:SET"]  # the write finished on an awake Valkey
        await stack.gw.close()
    _run(go())


def test_a_connection_whose_client_is_gone_never_keeps_its_tenant_awake() -> None:
    """A revoked seat's session that has not ended yet (its client stopped reading) is detached, not busy."""
    from types import SimpleNamespace

    from motet.core.valkey_gateway.front import TenantFront
    from motet.core.valkey_gateway.server import TENANT_LINK

    detached = []

    async def _reap(_pump: Any) -> None:
        return None

    zombie = SimpleNamespace(links={TENANT_LINK: object()}, _link_tenant=lambda: "acme", _wakes=lambda: True,
                             link_busy=lambda link: True, parkable=lambda: False, closed=True,
                             unlink=detached.append, reap=_reap)
    front = TenantFront(SimpleNamespace(), None)  # type: ignore[arg-type]
    front.link_opened(zombie)
    front.quiesce_seconds = 0.1
    assert _run(front.quiesce("acme")) == {"ok": True, "detached": 1}
    assert detached == [TENANT_LINK] and front._in_use() == {}


def test_a_link_still_opening_when_a_quiesce_begins_is_not_used(tmp_path: Path) -> None:
    """G403: the quiesce never saw a link that was opening; its command waits for the wake instead of going up."""
    async def go() -> None:
        stack = await _stack(tmp_path, asleep=False)
        client = await stack.client()
        stack.tenant.delay = 0.3  # the new link's SELECT: the quiesce begins while the link opens
        await client.send([b"GET", b"acme:mem:m1"])
        await asyncio.sleep(0.1)
        assert await stack.gw.front.quiesce("acme") == {"ok": True, "detached": 0}
        stack.tenant.delay = 0.0
        await asyncio.sleep(0.4)
        assert [args for args in stack.tenant.seen if args[0] == b"GET"] == [] and client.replies == []
        stack.asleep()
        stack.gw.front.resume("acme")
        await asyncio.sleep(0.2)
        assert _wakes(stack.platform) == 1
        stack.awake()
        assert await client.read(1) == [b"tenant:GET"]
        await stack.gw.close()
    _run(go())


def test_a_command_sent_while_a_quiesce_detaches_waits_for_the_wake(tmp_path: Path) -> None:
    """G403: every idle link is taken away before the quiesce awaits anything, so none is caught mid-command."""
    from motet.core.valkey_gateway.rules import FLEET_NOWAKE_SOURCE

    async def go() -> None:
        stack = await _stack(tmp_path, asleep=False)
        sweep = await stack.client(b"fleet-nowake:acme")
        client = await stack.client()
        await sweep.send([b"GET", b"acme:mem:m1"])
        await client.send([b"GET", b"acme:mem:m1"])
        assert await sweep.read(1) == [b"tenant:GET"] and await client.read(1) == [b"tenant:GET"]
        (first,) = [s for s in stack.gw.front.linked["acme"] if s.ident.source == FLEET_NOWAKE_SOURCE]
        reap = first.reap

        async def slow_reap(pump: Any) -> None:
            # While the quiesce waits on the first link, the other client sends a command.
            await client.send([b"SET", b"acme:mem:m2", b"v"])
            await asyncio.sleep(0.2)
            await reap(pump)

        first.reap = slow_reap
        assert await stack.gw.front.quiesce("acme") == {"ok": True, "detached": 2}
        await asyncio.sleep(0.1)
        assert [b"SET", b"acme:mem:m2", b"v"] not in stack.tenant.seen and client.replies == []
        stack.asleep()
        stack.gw.front.resume("acme")
        await asyncio.sleep(0.2)
        stack.awake()
        assert await client.read(1) == [b"tenant:SET"]
        await stack.gw.close()
    _run(go())


def test_a_link_detached_while_it_owes_a_reply_closes_its_client(tmp_path: Path) -> None:
    """G403: a reply that can no longer come never leaves its client waiting: the client reconnects."""
    async def go() -> None:
        stack = await _stack(tmp_path, asleep=False)
        client = await stack.client()
        await client.send([b"GET", b"acme:mem:m1"])
        assert await client.read(1) == [b"tenant:GET"]
        stack.tenant.delay = 1.0
        await client.send([b"SET", b"acme:mem:m2", b"v"])
        await asyncio.sleep(0.05)
        (session,) = stack.gw.front.linked["acme"]
        await session.detach_link("tenant")
        assert await asyncio.wait_for(client.reader.read(65536), 2) == b""
        await stack.gw.close()
    _run(go())


def test_a_quiesce_that_cannot_answer_within_its_limit_is_let_go(tmp_path: Path) -> None:
    """G404: the answer comes inside the host agent's wait, and the tenant is not left held."""
    async def go() -> None:
        stack = await _stack(tmp_path, asleep=False)
        client = await stack.client()
        await client.send([b"GET", b"acme:mem:m1"])
        assert await client.read(1) == [b"tenant:GET"]
        stack.tenant.delay = 1.0
        await client.send([b"SET", b"acme:mem:m2", b"v"])
        await asyncio.sleep(0.05)
        front = stack.gw.front
        front.quiesce_seconds = 5.0
        started = asyncio.get_running_loop().time()
        answer = await front._control_request({"op": "quiesce", "tenant": "acme", "limit": 0.3})
        assert asyncio.get_running_loop().time() - started < 0.6
        assert answer == {"ok": False, "error": "quiesce did not finish within 0.3 s; let go"}
        assert "acme" not in front.quiescing and not front._quiesces
        stack.tenant.delay = 0.0
        assert await client.read(1) == [b"tenant:SET"]
        await client.send([b"GET", b"acme:mem:m3"])  # not held: it goes up at once
        assert await client.read(1) == [b"tenant:GET"]
        await stack.gw.close()
    _run(go())


def test_a_quiesce_whose_asker_hung_up_is_let_go(tmp_path: Path) -> None:
    """G404: the host agent stopped waiting and will not hibernate; the quiesce it asked for holds nobody."""
    from structlog.testing import capture_logs

    async def go() -> None:
        stack = await _stack(tmp_path, asleep=False)
        client = await stack.client()
        await client.send([b"GET", b"acme:mem:m1"])
        assert await client.read(1) == [b"tenant:GET"]
        stack.tenant.delay = 1.0
        await client.send([b"SET", b"acme:mem:m2", b"v"])
        await asyncio.sleep(0.05)
        front = stack.gw.front
        front.quiesce_seconds = 5.0
        import shutil
        import tempfile

        directory = tempfile.mkdtemp(prefix="gwf", dir="/tmp")  # a Unix socket's path is short
        path = f"{directory}/control.sock"
        await front.serve_control(path)
        with capture_logs() as logs:
            reader, writer = await asyncio.open_unix_connection(path)
            writer.write(json.dumps({"op": "quiesce", "tenant": "acme"}).encode() + b"\n")
            await writer.drain()
            await asyncio.sleep(0.2)
            assert "acme" in front.quiescing
            writer.close()
            for _ in range(50):
                if "acme" not in front.quiescing:
                    break
                await asyncio.sleep(0.02)
        assert "acme" not in front.quiescing
        assert [e for e in logs if e["event"] == "valkey_gateway_control_asker_gone"]
        assert await reader.read() == b""
        await stack.gw.close()
        shutil.rmtree(directory, ignore_errors=True)
    _run(go())


def test_a_detach_does_not_swallow_its_callers_cancel(tmp_path: Path) -> None:
    """A quiesce cancelled while it waits for a pump to end stops there: its let-go runs."""
    async def go() -> None:
        stack = await _stack(tmp_path, asleep=False)
        client = await stack.client()
        await client.send([b"GET", b"acme:mem:m1"])
        assert await client.read(1) == [b"tenant:GET"]
        (session,) = stack.gw.front.linked["acme"]

        async def stubborn() -> None:
            try:
                await asyncio.sleep(3600)
            except asyncio.CancelledError:
                await asyncio.sleep(1.0)
                raise

        real = session.pumps["tenant"]
        session._detached.add(real)
        real.cancel()
        session.pumps["tenant"] = asyncio.ensure_future(stubborn())
        await asyncio.sleep(0)
        detaching = asyncio.ensure_future(session.detach_link("tenant"))
        await asyncio.sleep(0.05)
        detaching.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(detaching, 0.5)
        await stack.gw.close()
    _run(go())
