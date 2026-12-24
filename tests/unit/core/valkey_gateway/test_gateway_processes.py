"""
Motet - Valkey gateway: several gateway processes on one host (unit)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-22

Description:
    With ``MOTET_VALKEY_GATEWAY_PROCESSES`` of 2 or more a parent accepts a
    host's gateway connections and hands each to the gateway process its
    tenant is placed on, by load (``motet.core.valkey_gateway.processes``).
    These tests hold:

    - what the parent reads of a connection to place it (``first_login``);
    - a tenant with no placement goes to the least loaded process (its
      processor time, the tenants woken on it lately, then the fewest
      tenants), and a connection with no tenant places nothing;
    - every login kind lands on its tenant's process and is served there:
      a seat's lease, ``fleet:<T>``, ``fleet-nowake:<T>``, a claim in
      ``log`` mode;
    - a tenant with no connection left and no quiesce is forgotten, and
      placed by load again at its next connection; one handed a connection
      since is not;
    - a quiesce places a tenant with none and keeps it there until
      ``asleep``; a quiesced tenant is never moved or forgotten;
    - a sleeping tenant on a busy process moves to the least loaded one at
      its wake: its sessions are closed without a reply, nothing reaches
      its Valkey from the old process, and the client's next connection
      wakes it on the new one; on a process that is not busier by the
      margin it is woken in place;
    - a process refuses a login and a control operation for a tenant that
      is not its own, and a process that is not running is never ``ok``;
    - a control operation is answered within its limit, inside the host
      agent's wait, even behind a move that never settles; a quiesce its
      process did not answer, or that the agent hung up on, is called off
      in that process;
    - a process that exits: its tenants are placed again on a running one
      at once, but a quiesced tenant waits for it and is quiesced there
      again before anything is handed to it;
    - the parent and real child processes, started as the unit starts them.

Dependencies:
    - motet.core.valkey_gateway.processes / server / front / handoff
    - tests.unit.core.valkey_gateway.test_gateway_planes: the fake Valkeys and the raw client

Usage:
    pytest tests/unit/core/valkey_gateway/test_gateway_processes.py -q

Notes:
    - Most tests run the gateway processes inside the test's own event
      loop (``InLoop``), each on its end of a real socket pair, so a
      connection's descriptor is passed as it is between real processes.
      They share one interpreter's processor time, so load reports are off
      (``LOAD_SECONDS``) and a test sets a process's load itself.
"""

from __future__ import annotations

import asyncio
import base64
import json
import shutil
import socket
import tempfile
import time
from dataclasses import replace
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

import pytest

from motet.core.valkey_gateway import processes, resp
from motet.core.valkey_gateway.commands import RECORDED_TABLE, CommandTable
from motet.core.valkey_gateway.handoff import write_asleep, write_handoff
from motet.core.valkey_gateway.processes import ChildServer, Parent, first_login
from motet.core.valkey_gateway.rules import Identity
from motet.core.valkey_gateway.server import Gateway, GatewayConfig

from .test_gateway_planes import Client, FakeValkey

pytestmark = pytest.mark.unit

PROCESSES = 3
TENANTS = ["org0", "org1", "org2"]


@pytest.fixture(autouse=True)
def _no_load_reports(monkeypatch: pytest.MonkeyPatch) -> None:
    """The in-loop processes share this interpreter's processor time: a test sets each process's load itself."""
    monkeypatch.setattr(processes, "LOAD_SECONDS", 3600.0)


def _run(coro: Any) -> Any:
    return asyncio.run(coro)


def _wire(*commands: List[bytes]) -> bytes:
    return b"".join(resp.encode_command(command) for command in commands)


def test_the_parent_places_a_connection_by_the_first_login_it_holds() -> None:
    login = [b"AUTH", b"core_a", b"sl_a"]
    assert first_login(_wire(login)) == (True, ("core_a", "sl_a"))
    assert first_login(_wire([b"AUTH", b"secret"])) == (True, ("", "secret"))
    assert first_login(_wire([b"HELLO", b"3", b"AUTH", b"fleet:acme", b"pw"])) == (True, ("fleet:acme", "pw"))
    # A login behind another command in the same bytes is still the one it is placed by.
    assert first_login(_wire([b"CLIENT", b"SETNAME", b"x"], login)) == (True, ("core_a", "sl_a"))
    # A whole command that is no login: placed with no tenant.
    assert first_login(_wire([b"PING"])) == (True, None)
    assert first_login(b"PING\r\n") == (True, None)
    assert first_login(_wire([b"HELLO", b"3"])) == (True, None)
    assert first_login(_wire([b"HELLO", b"3", b"AUTH", b"user"])) == (True, None)
    # Not a whole command yet: the parent reads on.
    assert first_login(_wire(login)[:-4]) == (False, None)
    assert first_login(b"") == (False, None)
    # Bytes that are no command, and bytes past the limit with no whole command: placed with no tenant.
    assert first_login(b"*1\r\n:5\r\n") == (True, None)
    assert first_login(b"*2\r\n$70000\r\n" + b"x" * processes.PEEK_LIMIT) == (True, None)


class InLoop:
    """A gateway process run in the test's event loop, on its end of a socket pair."""

    def __init__(self, sock: socket.socket, child: ChildServer) -> None:
        self.sock, self.child = sock, child
        self._gone = asyncio.Event()

    async def wait(self) -> int:
        await self._gone.wait()
        return 0

    def terminate(self) -> None:
        self.kill()

    def kill(self) -> None:
        """As a killed process: its channel and every connection it served close at once."""
        if self._gone.is_set():
            return
        self._gone.set()
        self.child.close()
        for session in list(self.child.gateway.sessions):
            session.closed = True
            session.client_w.transport.abort()


