"""
Motet - Valkey gateway: a seat's two upstreams (unit)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-02

Description:
    The gateway in front of two fake Valkeys (a platform one and a tenant
    one, each a small RESP server that names itself in every reply): a
    tenant seat's keys go to the tenant Valkey and the platform lanes to
    the platform's, replies come back in command order whichever answers
    first, a transaction runs on the plane of its WATCH or of its first
    keyed command and refuses one on the other, MULTI is answered at once
    and keyless commands wait for the plane, a command with keys on both
    planes, a key with no family and a blank seat's tenant key are refused,
    SCRIPT LOAD reaches both Valkeys, search indexes and patterns go to
    their plane, RESET re-authenticates each upstream, a claim that finds
    its tenant is told to reconnect, a subscription to channels on both
    planes reports one count across them, a blank seat reaches only the
    platform, and with one instance a seat has one upstream.

Dependencies:
    - motet.core.valkey_gateway.server: Gateway, GatewayConfig
    - motet.core.valkey_gateway.resp: framing for the fake servers and the client

Usage:
    pytest tests/unit/core/valkey_gateway/test_gateway_planes.py -q
"""

from __future__ import annotations

import asyncio
from typing import Any, Dict, List, Optional, Tuple

import pytest

from motet.core.valkey_gateway import resp
from motet.core.valkey_gateway.rules import Identity
from motet.core.valkey_gateway.server import Gateway, GatewayConfig

pytestmark = pytest.mark.unit

ACME = Identity(seat_id="core_acme0001", tenant_id="acme", role="worker", source="lease")
BLANK = Identity(seat_id="core_blank001", tenant_id="", role="worker", source="lease")


class FakeValkey:
    """A RESP server that answers each command with ``{name}:{COMMAND}`` and keeps what it was sent."""

    def __init__(self, name: str, delay: float = 0.0) -> None:
        self.name, self.delay = name, delay
        self.seen: List[List[bytes]] = []
        self.channels: Dict[bytes, int] = {}
        self.server: Optional[asyncio.base_events.Server] = None

    async def start(self) -> str:
        self.server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        return f"redis://127.0.0.1:{self.server.sockets[0].getsockname()[1]}/1"

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        parser = resp.command_parser()
        subscribed: List[bytes] = []
        while True:
            data = await reader.read(65536)
            if not data:
                break
            parser.feed(data)
            for args in parser.commands():
                self.seen.append(args)
                name = args[0].upper()
                if self.delay:
                    await asyncio.sleep(self.delay)
                if name == b"SELECT":
                    writer.write(resp.simple("OK"))
                elif name in (b"SUBSCRIBE", b"UNSUBSCRIBE", b"PSUBSCRIBE", b"PUNSUBSCRIBE"):
                    kind = name.lower()
                    targets = args[1:] or list(subscribed)
                    for channel in targets:
                        if name in (b"SUBSCRIBE", b"PSUBSCRIBE") and channel not in subscribed:
                            subscribed.append(channel)
                        if name in (b"UNSUBSCRIBE", b"PUNSUBSCRIBE") and channel in subscribed:
                            subscribed.remove(channel)
                        writer.write(resp.array([resp.bulk(kind), resp.bulk(channel), resp.integer(len(subscribed))]))
                else:
                    writer.write(resp.bulk(f"{self.name}:{args[0].decode().upper()}".encode()))
            await writer.drain()
        writer.close()

    def commands(self) -> List[bytes]:
        return [a[0].upper() for a in self.seen if a[0].upper() != b"SELECT"]


