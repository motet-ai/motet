"""
Motet - Valkey gateway: platform processes logged in for one tenant (unit)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-15

Description:
    A fleet login (``fleet:<T>`` and tenant ``T``'s Valkey password) is
    checked against the password the gateway reaches that Valkey with; a
    wrong password, a tenant with no Valkey here, the platform tenant and a
    gateway with no tenant Valkeys are refused. A fleet connection reaches
    its tenant's Valkey only: its keys and keyless commands go there, a
    platform key is refused in every mode, SCRIPT LOAD goes to that Valkey
    alone, an XADD to a worker stream goes up as sent (no stamp, and one
    that carries a stamp is not refused), any script runs, and the server's
    own controls are refused. The gateway also listens on its fleet address
    when one is set.

Dependencies:
    - motet.core.valkey_gateway.server / auth / rules
    - tests.unit.core.valkey_gateway.test_gateway_planes: the fake Valkeys and the raw client

Usage:
    pytest tests/unit/core/valkey_gateway/test_gateway_fleet.py -q
"""

from __future__ import annotations

import asyncio
from typing import Any, Tuple

import pytest

from motet.core.distributed.dispatch_stamp import STAMP_FIELD
from motet.core.valkey_gateway.auth import Authenticator
from motet.core.valkey_gateway.commands import CommandTable
from motet.core.valkey_gateway.rules import FLEET_ROLE, Identity
from motet.core.valkey_gateway.server import Gateway, GatewayConfig

from .test_gateway_planes import Client, FakeValkey, _text

pytestmark = pytest.mark.unit


def _run(coro: Any) -> Any:
    return asyncio.run(coro)


def test_a_fleet_login_is_checked_against_the_tenants_valkey_password() -> None:
    passwords = {"acme": "pw-acme"}
    auth = Authenticator("enforce", tenant_password=lambda tenant_id: passwords.get(tenant_id, ""))
    ident = auth.authenticate("fleet:acme", "pw-acme")
    assert ident == Identity(seat_id="fleet:acme", tenant_id="acme", role=FLEET_ROLE, source="fleet")
    assert auth.still_valid(ident, "pw-acme")
    assert auth.authenticate("fleet:acme", "pw-globex") is None
    assert auth.authenticate("fleet:globex", "") is None  # no Valkey of globex's here
    assert auth.authenticate("fleet:", "pw-acme") is None
    passwords["platform"] = "pw-platform"
    assert auth.authenticate("fleet:platform", "pw-platform") is None
    # The Valkey left this host: its open fleet connections are closed at the next check.
    del passwords["acme"]
    assert not auth.still_valid(ident, "pw-acme")
    # A gateway with no tenant Valkeys of its own refuses every fleet login.
    assert Authenticator("log").authenticate("fleet:acme", "pw-acme") is None


async def _fleet_stack(mode: str = "log") -> Tuple[Gateway, FakeValkey, FakeValkey, Client]:
    platform, tenant = FakeValkey("platform"), FakeValkey("tenant")
    platform_url, tenant_url = await platform.start(), await tenant.start()
    tenant_url = tenant_url.replace("redis://", "redis://:pw-acme@")
    gw = Gateway(GatewayConfig(listen_host="127.0.0.1", listen_port=0, upstream_url=platform_url,
                               test_instance_url=tenant_url, mode=mode))
    gw.table = CommandTable.recorded()
    gw._server = await asyncio.start_server(gw._session, "127.0.0.1", 0)
    reader, writer = await asyncio.open_connection("127.0.0.1", gw.port)
    client = Client(reader, writer)
    await client.send([b"AUTH", b"fleet:acme", b"pw-acme"])
    assert await client.read(1) == [b"OK"]
    return gw, platform, tenant, client


def test_a_fleet_connection_reaches_its_tenants_valkey_only() -> None:
    async def go() -> None:
        gw, platform, tenant, client = await _fleet_stack()
        await client.send([b"GET", b"acme:mem:m1"], [b"PING"], [b"GET", b"worker:registration:core_x"],
                          [b"SCRIPT", b"LOAD", b"return 1"], [b"GET", b"globex:mem:m1"])
        own, ping, platform_key, script, other = await client.read(5)
        assert (own, ping, script) == (b"tenant:GET", b"tenant:PING", b"tenant:SCRIPT")
        assert _text(platform_key) == "NOPERM get: a platform key on a tenant's fleet connection"
        # Another tenant's key, though the two share this Valkey: a fleet connection is its tenant's alone.
        assert _text(other).startswith("NOPERM")
        assert platform.seen == [] and tenant.commands() == [b"AUTH", b"GET", b"PING", b"SCRIPT"]
        await gw.close()
    _run(go())


def test_a_fleet_dispatch_goes_up_as_sent_and_its_scripts_run() -> None:
    async def go() -> None:
        gw, platform, tenant, client = await _fleet_stack(mode="enforce")
        await client.send([b"XADD", b"acme:worker.core_ab12cd34", b"*", b"data", b"x"],
                          [b"XADD", b"acme:worker.core_ab12cd34", b"*", b"data", b"y", STAMP_FIELD, b"{}"],
                          [b"EVAL", b"return redis.call('GET', KEYS[1])", b"1", b"acme:mem:m1"],
                          [b"FLUSHDB"], [b"CONFIG", b"SET", b"maxmemory", b"1"], [b"SHUTDOWN"])
        plain, stamped, script, flush, config, shutdown = await client.read(6)
        assert (plain, stamped, script, flush) == (b"tenant:XADD", b"tenant:XADD", b"tenant:EVAL", b"tenant:FLUSHDB")
        assert _text(config).startswith("NOPERM") and _text(shutdown).startswith("NOPERM")
        xadds = [args for args in tenant.seen if args[0].upper() == b"XADD"]
        assert xadds[0] == [b"XADD", b"acme:worker.core_ab12cd34", b"*", b"data", b"x"]
        assert xadds[1].count(STAMP_FIELD) == 1
        await gw.close()
    _run(go())


def test_the_gateway_also_listens_on_its_fleet_address(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOTET_VALKEY_GATEWAY_LISTEN", "192.0.2.10:6390")
    monkeypatch.setenv("MOTET_VALKEY_GATEWAY_FLEET_LISTEN", "10.99.0.1:6390")
    config = GatewayConfig.from_env()
    assert (config.fleet_listen_host, config.fleet_listen_port) == ("10.99.0.1", 6390)
    monkeypatch.setenv("MOTET_VALKEY_GATEWAY_FLEET_LISTEN", "")
    assert GatewayConfig.from_env().fleet_listen_host == ""

    async def go() -> None:
        platform = FakeValkey("platform")
        gw = Gateway(GatewayConfig(listen_host="127.0.0.1", listen_port=0, fleet_listen_host="127.0.0.1",
                                   fleet_listen_port=0, upstream_url=await platform.start()))
        gw.load_command_table = _no_table  # type: ignore[method-assign]
        await gw.start()
        assert gw._fleet_server is not None and gw._fleet_server.sockets
        await gw.close()
    _run(go())


async def _no_table() -> None:
    return None