class Host:
    """A parent, its gateway processes, the platform's fake Valkey and one fake Valkey for each tenant."""

    def __init__(self, directory: Path, mode: str) -> None:
        self.dir, self.mode = directory, mode
        self.platform = FakeValkey("platform")
        self.valkeys: Dict[str, FakeValkey] = {}
        self.leases: Dict[Tuple[str, str], Identity] = {}
        self.claims: Dict[str, Identity] = {}
        # Every start of each process, the last one current.
        self.started: Dict[int, List[InLoop]] = {}
        self.parent: Optional[Parent] = None
        # Every client opened: a collected client closes its connection, and its session with it.
        self.clients: List[Client] = []
        # One open fleet connection per tenant placed by ``anchor``: it keeps the tenant where it is.
        self.anchors: Dict[str, Client] = {}
        self.control_dir = tempfile.mkdtemp(prefix="gwp", dir="/tmp")  # a Unix socket's path is short

    def _authenticate(self, gateway: Gateway) -> Any:
        real = gateway.auth.authenticate

        def authenticate(user: str, password: str) -> Optional[Identity]:
            if user.startswith(("fleet:", "fleet-nowake:")):
                return real(user, password)
            if password == "claim":
                return self.claims.get(user) if self.mode == "log" else None
            return self.leases.get((user, password))

        return authenticate

    async def _spawn(self, index: int) -> InLoop:
        assert self.parent is not None
        gateway = Gateway(replace(self.parent.config, process_index=index))
        gateway.table = CommandTable.recorded()
        gateway.auth.authenticate = self._authenticate(gateway)  # type: ignore[method-assign]
        ours, theirs = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        child = ChildServer(gateway, theirs)
        spawned = InLoop(ours, child)
        self.started.setdefault(index, []).append(spawned)
        await child.start()
        return spawned

    async def start(self, tenants: List[str]) -> "Host":
        platform_url = await self.platform.start()
        for tenant in tenants:
            self.valkeys[tenant] = FakeValkey(tenant)
            await self.awake(tenant)
        config = GatewayConfig(listen_host="127.0.0.1", listen_port=0, upstream_url=platform_url,
                               tenant_valkey_dir=str(self.dir), mode=self.mode, processes=PROCESSES,
                               control_socket=f"{self.control_dir}/control.sock")
        self.parent = Parent(config, spawn=self._spawn)
        self.parent.gateway.auth.authenticate = self._authenticate(self.parent.gateway)  # type: ignore[method-assign]
        await self.parent.start()
        return self

    async def awake(self, tenant: str) -> None:
        """The host agent's hand-off says ``tenant``'s Valkey serves."""
        valkey = self.valkeys[tenant]
        url = await valkey.start() if valkey.server is None else \
            f"redis://127.0.0.1:{valkey.server.sockets[0].getsockname()[1]}/1"
        write_handoff(str(self.dir), tenant, host="127.0.0.1", port=int(urlsplit(url).port or 0),
                      password=f"pw-{tenant}")

    def asleep(self, tenant: str) -> None:
        """The host agent's hand-off says ``tenant``'s Valkey sleeps."""
        write_asleep(str(self.dir), tenant, password=f"pw-{tenant}")
        for index in self.started:
            self.process(index).front.forget(tenant)

    async def anchor(self, *tenants: str) -> None:
        """Place each tenant by a fleet connection that stays open (with every process idle: in order, 0, 1, 2)."""
        for tenant in tenants:
            self.anchors[tenant] = await self.login(f"fleet:{tenant}", f"pw-{tenant}")

    def process(self, index: int) -> Gateway:
        return self.started[index][-1].child.gateway

    def placed(self) -> Dict[str, int]:
        assert self.parent is not None
        return dict(self.parent.placements)

    def owners(self, tenant: str) -> List[int]:
        """The processes that say ``tenant`` is theirs."""
        return [index for index in sorted(self.started) if tenant in (self.process(index).owned or {})]

    def serving(self, seat_id: str) -> List[int]:
        """The processes that hold a session authenticated as ``seat_id``."""
        return [index for index in sorted(self.started)
                if any(s.ident is not None and s.ident.seat_id == seat_id for s in self.process(index).sessions)]

    async def connect(self) -> Client:
        assert self.parent is not None
        reader, writer = await asyncio.open_connection("127.0.0.1", self.parent.port)
        self.clients.append(Client(reader, writer))
        return self.clients[-1]

    async def login(self, user: str, password: str) -> Client:
        client = await self.connect()
        await client.send([b"AUTH", user.encode(), password.encode()])
        assert await client.read(1) == [b"OK"]
        return client

    async def close(self) -> None:
        assert self.parent is not None
        await self.parent.close()
        for starts in self.started.values():
            for spawned in starts:
                await spawned.child.gateway.close()
        shutil.rmtree(self.control_dir, ignore_errors=True)


async def _host(tmp_path: Path, mode: str = "enforce", anchored: bool = True) -> Tuple[Host, List[str]]:
    host = await Host(tmp_path, mode).start(TENANTS)
    if anchored:
        await host.anchor(*TENANTS)
    return host, list(TENANTS)


async def _closed(client: Client) -> bool:
    """Whether the gateway closed ``client``'s connection."""
    try:
        return await asyncio.wait_for(client.reader.read(65536), 5) == b""
    except ConnectionError:
        return True


async def _until(check: Any, seconds: float = 3.0) -> None:
    """Wait until ``check()`` is true (frames between the parent and a process take a turn of the loop)."""
    deadline = asyncio.get_running_loop().time() + seconds
    while not check():
        assert asyncio.get_running_loop().time() < deadline, "the condition never held"
        await asyncio.sleep(0.01)


def test_a_new_tenant_goes_to_the_least_loaded_process(tmp_path: Path) -> None:
    async def go() -> None:
        host, tenants = await _host(tmp_path, anchored=False)
        try:
            assert host.parent is not None
            links = host.parent.links
            # Every process idle: the fewest tenants, then the lowest number.
            await host.anchor(*tenants)
            assert host.placed() == {tenants[0]: 0, tenants[1]: 1, tenants[2]: 2}
            assert [host.owners(tenant) for tenant in tenants] == [[0], [1], [2]]
            # Processor time first, in tenths of a core: a busy process is passed over whatever it holds.
            host.valkeys["org3"], host.valkeys["org4"], host.valkeys["org5"] = (
                FakeValkey("org3"), FakeValkey("org4"), FakeValkey("org5"))
            for tenant in ("org3", "org4", "org5"):
                await host.awake(tenant)
            links[0].cpu = 0.9
            links[1].cpu = 0.04  # under a tenth of a core: as idle as process 2
            await host.anchor("org3")
            assert host.placed()["org3"] == 1
            # A tenant woken on a process lately counts before its load shows.
            links[1].woken.append(time.monotonic())
            await host.anchor("org4")
            assert host.placed()["org4"] == 2
            await host.anchor("org5")
            assert host.placed()["org5"] == 2  # 2 holds two tenants and 1 a wake: 0.4 of a core against 0.0
        finally:
            await host.close()
    _run(go())