class Client:
    """A raw RESP client of the gateway."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.reader, self.writer, self.parser = reader, writer, resp.reply_parser()
        self.replies: List[Any] = []

    async def send(self, *commands: List[bytes]) -> None:
        self.writer.write(b"".join(resp.encode_command(c) for c in commands))
        await self.writer.drain()

    async def read(self, n: int) -> List[Any]:
        while len(self.replies) < n:
            data = await asyncio.wait_for(self.reader.read(65536), 5)
            assert data, "the gateway closed the connection"
            self.parser.feed(data)
            self.replies.extend(resp.parse_value(raw) for raw, _push in self.parser.replies())
        got, self.replies = self.replies[:n], self.replies[n:]
        return got


async def _stack(ident: Identity, *, split: bool = True, platform_delay: float = 0.0
                 ) -> Tuple[Gateway, FakeValkey, FakeValkey, Client]:
    platform, tenant = FakeValkey("platform", platform_delay), FakeValkey("tenant")
    platform_url, tenant_url = await platform.start(), await tenant.start()
    gw = Gateway(GatewayConfig(listen_host="127.0.0.1", listen_port=0, upstream_url=platform_url,
                               test_instance_url=tenant_url if split else "", mode="log"))
    from motet.core.valkey_gateway.commands import CommandTable

    gw.table = CommandTable.recorded()
    gw.auth.authenticate = lambda user, password: ident  # type: ignore[method-assign]
    gw._server = await asyncio.start_server(gw._session, "127.0.0.1", 0)
    reader, writer = await asyncio.open_connection("127.0.0.1", gw.port)
    client = Client(reader, writer)
    await client.send([b"AUTH", ident.seat_id.encode(), b"sl_lease"])
    assert await client.read(1) == [b"OK"]
    return gw, platform, tenant, client


def _text(reply: Any) -> str:
    """A reply as text: the fake servers' bulk strings, or the message of an error reply."""
    return str(reply) if isinstance(reply, Exception) else bytes(reply).decode()


def _run(coro: Any) -> Any:
    return asyncio.run(coro)


def test_a_tenant_seats_keys_reach_its_valkey_and_the_platform_lanes_the_platforms_in_order() -> None:
    async def go() -> None:
        gw, platform, tenant, client = await _stack(ACME, platform_delay=0.05)
        await client.send([b"GET", b"acme:mem:m1"], [b"XADD", b"worker.platform", b"*", b"data", b"x"],
                          [b"SET", b"acme:mem:m2", b"v"], [b"PING"])
        assert await client.read(4) == [b"tenant:GET", b"platform:XADD", b"tenant:SET", b"tenant:PING"]
        assert platform.commands() == [b"XADD"] and tenant.commands() == [b"GET", b"SET", b"PING"]
        await gw.close()
    _run(go())


def test_a_command_with_keys_on_both_planes_is_refused() -> None:
    async def go() -> None:
        gw, platform, tenant, client = await _stack(ACME)
        await client.send([b"DEL", b"acme:mem:m1", b"worker.platform"], [b"GET", b"acme:mem:m1"])
        refused, after = await client.read(2)
        assert _text(refused).startswith("NOPERM")  # forwarded nowhere, even in log mode
        assert after == b"tenant:GET" and platform.commands() == [] and tenant.commands() == [b"GET"]
        await gw.close()
    _run(go())


def test_a_transaction_runs_on_its_first_commands_plane_and_refuses_the_other() -> None:
    async def go() -> None:
        gw, platform, tenant, client = await _stack(ACME)
        await client.send([b"MULTI"], [b"XADD", b"worker.platform", b"*", b"d", b"x"], [b"EXEC"])
        assert await client.read(3) == [b"OK", b"platform:XADD", b"platform:EXEC"]
        await client.send([b"MULTI"], [b"SET", b"acme:mem:m1", b"v"], [b"XADD", b"worker.platform", b"*", b"d", b"x"],
                          [b"EXEC"])
        multi, queued, refused, execabort = await client.read(4)
        assert (multi, queued) == (b"OK", b"tenant:SET")
        assert "another plane" in _text(refused) and "EXECABORT" in _text(execabort)
        assert tenant.commands()[-1] == b"DISCARD" and platform.commands() == [b"MULTI", b"XADD", b"EXEC"]
        await gw.close()
    _run(go())


