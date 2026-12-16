"""
Motet - Valkey gateway: traffic counted by who sent it (unit)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-02

Description:
    The gateway's ``valkey_gateway_summary`` line counts its traffic by the
    kind of login that sent it (``by_login``): a lease by its role
    (``worker``, ``bundle``, ``mcp_server``), ``fleet``, ``fleet_nowake``,
    ``claim`` and ``unauthenticated``. For each: commands, client round
    trips, bytes written back to the client and connections. These tests
    drive one command for each kind and hold the counts to what each
    client sent and received, and to the totals.

Dependencies:
    - motet.core.valkey_gateway.server: the gateway and its counters
    - tests.unit.core.valkey_gateway.test_gateway_planes: the fake Valkeys

Usage:
    pytest tests/unit/core/valkey_gateway/test_gateway_traffic.py -q

Notes:
    - The gateway runs in ``log`` mode, so a claim logs in and a command
      sent before a login is forwarded.
"""

from __future__ import annotations

import asyncio
from typing import Any, Dict, List, Optional, Tuple

import pytest

from motet.core.valkey_gateway import resp
from motet.core.valkey_gateway.commands import CommandTable
from motet.core.valkey_gateway.rules import FLEET_NOWAKE_SOURCE, FLEET_ROLE, MCP_SERVER_ROLE, Identity
from motet.core.valkey_gateway.server import TRAFFIC_KINDS, Gateway, GatewayConfig, traffic_kind

from .test_gateway_planes import FakeValkey

pytestmark = pytest.mark.unit

# One login of each kind: the user it logs in as, and who the gateway takes it for.
LOGINS: Dict[str, Identity] = {
    "worker": Identity(seat_id="core_w", tenant_id="acme", role="worker", source="lease"),
    "bundle": Identity(seat_id="core_b", tenant_id="acme", role="bundle", source="lease", bundle_id="demo",
                       namespace="demo"),
    "mcp_server": Identity(seat_id="core_m", tenant_id="acme", role=MCP_SERVER_ROLE, source="lease"),
    "fleet": Identity(seat_id="fleet:acme", tenant_id="acme", role=FLEET_ROLE, source="fleet"),
    "fleet_nowake": Identity(seat_id="fleet-nowake:acme", tenant_id="acme", role=FLEET_ROLE,
                             source=FLEET_NOWAKE_SOURCE),
    "claim": Identity(seat_id="core_c", tenant_id="acme", role="worker", source="claim"),
}


def test_every_login_has_a_kind() -> None:
    assert {kind: traffic_kind(ident) for kind, ident in LOGINS.items()} == {kind: kind for kind in LOGINS}
    assert traffic_kind(None) == "unauthenticated"
    assert set(TRAFFIC_KINDS) == set(LOGINS) | {"unauthenticated"}


class Raw:
    """A client that counts the bytes the gateway writes to it."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.reader, self.writer, self.parser, self.received = reader, writer, resp.reply_parser(), 0

    async def exchange(self, *commands: List[bytes]) -> List[Any]:
        """Send ``commands`` in one write and read one reply for each."""
        self.writer.write(b"".join(resp.encode_command(command) for command in commands))
        await self.writer.drain()
        replies: List[Any] = []
        while len(replies) < len(commands):
            data = await asyncio.wait_for(self.reader.read(65536), 5)
            assert data, "the gateway closed the connection"
            self.received += len(data)
            self.parser.feed(data)
            replies.extend(resp.parse_value(raw) for raw, _push in self.parser.replies())
        return replies


async def _gateway(**config: Any) -> Tuple[Gateway, FakeValkey, FakeValkey]:
    platform, tenant = FakeValkey("platform"), FakeValkey("tenant")
    platform_url, tenant_url = await platform.start(), await tenant.start()
    gateway = Gateway(GatewayConfig(listen_host="127.0.0.1", listen_port=0, upstream_url=platform_url,
                                    test_instance_url=tenant_url, mode="log", **config))
    gateway.table = CommandTable.recorded()
    by_user = {ident.seat_id: ident for ident in LOGINS.values()}

    def authenticate(user: str, _password: str) -> Optional[Identity]:
        return by_user.get(user)

    gateway.auth.authenticate = authenticate  # type: ignore[method-assign]
    gateway._server = await asyncio.start_server(gateway._session, "127.0.0.1", 0)
    return gateway, platform, tenant


async def _connect(gateway: Gateway) -> Raw:
    return Raw(*await asyncio.open_connection("127.0.0.1", gateway.port))


def test_one_command_of_each_login_kind_is_counted_for_that_kind() -> None:
    async def go() -> None:
        gateway, _platform, _tenant = await _gateway()
        try:
            clients: Dict[str, Raw] = {}
            for kind, ident in LOGINS.items():
                clients[kind] = client = await _connect(gateway)
                assert await client.exchange([b"AUTH", ident.seat_id.encode(), b"sl_lease"]) == [b"OK"]
                await client.exchange([b"PING"])
            clients["unauthenticated"] = client = await _connect(gateway)
            assert await client.exchange([b"PING"]) == [b"PONG"]

            summary = gateway.refusals.summary()
            by_login = summary["by_login"]
            assert list(by_login) == list(TRAFFIC_KINDS)
            for kind in LOGINS:
                # The login and the command after it, each its own read; the login counts for the kind it made.
                assert by_login[kind] == {"commands": 2, "round_trips": 2, "reply_bytes": clients[kind].received,
                                          "connections": 1}, kind
            assert by_login["unauthenticated"] == {"commands": 1, "round_trips": 1, "reply_bytes": len(b"+PONG\r\n"),
                                                   "connections": 1}
            # The kinds add up to the totals the line already carried.
            assert sum(row["commands"] for row in by_login.values()) == summary["commands"] == 13
            assert sum(row["connections"] for row in by_login.values()) == summary["connections"] == 7
        finally:
            await gateway.close()
    asyncio.run(go())


def test_a_pipeline_is_one_round_trip_and_a_failed_login_stays_unauthenticated() -> None:
    async def go() -> None:
        gateway, _platform, tenant = await _gateway()
        try:
            worker = await _connect(gateway)
            # The login and three commands in one write: one read, four commands.
            replies = await worker.exchange([b"AUTH", b"core_w", b"sl_lease"], [b"GET", b"acme:mem:m1"],
                                            [b"GET", b"acme:mem:m2"], [b"PING"])
            assert replies[0] == b"OK" and len(tenant.seen) >= 3
            await worker.exchange([b"MULTI"], [b"SET", b"acme:mem:m1", b"v"], [b"EXEC"])
            wrong = await _connect(gateway)
            assert str((await wrong.exchange([b"AUTH", b"core_nobody", b"sl_none"]))[0]).startswith("WRONGPASS")

            by_login = gateway.refusals.summary()["by_login"]
            assert by_login["worker"] == {"commands": 7, "round_trips": 2, "reply_bytes": worker.received,
                                          "connections": 1}
            assert by_login["unauthenticated"] == {"commands": 1, "round_trips": 1, "reply_bytes": wrong.received,
                                                   "connections": 1}
        finally:
            await gateway.close()
    asyncio.run(go())


def test_each_process_names_itself_beside_its_counts() -> None:
    async def go() -> None:
        gateway, _platform, _tenant = await _gateway(processes=4, process_index=2)
        try:
            assert gateway._process_fields() == {"process": 2, "processes": 4}
            assert set(gateway.refusals.summary()["by_login"]) == set(TRAFFIC_KINDS)
        finally:
            await gateway.close()
    asyncio.run(go())