def test_a_tie_goes_past_a_process_with_a_busy_tenant(tmp_path: Path) -> None:
    async def go() -> None:
        host, tenants = await _host(tmp_path)
        try:
            assert host.parent is not None
            parent, links = host.parent, host.parent.links
            extra = ["org3", "org4", "org5", "org6"]
            for tenant in extra:
                host.valkeys[tenant] = FakeValkey(tenant)
                await host.awake(tenant)

            def placed_long_ago() -> None:
                for tenant in parent.placed_at:
                    parent.placed_at[tenant] -= 1000.0

            placed_long_ago()
            links[0].cpu = 0.9  # keeps org3 and org4 off process 0
            await host.anchor("org3")
            await host.anchor("org4")  # org3 was placed on 1 a moment ago, so it counts as busy there
            assert host.placed()["org3"] == 1 and host.placed()["org4"] == 2
            links[0].cpu = 0.0
            placed_long_ago()
            # Every process idle; 0 holds one tenant, 1 and 2 two each. org0 made many round trips lately (a
            # process reports them with its load): process 0 is passed over, though it holds the fewest.
            links[0]._frame({"t": "load", "cpu": 0.0,
                             "trips": {tenants[0]: processes.BUSY_ROUND_TRIPS * processes.RECENT_SECONDS * 2}}, None)
            await host.anchor("org5")
            assert host.placed()["org5"] == 1
            # org5, placed a moment ago, counts as busy on 1 before its traffic shows.
            await host.anchor("org6")
            assert host.placed()["org6"] == 2
            # A busy tenant's traffic fades: about two time constants of quiet and it is no longer busy.
            rate, at = parent.activity[tenants[0]]
            parent.activity[tenants[0]] = (rate, at - 2 * processes.RECENT_SECONDS)
            assert not parent._busy(tenants[0], time.monotonic())
        finally:
            await host.close()
    _run(go())


def test_a_process_counts_each_tenants_round_trips_for_its_load_report(tmp_path: Path) -> None:
    async def go() -> None:
        host, tenants = await _host(tmp_path)
        try:
            client = host.anchors[tenants[1]]
            for _ in range(3):
                await client.send([b"PING"])
                assert await client.read(1) == [b"PONG"]
            counted = host.process(1).round_trips_by_tenant
            assert counted is not None and counted.get(tenants[1], 0) >= 4  # the login, then three PINGs
            assert tenants[1] not in (host.process(0).round_trips_by_tenant or {})
        finally:
            await host.close()
    _run(go())


def test_every_login_kind_is_served_by_its_tenants_process(tmp_path: Path) -> None:
    async def go() -> None:
        host, tenants = await _host(tmp_path)
        try:
            for index, tenant in enumerate(tenants):
                seat = f"core_{tenant}"
                host.leases[(seat, "sl_lease")] = Identity(seat_id=seat, tenant_id=tenant)
                logins = {seat: "sl_lease", f"fleet:{tenant}": f"pw-{tenant}", f"fleet-nowake:{tenant}": f"pw-{tenant}"}
                for user, password in logins.items():
                    client = await host.login(user, password)
                    assert host.serving(user) == [index], (user, host.serving(user))
                    await client.send([b"GET", f"{tenant}:mem:m1".encode()])
                    assert await client.read(1) == [f"{tenant}:GET".encode()]
            # Nothing of one tenant reached another's Valkey, and nothing reached the platform's.
            for tenant in tenants:
                assert {args[1] for args in host.valkeys[tenant].seen if args[0] == b"GET"} == {
                    f"{tenant}:mem:m1".encode()}
            assert host.platform.seen == []
        finally:
            await host.close()
    _run(go())


def test_what_the_parent_read_is_served_first_and_in_order(tmp_path: Path) -> None:
    async def go() -> None:
        host, tenants = await _host(tmp_path)
        try:
            tenant = tenants[1]
            client = await host.connect()
            # The login and what follows it in one write: the parent reads all of it and serves none.
            await client.send([b"CLIENT", b"SETNAME", b"api"], [b"AUTH", f"fleet:{tenant}".encode(), f"pw-{tenant}".encode()],
                              [b"SET", f"{tenant}:mem:m1".encode(), b"v"], [b"CLIENT", b"GETNAME"])
            assert await client.read(4) == [b"OK", b"OK", f"{tenant}:SET".encode(), b"api"]
            assert host.serving(f"fleet:{tenant}") == [1]
        finally:
            await host.close()
    _run(go())


def test_a_connection_with_no_tenant_goes_to_the_least_loaded_process_and_places_nothing(tmp_path: Path) -> None:
    async def go() -> None:
        host, tenants = await _host(tmp_path)
        try:
            assert host.parent is not None
            host.parent.links[0].cpu = 0.8
            # An unauthenticated PING.
            probe = await host.connect()
            await probe.send([b"PING"])
            assert await probe.read(1) == [b"PONG"]
            # A login that fails.
            wrong = await host.connect()
            await wrong.send([b"AUTH", b"core_nobody", b"sl_none"])
            assert str((await wrong.read(1))[0]).startswith("WRONGPASS")
            # A lease whose seat has no tenant.
            host.leases[("core_blank", "sl_blank")] = Identity(seat_id="core_blank", tenant_id="")
            await host.login("core_blank", "sl_blank")
            assert host.serving("core_blank") == [1]
            assert [len(host.process(index).sessions) for index in range(PROCESSES)] == [1, 4, 1]
            assert host.placed() == {tenants[0]: 0, tenants[1]: 1, tenants[2]: 2}
        finally:
            await host.close()
    _run(go())


def test_a_claim_is_placed_by_the_tenant_routing_trusts_and_reconnects_when_it_finds_one(tmp_path: Path) -> None:
    async def go() -> None:
        host, tenants = await _host(tmp_path, mode="log")
        try:
            host.claims["core_known"] = Identity(seat_id="core_known", tenant_id=tenants[2], source="claim")
            host.claims["core_new"] = Identity(seat_id="core_new", tenant_id="", source="claim")
            await host.login("core_known", "claim")
            new = await host.login("core_new", "claim")
            assert host.serving("core_known") == [2] and host.serving("core_new") == [0]
            # The worker registers for a tenant another process serves: told to reconnect, and then placed there.
            host.claims["core_new"] = Identity(seat_id="core_new", tenant_id=tenants[1], source="claim")
            await asyncio.sleep(2.1)  # a claim's tenant is looked up again every 2 s
            await new.send([b"GET", b"worker:registration:core_new"])
            assert "reconnect" in str((await new.read(1))[0])
            assert await _closed(new)
            await host.login("core_new", "claim")
            assert host.serving("core_new") == [1]
        finally:
            await host.close()
    _run(go())