def test_an_empty_or_refused_transaction_never_reaches_an_upstream() -> None:
    async def go() -> None:
        gw, platform, tenant, client = await _stack(ACME)
        await client.send([b"MULTI"], [b"DISCARD"], [b"GET", b"acme:mem:m1"])
        assert await client.read(3) == [b"OK", b"OK", b"tenant:GET"]
        assert platform.commands() == [] and tenant.commands() == [b"GET"]
        await gw.close()
    _run(go())


def test_a_subscription_on_both_planes_counts_across_them() -> None:
    async def go() -> None:
        gw, platform, tenant, client = await _stack(ACME)
        await client.send([b"SUBSCRIBE", b"acme:events:channel", b"motet:events:channel"])
        confirmations = sorted(await client.read(2), key=lambda c: c[2])
        assert [c[2] for c in confirmations] == [1, 2]
        assert {c[1] for c in confirmations} == {b"acme:events:channel", b"motet:events:channel"}
        await client.send([b"UNSUBSCRIBE"])
        ends = sorted(await client.read(2), key=lambda c: -c[2])
        assert [c[2] for c in ends] == [1, 0]
        await client.send([b"GET", b"acme:mem:m1"])
        assert await client.read(1) == [b"tenant:GET"]  # out of pub/sub mode again
        await gw.close()
    _run(go())


def test_a_blank_seat_and_a_one_instance_stack_have_one_upstream() -> None:
    async def go() -> None:
        for ident, split in ((BLANK, True), (ACME, False)):
            gw, platform, tenant, client = await _stack(ident, split=split)
            await client.send([b"GET", b"worker:registration:core_blank001"], [b"XADD", b"worker.platform", b"*", b"d", b"x"])
            assert await client.read(2) == [b"platform:GET", b"platform:XADD"]
            assert tenant.commands() == []
            await gw.close()
    _run(go())


def test_multi_is_answered_at_once_and_keyless_commands_wait_for_the_plane() -> None:
    async def go() -> None:
        gw, platform, tenant, client = await _stack(ACME)
        await client.send([b"MULTI"])
        assert await client.read(1) == [b"OK"]  # an interactive client gets +OK before it sends anything else
        await client.send([b"PING"])
        assert await client.read(1) == [b"QUEUED"]
        await client.send([b"XADD", b"worker.platform", b"*", b"d", b"x"], [b"EXEC"])
        assert await client.read(2) == [b"platform:XADD", b"platform:EXEC"]
        assert platform.commands() == [b"MULTI", b"PING", b"XADD", b"EXEC"] and tenant.commands() == []
        await client.send([b"MULTI"], [b"PING"], [b"EXEC"])  # only keyless: the seat's own Valkey
        assert await client.read(3) == [b"OK", b"QUEUED", b"tenant:EXEC"]
        assert tenant.commands() == [b"MULTI", b"PING", b"EXEC"]
        await gw.close()
    _run(go())


def test_a_transaction_after_watch_runs_on_the_watched_plane() -> None:
    async def go() -> None:
        gw, platform, tenant, client = await _stack(ACME)
        await client.send([b"WATCH", b"acme:mem:m1"], [b"MULTI"], [b"XADD", b"worker.platform", b"*", b"d", b"x"],
                          [b"EXEC"])
        watched, multi, refused, execabort = await client.read(4)
        assert (watched, multi) == (b"tenant:WATCH", b"OK")
        assert "another plane" in _text(refused) and "EXECABORT" in _text(execabort)
        assert tenant.commands() == [b"WATCH", b"MULTI", b"DISCARD"] and platform.commands() == []
        await client.send([b"WATCH", b"acme:mem:m1"], [b"WATCH", b"worker.platform"], [b"UNWATCH"])
        watched, cross, unwatched = await client.read(3)
        assert watched == b"tenant:WATCH" and "another plane" in _text(cross) and unwatched == b"tenant:UNWATCH"
        await client.send([b"MULTI"], [b"XADD", b"worker.platform", b"*", b"d", b"x"], [b"EXEC"])
        assert await client.read(3) == [b"OK", b"platform:XADD", b"platform:EXEC"]  # UNWATCH freed the plane
        await gw.close()
    _run(go())


def test_script_load_reaches_both_valkeys() -> None:
    async def go() -> None:
        gw, platform, tenant, client = await _stack(ACME)
        await client.send([b"SCRIPT", b"LOAD", b"return 1"], [b"EVALSHA", b"e0e1f9fabfc9d4800c877a703b823ac0578ff8db",
                                                               b"1", b"worker.platform"], [b"FT._LIST"])
        assert await client.read(3) == [b"tenant:SCRIPT", b"platform:EVALSHA", b"tenant:FT._LIST"]
        assert tenant.commands() == [b"SCRIPT", b"FT._LIST"]
        assert platform.commands() == [b"SCRIPT", b"EVALSHA", b"FT._LIST"]
        await gw.close()
    _run(go())


def test_keys_with_no_reachable_valkey_are_refused_in_every_mode() -> None:
    async def go() -> None:
        gw, platform, tenant, client = await _stack(ACME)
        await client.send([b"GET", b"mystery_family:42"], [b"FT.SEARCH", b"artifact_chunks:acme", b"*"])
        refused, search = await client.read(2)
        assert _text(refused).startswith("NOPERM") and search == b"tenant:FT.SEARCH"
        await gw.close()
        gw, platform, tenant, client = await _stack(BLANK)
        await client.send([b"GET", b"acme:mem:m1"], [b"GET", b"worker:registration:core_blank001"])
        refused, row = await client.read(2)
        assert _text(refused).startswith("NOPERM") and row == b"platform:GET"
        assert tenant.commands() == [] and platform.commands() == [b"GET"]  # never written to the platform
        await gw.close()
    _run(go())


def test_patterns_go_to_their_plane() -> None:
    async def go() -> None:
        gw, platform, tenant, client = await _stack(ACME)
        await client.send([b"PSUBSCRIBE", b"acme:events:*"])
        (confirmation,) = await client.read(1)
        assert confirmation == [b"psubscribe", b"acme:events:*", 1]
        assert tenant.commands() == [b"PSUBSCRIBE"] and platform.commands() == []
        await gw.close()
    _run(go())


def test_reset_reaches_each_upstream_and_reauthenticates_it() -> None:
    async def go() -> None:
        gw, platform, tenant, client = await _stack(ACME)
        await client.send([b"XADD", b"worker.platform", b"*", b"d", b"x"], [b"WATCH", b"acme:mem:m1"], [b"RESET"])
        assert await client.read(3) == [b"platform:XADD", b"tenant:WATCH", b"tenant:RESET"]
        assert [a[0].upper() for a in tenant.seen][-2:] == [b"RESET", b"SELECT"]
        assert [a[0].upper() for a in platform.seen][-2:] == [b"RESET", b"SELECT"]
        await client.send([b"MULTI"], [b"XADD", b"worker.platform", b"*", b"d", b"x"], [b"EXEC"])
        assert await client.read(3) == [b"OK", b"platform:XADD", b"platform:EXEC"]  # the WATCH went with it
        await gw.close()
    _run(go())