def test_a_late_login_for_another_processes_tenant_is_told_to_reconnect(tmp_path: Path) -> None:
    async def go() -> None:
        host, tenants = await _host(tmp_path)
        try:
            # Process 0's own tenant: a login after another command is served in place.
            own = await host.connect()
            await own.send([b"PING"], [b"AUTH", f"fleet:{tenants[0]}".encode(), f"pw-{tenants[0]}".encode()])
            assert await own.read(2) == [b"PONG", b"OK"]
            assert host.serving(f"fleet:{tenants[0]}") == [0]
            # Another process's: refused, and the connection closed.
            late = await host.connect()
            await late.send([b"PING"])
            assert await late.read(1) == [b"PONG"]
            assert [s for s in host.process(0).sessions if s.ident is None]
            await late.send([b"AUTH", f"fleet:{tenants[2]}".encode(), f"pw-{tenants[2]}".encode()])
            assert "reconnect" in str((await late.read(1))[0])
            assert await _closed(late)
            assert host.serving(f"fleet:{tenants[2]}") == [2] and host.valkeys[tenants[2]].seen == []
        finally:
            await host.close()
    _run(go())


def test_a_process_refuses_a_login_for_a_tenant_that_is_not_its_own(tmp_path: Path) -> None:
    async def go() -> None:
        host, tenants = await _host(tmp_path)
        try:
            # Handed to the wrong process with no tenant, as when the parent's lookup and the process's disagree.
            assert host.parent is not None
            ours, theirs = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
            login = _wire([b"AUTH", f"fleet:{tenants[1]}".encode(), f"pw-{tenants[1]}".encode()],
                          [b"GET", f"{tenants[1]}:mem:m1".encode()])
            assert await host.parent.links[2].hand(theirs, login)
            theirs.close()
            reader, writer = await asyncio.open_connection(sock=ours)
            client = Client(reader, writer)
            assert "reconnect" in str((await client.read(1))[0])
            assert await _closed(client)
            assert host.valkeys[tenants[1]].seen == [] and host.serving(f"fleet:{tenants[1]}") == [1]
        finally:
            await host.close()
    _run(go())


def test_a_tenant_with_nothing_left_is_forgotten_and_placed_by_load_again(tmp_path: Path) -> None:
    async def go() -> None:
        host, tenants = await _host(tmp_path)
        try:
            assert host.parent is not None
            anchor = host.anchors.pop(tenants[1])
            other = await host.login(f"fleet-nowake:{tenants[1]}", f"pw-{tenants[1]}")
            anchor.writer.close()
            await asyncio.sleep(0.1)
            assert host.placed()[tenants[1]] == 1  # one connection left there
            other.writer.close()
            await _until(lambda: tenants[1] not in host.placed() and not host.owners(tenants[1]))
            # Its next connection is placed by load: process 1 is the busiest now.
            host.parent.links[1].cpu = 0.7
            await host.login(f"fleet:{tenants[1]}", f"pw-{tenants[1]}")
            assert host.placed()[tenants[1]] == 0 and host.owners(tenants[1]) == [0]
        finally:
            await host.close()
    _run(go())


def test_an_idle_report_older_than_a_handed_connection_changes_nothing(tmp_path: Path) -> None:
    async def go() -> None:
        host, tenants = await _host(tmp_path)
        try:
            assert host.parent is not None
            parent, link = host.parent, host.parent.links[2]
            stale = parent.placed_by[tenants[2]]
            await host.login(f"fleet:{tenants[2]}", f"pw-{tenants[2]}")  # handed since: a newer number
            parent.process_frame(link, {"t": "idle", "tenant": tenants[2], "seq": stale})
            assert host.placed()[tenants[2]] == 2
            # A connection being handed now holds it too.
            parent._handing[tenants[2]] = 1
            parent.process_frame(link, {"t": "idle", "tenant": tenants[2], "seq": parent.placed_by[tenants[2]]})
            assert host.placed()[tenants[2]] == 2
        finally:
            await host.close()
    _run(go())


async def _ask(path: str, request: Dict[str, Any]) -> Dict[str, Any]:
    reader, writer = await asyncio.open_unix_connection(path)
    writer.write(json.dumps(request).encode() + b"\n")
    answer = json.loads(await asyncio.wait_for(reader.readline(), 5))
    writer.close()
    return answer


def test_a_control_operation_is_answered_by_the_tenants_process(tmp_path: Path) -> None:
    async def go() -> None:
        host, tenants = await _host(tmp_path)
        try:
            assert host.parent is not None
            path = host.parent.config.control_socket
            client = host.anchors[tenants[1]]
            await client.send([b"GET", f"{tenants[1]}:mem:m1".encode()])
            await client.read(1)
            answer = await _ask(path, {"op": "quiesce", "tenant": tenants[1]})
            assert answer == {"ok": True, "detached": 1, "process": 1, "processes": PROCESSES}
            assert [sorted(host.process(index).front.quiescing) for index in range(PROCESSES)] == [[], [tenants[1]], []]
            assert host.parent.quiesced == {tenants[1]}
            assert await _ask(path, {"op": "asleep", "tenant": tenants[1]}) == {
                "ok": True, "process": 1, "processes": PROCESSES}
            assert not host.process(1).front.quiescing and not host.parent.quiesced
            assert await _ask(path, {"op": "quiesce"}) == {"ok": False, "error": "no tenant"}
        finally:
            await host.close()
    _run(go())


def test_a_quiesce_places_a_tenant_with_none_and_holds_it_until_asleep(tmp_path: Path) -> None:
    async def go() -> None:
        host, tenants = await _host(tmp_path, anchored=False)
        try:
            assert host.parent is not None
            path = host.parent.config.control_socket
            # Nothing of it anywhere: asleep, resume and awake have nothing to tell a process.
            for op in ("asleep", "resume", "awake"):
                assert await _ask(path, {"op": op, "tenant": tenants[2]}) == {"ok": True, "processes": PROCESSES}
            assert host.placed() == {}
            answer = await _ask(path, {"op": "quiesce", "tenant": tenants[2]})
            assert answer == {"ok": True, "detached": 0, "process": 0, "processes": PROCESSES}
            assert host.placed() == {tenants[2]: 0} and host.process(0).front.quiescing == {tenants[2]}
            # A connection during the quiesce goes where it is held, and waits there.
            client = await host.login(f"fleet:{tenants[2]}", f"pw-{tenants[2]}")
            assert host.serving(f"fleet:{tenants[2]}") == [0]
            await client.send([b"GET", f"{tenants[2]}:mem:m1".encode()])
            await asyncio.sleep(0.2)
            assert host.valkeys[tenants[2]].seen == []
            # Its last connection ends during the quiesce: still placed.
            client.writer.close()
            await asyncio.sleep(0.2)
            assert host.placed() == {tenants[2]: 0}
            # Asleep ends the quiesce: nothing holds it, and it is forgotten.
            assert (await _ask(path, {"op": "asleep", "tenant": tenants[2]}))["ok"] is True
            await _until(lambda: host.placed() == {} and not host.owners(tenants[2]))
        finally:
            await host.close()
    _run(go())


def test_a_process_refuses_a_control_operation_for_a_tenant_that_is_not_its_own(tmp_path: Path) -> None:
    async def go() -> None:
        host, tenants = await _host(tmp_path)
        try:
            front = host.process(0).front
            for op in ("quiesce", "asleep", "resume", "awake"):
                answer = await front._control_request({"op": op, "tenant": tenants[2]})
                assert answer["ok"] is False and "not served by this gateway process" in answer["error"]
                assert answer["process"] == 0
            assert not front.quiescing
        finally:
            await host.close()
    _run(go())


def _settled(host: Host, tenant: str) -> None:
    """Date ``tenant``'s placement back past ``SETTLED_SECONDS``, so its wake may move it."""
    assert host.parent is not None
    host.parent.placed_at[tenant] = time.monotonic() - processes.SETTLED_SECONDS - 1


async def _wake_sent(host: Host, tenant: str) -> bool:
    return any(args[:1] == [b"LPUSH"] and args[-1] == tenant.encode() for args in host.platform.seen)


def test_a_sleeping_tenant_on_a_busy_process_moves_to_the_least_loaded_at_its_wake(tmp_path: Path) -> None:
    async def go() -> None:
        host, tenants = await _host(tmp_path)
        try:
            assert host.parent is not None
            tenant = tenants[1]
            host.asleep(tenant)
            listener = host.anchors[tenant]  # an idle platform connection of the tenant, kept through the sleep
            _settled(host, tenant)
            host.parent.links[1].cpu = 0.6
            host.parent.links[2].cpu = 0.2
            waker = await host.login(f"fleet:{tenant}", f"pw-{tenant}")
            await waker.send([b"SET", f"{tenant}:mem:m1".encode(), b"v"])
            # No reply: the connection is closed, and its command never reached the Valkey.
            assert await _closed(waker) and await _closed(listener)
            await _until(lambda: host.placed().get(tenant) == 0 and host.owners(tenant) == [0])
            assert host.valkeys[tenant].seen == []
            assert not await _wake_sent(host, tenant)  # the old process asked no wake
            assert len(host.parent.links[0].woken) == 1
            # The client sends it again on a new connection: it waits on the new process for the wake there,
            # and is not moved a second time though that process is now the busiest.
            host.parent.links[0].cpu = 0.9
            again = await host.login(f"fleet:{tenant}", f"pw-{tenant}")
            assert host.serving(f"fleet:{tenant}") == [0]
            await again.send([b"SET", f"{tenant}:mem:m1".encode(), b"v"])
            await _until(lambda: any(args[:1] == [b"LPUSH"] for args in host.platform.seen))
            await host.awake(tenant)
            host.process(0).front.forget(tenant)
            assert await again.read(1) == [f"{tenant}:SET".encode()]
            assert [args for args in host.valkeys[tenant].seen if args[0] == b"SET"] == [
                [b"SET", f"{tenant}:mem:m1".encode(), b"v"]]
            assert host.placed()[tenant] == 0 and tenant not in host.parent._moving
        finally:
            await host.close()
    _run(go())


def test_a_sleeping_tenant_is_woken_in_place_when_its_process_is_not_busier_by_the_margin(tmp_path: Path) -> None:
    async def go() -> None:
        host, tenants = await _host(tmp_path)
        try:
            assert host.parent is not None
            tenant = tenants[1]
            host.asleep(tenant)
            _settled(host, tenant)
            host.parent.links[1].cpu = processes.MOVE_MARGIN - 0.05
            waker = host.anchors[tenant]
            await waker.send([b"GET", f"{tenant}:mem:m1".encode()])
            await _until(lambda: any(args[:1] == [b"LPUSH"] for args in host.platform.seen))
            assert host.placed()[tenant] == 1 and len(host.parent.links[1].woken) == 1
            await host.awake(tenant)
            host.process(1).front.forget(tenant)
            assert await waker.read(1) == [f"{tenant}:GET".encode()]
            # A second tenant there, woken soon after, finds it busier only by the first's wake, a guess: it stays.
            links, other = host.parent.links, tenants[2]
            host.anchors.pop(other).writer.close()
            await _until(lambda: other not in host.placed())
            links[0].cpu = links[2].cpu = 0.9
            stays = await host.login(f"fleet:{other}", f"pw-{other}")
            assert host.placed()[other] == 1
            host.asleep(other)
            _settled(host, other)
            links[0].cpu = links[2].cpu = 0.0
            assert links[1].load(time.monotonic()) - links[0].load(time.monotonic()) >= processes.MOVE_MARGIN
            await stays.send([b"GET", f"{other}:mem:m1".encode()])
            await _until(lambda: sum(args[:1] == [b"LPUSH"] for args in host.platform.seen) == 2)
            assert host.placed()[other] == 1 and other not in host.parent._moving
        finally:
            await host.close()
    _run(go())