def test_a_claim_that_finds_its_tenant_is_told_to_reconnect(monkeypatch: pytest.MonkeyPatch) -> None:
    async def go() -> None:
        claim = Identity(seat_id="core_claim001", tenant_id="", role="worker", source="claim")
        gw, platform, tenant, client = await _stack(claim)
        await client.send([b"XADD", b"worker.platform", b"*", b"d", b"x"])
        assert await client.read(1) == [b"platform:XADD"]
        found = Identity(seat_id="core_claim001", tenant_id="acme", role="worker", source="claim")
        gw.auth.authenticate = lambda user, password: found  # type: ignore[method-assign]
        import motet.core.valkey_gateway.server as server

        real = server.time.monotonic
        monkeypatch.setattr(server.time, "monotonic", lambda: real() + 60.0)
        await client.send([b"GET", b"acme:mem:m1"])
        (told,) = await client.read(1)
        assert "reconnect" in _text(told) and tenant.commands() == []
        await gw.close()
    _run(go())


def test_a_tenants_valkey_is_its_own_and_a_test_instance_is_the_tests_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    urls = {"acme": "redis://tenant-a:6379/1", "globex": "redis://tenant-b:6379/1"}
    gw = Gateway(GatewayConfig(upstream_url="redis://platform:6379/1"), url_for_tenant=urls.__getitem__)
    assert gw.split and gw.tenant_upstream("globex").host == "tenant-b" and gw.tenant_upstream("acme").host == "tenant-a"
    assert not gw.same_tenant_valkey("acme", "globex")
    monkeypatch.setenv("MOTET_VALKEY_GATEWAY_UPSTREAM_URL", "redis://valkey:6379/1")
    monkeypatch.setenv("MOTET_TENANT_VALKEY_TEST_INSTANCE", "redis://user:pw@VALKEY/1")
    assert GatewayConfig.from_env().test_instance_url == ""  # the gateway's own upstream: one instance
    monkeypatch.setenv("MOTET_TENANT_VALKEY_TEST_INSTANCE", "redis://valkey-tenant:6379/1")
    assert GatewayConfig.from_env().test_instance_url == "redis://valkey-tenant:6379/1"


def test_the_hosts_handoff_names_each_tenants_valkey(tmp_path, monkeypatch) -> None:
    """The host agent's file names a tenant's Valkey; a tenant without one on this host is refused, never shared
    (but on a test stack, where it is on the test instance)."""
    import json

    from motet.core.valkey_gateway.handoff import HandoffUrls, TenantValkeyAbsent

    (tmp_path / "acme.json").write_text(json.dumps({"host": "10.77.6.2", "port": 6379, "password": "pw-a"}))
    gw = Gateway(GatewayConfig(upstream_url="redis://platform:6379/0", tenant_valkey_dir=str(tmp_path)))
    assert gw.split
    upstream = gw.tenant_upstream("acme")
    assert (upstream.host, upstream.port) == ("10.77.6.2", 6379)
    with pytest.raises(TenantValkeyAbsent):
        gw.tenant_upstream("globex")
    assert not gw.same_tenant_valkey("acme", "globex")  # a foreign key is refused, not a lost connection
    # The file is read again after the cache window: a seat that woke on a new slot is followed.
    urls = HandoffUrls(str(tmp_path))
    assert urls("acme", now=0.0).endswith("@10.77.6.2:6379/0")
    (tmp_path / "acme.json").write_text(json.dumps({"host": "10.77.9.2", "port": 6379, "password": "pw-a"}))
    assert urls("acme", now=0.5).endswith("@10.77.6.2:6379/0") and urls("acme", now=2.0).endswith("@10.77.9.2:6379/0")
    (tmp_path / "acme.json").unlink()
    with pytest.raises(TenantValkeyAbsent):
        urls("acme", now=4.0)
    monkeypatch.setenv("MOTET_VALKEY_GATEWAY_TENANT_VALKEY_DIR", str(tmp_path))
    assert GatewayConfig.from_env().tenant_valkey_dir == str(tmp_path)
    tests = Gateway(GatewayConfig(upstream_url="redis://platform:6379/0", tenant_valkey_dir=str(tmp_path),
                                  test_instance_url="redis://redis-tenant:6379/1"))
    assert tests.tenant_upstream("globex").host == "redis-tenant"