def test_a_tenant_placed_or_moved_lately_is_not_moved_at_its_wake(tmp_path: Path) -> None:
    async def go() -> None:
        host, tenants = await _host(tmp_path)
        try:
            assert host.parent is not None
            parent, link, tenant = host.parent, host.parent.links[1], tenants[1]
            link.cpu = 0.9
            parent.placed_at[tenant] = time.monotonic() - processes.SETTLED_SECONDS + 2
            parent.process_frame(link, {"t": "waking", "id": 7, "tenant": tenant})
            assert tenant not in parent._moving and host.placed()[tenant] == 1
            _settled(host, tenant)
            parent.process_frame(link, {"t": "waking", "id": 8, "tenant": tenant})
            assert parent._moving[tenant][0] == 0
            parent.process_frame(link, {"t": "released", "tenant": tenant, "ok": True})
            assert host.placed()[tenant] == 0
            # Its client's retry wakes it on the process it went to, which is now the busiest: it stays there.
            parent.links[0].cpu = 1.5
            parent.process_frame(parent.links[0], {"t": "waking", "id": 9, "tenant": tenant})
            assert tenant not in parent._moving and host.placed()[tenant] == 0
        finally:
            await host.close()
    _run(go())


def test_a_wakes_weight_alone_never_moves_a_tenant(tmp_path: Path) -> None:
    async def go() -> None:
        host, tenants = await _host(tmp_path)
        try:
            assert host.parent is not None
            parent, link, tenant = host.parent, host.parent.links[1], tenants[1]
            _settled(host, tenant)
            now = time.monotonic()
            link.woken.extend([now, now])  # two tenants woken there a moment ago: 0.8 of a core, guessed
            parent.process_frame(link, {"t": "waking", "id": 7, "tenant": tenant})
            assert tenant not in parent._moving and host.placed()[tenant] == 1
            link.cpu = processes.MOVE_MARGIN + 0.05  # measured: now it moves
            parent.process_frame(link, {"t": "waking", "id": 8, "tenant": tenant})
            assert tenant in parent._moving
        finally:
            await host.close()
    _run(go())


def test_a_quiesced_tenant_is_never_moved(tmp_path: Path) -> None:
    async def go() -> None:
        host, tenants = await _host(tmp_path)
        try:
            assert host.parent is not None
            parent, link = host.parent, host.parent.links[1]
            link.cpu = 0.9
            _settled(host, tenants[1])
            parent.quiesced.add(tenants[1])
            parent.process_frame(link, {"t": "waking", "id": 7, "tenant": tenants[1]})
            assert tenants[1] not in parent._moving and host.placed()[tenants[1]] == 1
            parent.quiesced.discard(tenants[1])
            parent.process_frame(link, {"t": "waking", "id": 8, "tenant": tenants[1]})
            assert parent._moving[tenants[1]][0] == 0
            # The old process found the tenant in use meanwhile: it stays.
            parent.process_frame(link, {"t": "released", "tenant": tenants[1], "ok": False})
            assert tenants[1] not in parent._moving and host.placed()[tenants[1]] == 1
        finally:
            await host.close()
    _run(go())


def test_a_process_that_is_not_running_never_answers_ok(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def go() -> None:
        monkeypatch.setattr(processes, "RESPAWN_SECONDS", 30.0)
        monkeypatch.setattr(processes, "PLACE_WAIT_SECONDS", 0.2)
        host, tenants = await _host(tmp_path)
        try:
            assert host.parent is not None
            path = host.parent.config.control_socket
            assert (await _ask(path, {"op": "quiesce", "tenant": tenants[1]}))["ok"] is True
            host.started[1][-1].kill()
            assert await _closed(host.anchors[tenants[1]])  # its connections went with it
            # A quiesced tenant stays on its process: its connections wait for it, and are closed after the wait.
            await _until(lambda: not host.parent.links[1].ready.is_set())  # type: ignore[union-attr]
            waiting = await host.connect()
            await waiting.send([b"AUTH", f"fleet:{tenants[1]}".encode(), f"pw-{tenants[1]}".encode()])
            assert await _closed(waiting)
            # Asked about it, the process that is not running is not ok; that quiesce did not happen, so the
            # tenant is held there no longer and its next connection goes to a running process.
            answer = await _ask(path, {"op": "quiesce", "tenant": tenants[1], "force": True})
            assert answer == {"ok": False, "error": "gateway process 1 is not running", "process": 1}
            assert (await _ask(path, {"op": "awake", "tenant": tenants[1]}))["ok"] is False
            served = await host.login(f"fleet:{tenants[1]}", f"pw-{tenants[1]}")
            assert host.placed()[tenants[1]] == 0
            await served.send([b"GET", f"{tenants[1]}:mem:m1".encode()])
            assert await served.read(1) == [f"{tenants[1]}:GET".encode()]
            # The other processes serve on.
            await host.anchors[tenants[2]].send([b"GET", f"{tenants[2]}:mem:m1".encode()])
            assert await host.anchors[tenants[2]].read(1) == [f"{tenants[2]}:GET".encode()]
            assert (await _ask(path, {"op": "quiesce", "tenant": tenants[0]}))["ok"] is True
        finally:
            await host.close()
    _run(go())


def test_a_process_that_does_not_answer_is_not_ok_and_is_told_to_resume(tmp_path: Path,
                                                                      monkeypatch: pytest.MonkeyPatch) -> None:
    """G404: the parent answers within its limit, not after the host agent stopped waiting, and calls the quiesce off."""
    async def go() -> None:
        monkeypatch.setattr(processes, "CONTROL_LIMIT_SECONDS", 1.0)
        host, tenants = await _host(tmp_path)
        try:
            assert host.parent is not None
            asked: List[Dict[str, Any]] = []

            async def never(request: Dict[str, Any]) -> Dict[str, Any]:
                asked.append(request)
                if request.get("op") == "quiesce":
                    await asyncio.sleep(30)
                return {"ok": True}

            host.process(2).front._control_request = never  # type: ignore[method-assign]
            started = asyncio.get_running_loop().time()
            answer = await host.parent.control_request({"op": "quiesce", "tenant": tenants[2]})
            assert asyncio.get_running_loop().time() - started < 1.5
            assert answer["ok"] is False and answer["unanswered"] is True and answer["process"] == 2
            assert answer["error"].startswith("gateway process 2 did not answer within")
            assert tenants[2] not in host.parent.quiesced
            # The process was given what was left, less the margin, and is told the quiesce is off.
            assert 0.3 < asked[0]["limit"] <= 0.5
            await _until(lambda: [r["op"] for r in asked] == ["quiesce", "resume"])
        finally:
            await host.close()
    _run(go())


def test_a_quiesce_waiting_on_a_stuck_move_answers_within_the_limit(tmp_path: Path,
                                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    """G404: a move that never settles no longer holds a control request past the host agent's wait."""
    async def go() -> None:
        monkeypatch.setattr(processes, "CONTROL_LIMIT_SECONDS", 0.6)
        host, tenants = await _host(tmp_path)
        try:
            assert host.parent is not None
            stuck: "asyncio.Future[None]" = asyncio.get_running_loop().create_future()
            host.parent._moving[tenants[1]] = (0, stuck)
            started = asyncio.get_running_loop().time()
            answer = await host.parent.control_request({"op": "quiesce", "tenant": tenants[1]})
            assert asyncio.get_running_loop().time() - started < 1.0
            assert answer == {"ok": False, "error": "no time left to quiesce within 1 s"}
            assert tenants[1] not in host.parent.quiesced and not host.process(1).front.quiescing
            del host.parent._moving[tenants[1]]
            stuck.set_result(None)
        finally:
            await host.close()
    _run(go())


def test_a_quiesce_the_host_agent_gave_up_on_is_let_go_in_its_process(tmp_path: Path) -> None:
    """G404: the agent hung up (its own wait ended): the parent calls the quiesce off and nobody stays held."""
    async def go() -> None:
        host, tenants = await _host(tmp_path)
        try:
            assert host.parent is not None
            front = host.process(1).front

            async def slow(tenant_id: str, *, force: bool = False) -> Dict[str, Any]:
                front.quiescing.add(tenant_id)
                try:
                    await asyncio.sleep(30)
                except asyncio.CancelledError:
                    front.resume(tenant_id)
                    raise
                return {"ok": True}

            front.quiesce = slow  # type: ignore[method-assign]
            reader, writer = await asyncio.open_unix_connection(host.parent.config.control_socket)
            writer.write(json.dumps({"op": "quiesce", "tenant": tenants[1]}).encode() + b"\n")
            await _until(lambda: tenants[1] in front.quiescing)
            assert tenants[1] in host.parent.quiesced
            writer.close()  # the agent's 10 s ran out
            await _until(lambda: tenants[1] not in front.quiescing and tenants[1] not in host.parent.quiesced)
            assert await reader.read() == b""
        finally:
            await host.close()
    _run(go())


def test_a_process_that_exits_has_its_tenants_placed_on_a_running_one(tmp_path: Path,
                                                                       monkeypatch: pytest.MonkeyPatch) -> None:
    async def go() -> None:
        monkeypatch.setattr(processes, "RESPAWN_SECONDS", 30.0)
        host, tenants = await _host(tmp_path)
        try:
            assert host.parent is not None
            host.started[2][-1].kill()
            assert await _closed(host.anchors[tenants[2]])
            await _until(lambda: tenants[2] not in host.placed())
            # Its next connection does not wait for the process: it is placed on a running one at once.
            after = await host.login(f"fleet:{tenants[2]}", f"pw-{tenants[2]}")
            await after.send([b"GET", f"{tenants[2]}:mem:m1".encode()])
            assert await after.read(1) == [f"{tenants[2]}:GET".encode()]
            assert host.placed()[tenants[2]] == 0 and host.serving(f"fleet:{tenants[2]}") == [0]
        finally:
            await host.close()
    _run(go())


def test_a_quiesced_tenant_waits_for_its_process_and_is_quiesced_there_again(tmp_path: Path,
                                                                              monkeypatch: pytest.MonkeyPatch) -> None:
    async def go() -> None:
        monkeypatch.setattr(processes, "RESPAWN_SECONDS", 0.05)
        host, tenants = await _host(tmp_path)
        try:
            assert host.parent is not None
            path = host.parent.config.control_socket
            assert (await _ask(path, {"op": "quiesce", "tenant": tenants[2]}))["ok"] is True
            host.started[2][-1].kill()
            await _until(lambda: len(host.started[2]) == 2 and host.parent.links[2].ready.is_set())  # type: ignore[union-attr]
            # The new process holds the quiesce before it is handed anything.
            assert host.process(2).front.quiescing == {tenants[2]} and host.owners(tenants[2]) == [2]
            client = await host.login(f"fleet:{tenants[2]}", f"pw-{tenants[2]}")
            assert host.serving(f"fleet:{tenants[2]}") == [2]
            await client.send([b"GET", f"{tenants[2]}:mem:m1".encode()])
            await asyncio.sleep(0.2)
            assert not [args for args in host.valkeys[tenants[2]].seen if args[0] == b"GET"]
            assert (await _ask(path, {"op": "resume", "tenant": tenants[2]}))["ok"] is True
            assert await client.read(1) == [f"{tenants[2]}:GET".encode()]
        finally:
            await host.close()
    _run(go())


def test_the_process_count_is_a_setting_and_off_mode_runs_one(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOTET_REDIS_URL", "redis://localhost:6379/0")
    monkeypatch.delenv("MOTET_VALKEY_GATEWAY_PROCESSES", raising=False)
    monkeypatch.setenv("MOTET_VALKEY_GATEWAY_MODE", "enforce")
    assert (GatewayConfig.from_env().processes, GatewayConfig.from_env().process_index) == (1, 0)
    monkeypatch.setenv("MOTET_VALKEY_GATEWAY_PROCESSES", "4")
    assert GatewayConfig.from_env().processes == 4
    for bad in ("0", "65", "four", "-1"):
        monkeypatch.setenv("MOTET_VALKEY_GATEWAY_PROCESSES", bad)
        with pytest.raises(ValueError, match="MOTET_VALKEY_GATEWAY_PROCESSES"):
            GatewayConfig.from_env()
    monkeypatch.setenv("MOTET_VALKEY_GATEWAY_PROCESSES", "2")
    monkeypatch.setenv("MOTET_VALKEY_GATEWAY_MODE", "off")
    with pytest.raises(ValueError, match="log or enforce"):
        GatewayConfig.from_env()


def test_one_process_owns_every_tenant_and_one_of_several_owns_what_it_was_given() -> None:
    gateway = Gateway(GatewayConfig(upstream_url="redis://127.0.0.1:1/0", mode="enforce"))
    assert all(gateway.owns(tenant) for tenant in ("", "acme", "globex", "bench"))
    assert gateway._process_fields() == {} and gateway._tenant_fields() == {}
    third = Gateway(GatewayConfig(upstream_url="redis://127.0.0.1:1/0", mode="enforce", processes=4, process_index=3))
    assert [third.owns(tenant) for tenant in ("", "acme", "wb-009")] == [True, False, False]
    third.own("wb-009", 5)
    assert [third.owns(tenant) for tenant in ("", "acme", "wb-009")] == [True, False, True]
    assert third.drop("wb-009", seq=4) == 0 and third.owns("wb-009")  # placed there again since: kept
    assert third.drop("wb-009", seq=5) == 0 and not third.owns("wb-009")
    assert third._process_fields() == {"process": 3, "processes": 4} and third._tenant_fields() == {"tenants": 0}


class _Counted:
    """A session the gateway counts for a tenant."""

    _tenant_key = ""

    def close_client(self) -> None:
        raise AssertionError("closed")


class _Parent:
    """What a gateway process tells its parent about idle tenants."""

    def __init__(self) -> None:
        self.idled: List[str] = []

    def idle(self, tenant_id: str) -> None:
        self.idled.append(tenant_id)


def _one_of_two() -> Tuple[Gateway, _Parent]:
    gateway = Gateway(GatewayConfig(upstream_url="redis://127.0.0.1:1/0", mode="enforce", processes=2, process_index=1))
    parent = _Parent()
    gateway.placement = parent  # type: ignore[assignment]
    return gateway, parent


def test_a_tenant_is_not_idle_while_a_connection_handed_for_it_has_no_session_yet() -> None:
    async def go() -> None:
        gateway, parent = _one_of_two()
        first = _Counted()
        gateway.own("bench", 1)
        gateway.track(first, "bench")  # type: ignore[arg-type]
        ours, theirs = socket.socketpair()
        theirs.setblocking(False)
        gateway.own("bench", 2)
        gateway.adopt(theirs, b"", "bench")
        gateway._untrack(first, "bench")  # type: ignore[arg-type]
        assert parent.idled == []  # said idle here, the parent's drop would close the connection just handed
        await _until(lambda: len(gateway.by_tenant.get("bench", ())) == 1)
        assert gateway._arriving == {}
        ours.close()
        await _until(lambda: parent.idled == ["bench"])  # its last connection ended: idle, once
    _run(go())


def test_a_handed_connection_that_cannot_be_served_leaves_the_tenant_idle(monkeypatch: pytest.MonkeyPatch) -> None:
    async def refused(**_kwargs: Any) -> Any:
        raise OSError("bad descriptor")

    async def go() -> None:
        gateway, parent = _one_of_two()
        monkeypatch.setattr(asyncio, "open_connection", refused)
        ours, theirs = socket.socketpair()
        gateway.own("bench", 1)
        gateway.adopt(theirs, b"", "bench")
        await _until(lambda: parent.idled == ["bench"])
        assert gateway._arriving == {}
        ours.close()
    _run(go())


class RecordedValkey(FakeValkey):
    """A fake Valkey that answers ``COMMAND`` with the recorded table, as a gateway process asks at its start."""

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        parser = resp.command_parser()
        while data := await reader.read(65536):
            parser.feed(data)
            for args in parser.commands():
                self.seen.append(args)
                name = args[0].upper()
                if name == b"COMMAND":
                    writer.write(base64.b64decode(RECORDED_TABLE.read_text()))
                else:
                    writer.write(resp.simple("OK") if name == b"SELECT" else resp.bulk(b"platform:" + name))
            await writer.drain()
        writer.close()


def test_the_parent_and_real_gateway_processes_serve_a_host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def go() -> None:
        tenants = TENANTS[:2]
        platform, valkeys = RecordedValkey("platform"), {tenant: FakeValkey(tenant) for tenant in tenants}
        platform_url = await platform.start()
        for tenant, valkey in valkeys.items():
            url = await valkey.start()
            write_handoff(str(tmp_path), tenant, host="127.0.0.1", port=int(urlsplit(url).port or 0),
                          password=f"pw-{tenant}")
        control_dir = tempfile.mkdtemp(prefix="gwp", dir="/tmp")
        for name, value in {
            "MOTET_VALKEY_GATEWAY_MODE": "enforce", "MOTET_VALKEY_GATEWAY_PROCESSES": "2",
            "MOTET_VALKEY_GATEWAY_LISTEN": "127.0.0.1:0", "MOTET_VALKEY_GATEWAY_UPSTREAM_URL": platform_url,
            "MOTET_REDIS_URL": platform_url, "MOTET_VALKEY_GATEWAY_TENANT_VALKEY_DIR": str(tmp_path),
            "MOTET_VALKEY_GATEWAY_CONTROL_SOCKET": f"{control_dir}/control.sock",
        }.items():
            monkeypatch.setenv(name, value)
        monkeypatch.delenv("MOTET_VALKEY_GATEWAY_FLEET_LISTEN", raising=False)
        monkeypatch.delenv("MOTET_TENANT_VALKEY_TEST_INSTANCE", raising=False)
        parent = Parent(GatewayConfig.from_env())
        try:
            await parent.start()
            clients = []
            for tenant in tenants:
                reader, writer = await asyncio.open_connection("127.0.0.1", parent.port)
                client = Client(reader, writer)
                clients.append(client)
                await client.send([b"AUTH", f"fleet:{tenant}".encode(), f"pw-{tenant}".encode()],
                                  [b"GET", f"{tenant}:mem:m1".encode()])
                assert await client.read(2) == [b"OK", f"{tenant}:GET".encode()]
                index = parent.placements[tenant]
                answer = await _ask(parent.config.control_socket, {"op": "quiesce", "tenant": tenant})
                assert answer == {"ok": True, "detached": 1, "process": index, "processes": 2}
                assert (await _ask(parent.config.control_socket, {"op": "resume", "tenant": tenant}))["ok"] is True
            # Idle processes take the next tenant by count: one each.
            assert sorted(parent.placements.values()) == [0, 1]
            # A process that dies: its tenant is placed on the other at its next connection.
            moved = tenants[parent.placements[tenants[0]] == 0]  # the tenant on process 1
            spawned = parent.links[1]._spawned
            assert spawned is not None
            spawned.kill()
            await spawned.wait()
            await asyncio.sleep(0)
            reader, writer = await asyncio.open_connection("127.0.0.1", parent.port)
            again = Client(reader, writer)
            await again.send([b"AUTH", f"fleet:{moved}".encode(), f"pw-{moved}".encode()],
                             [b"GET", f"{moved}:mem:m1".encode()])
            assert await again.read(2) == [b"OK", f"{moved}:GET".encode()]
            assert parent.placements[moved] == 0
        finally:
            await parent.close()
            shutil.rmtree(control_dir, ignore_errors=True)
    _run(go())
