"""
Motet - Valkey gateway: the proxy

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-22

Description:
    An asyncio RESP proxy between seats and Valkey. Each client connection
    gets its own upstream connections, opened with the gateway's credential,
    so no upstream connection ever carries two tenants' commands, and
    blocking reads, MULTI/EXEC and pub/sub behave as on a direct
    connection. A seat has two: its tenant's own Valkey (named by the host
    agent's hand-off, ``GatewayConfig.tenant_valkey_dir``) for its keys and
    keyless commands, and the platform's, opened
    when it first reaches a platform key (the ``worker.platform`` lanes, a
    blank seat's rows, ``motet:events:channel``). Every command is placed by
    the classifier the routing client uses (``planes.wire_planes``). Per
    connection:

    1. The client authenticates (``AUTH`` or ``HELLO … AUTH``) with a seat
       lease, in ``log`` mode a worker-id claim, or, on a gateway with
       tenant Valkeys of its own, as a platform process for one tenant
       (``fleet:<T>`` and that tenant's Valkey password).
    2. Each command is checked against the rule table (``rules.py``) using
       the keys the server's own command metadata says it touches.
    3. Allowed commands are forwarded at once to their plane's upstream
       (pipelines stay pipelined); a refused one gets an error reply. One
       reply pump per upstream returns replies, and the gateway's own, to
       the client in the order the commands arrived.

    Modes: ``off`` answers AUTH itself and forwards everything unchecked
    (a developer's bypass: the seat's URL does not change); ``log`` checks
    and records every refusal but forwards everything; ``enforce`` refuses.

    One process serves a host by default. With
    ``MOTET_VALKEY_GATEWAY_PROCESSES`` of 2 or more, a parent accepts the
    connections and hands each to the gateway process its tenant is placed
    on (``processes``: by load, at the tenant's first connection and again
    at its wake). Such a process listens on nothing; ``Gateway.adopt``
    serves a connection handed to it, replaying the bytes the parent read,
    and the parent tells it which tenants are its own (``Gateway.owned``).

Dependencies:
    - asyncio / ssl (stdlib): the proxy and its TLS upstream
    - motet.core.valkey_gateway.resp / commands / rules / auth
    - motet.core.valkey_gateway.parking: what a connection is subscribed to, and a parked one's replies

Usage:
    config = GatewayConfig.from_env()
    asyncio.run(Gateway(config).serve_forever())

    gateway.owns("acme")    # whether this process serves acme (always, as the host's only one)

Notes:
    - Answered by the gateway itself: AUTH, HELLO's AUTH/SETNAME parts,
      SELECT of the upstream database, CLIENT SETNAME / SETINFO / GETNAME,
      QUIT, PING before authentication, and a fleet connection's PING while
      its tenant link is closed (an idle pool's health check wakes nothing).
    - MULTI is answered by the gateway and sent upstream when the
      transaction binds to a plane: to the plane of its WATCH, else of its
      first keyed command (keyless commands before it wait with it). A
      command on the other plane is refused and marks the transaction; a
      marked transaction's EXEC is DISCARD upstream (or nothing, when it
      never bound) and is answered with EXECABORT, as Valkey does for a
      queueing error.
    - SCRIPT LOAD/FLUSH, FUNCTION LOAD/FLUSH/DELETE and FT._LIST go to each
      upstream the seat may use; the tenant Valkey's reply is the one kept.
    - A key no family covers, a tenant key on a connection with no tenant
      Valkey, and a command whose keys are on both planes are refused in
      every mode: there is no upstream they could go to.
    - After a (P/S)SUBSCRIBE the connection forwards every upstream frame
      until the last subscription ends; channels and patterns go to their
      plane's upstream, and each confirmation carries the count over both.
    - A tenant link is opened only while no quiesce of its tenant began
      (``Session._open_tenant``, the front's ``epoch``); one opened across a
      quiesce is closed unused and its command waits for the wake.
      ``Session.unlink`` takes a link away with nothing awaited, and closes
      a client still owed a reply on it; ``reap`` waits for its pump and
      lets the caller's own cancel through.
    - A waking fleet connection that holds only subscriptions on its
      tenant link is parked when the Valkey sleeps (``parking``,
      ``GatewayConfig.park_subscriptions``): ``Session.park`` sends a PING
      and waits for its answer, so what the Valkey had sent has reached
      the client, then closes the link and keeps the client. While parked
      its PING and its (un)subscribes are answered here; a subscribe to a
      sleeping tenant parks at once. ``Session.restore_parked`` opens the
      link and subscribes again, swallowing the confirmations the client
      already has. Subscribing is not use of the Valkey for such a login.
    - Refusals are logged once per distinct (tenant, role, command, reason)
      and summarized every ``summary_seconds``.
    - The summary also counts the traffic by who sent it (``by_login``, one
      entry for each kind of login: ``worker``, ``bundle``, ``mcp_server``,
      ``fleet``, ``fleet_nowake``, ``claim``, ``unauthenticated``):
      commands, client round trips (a read from the client that carried at
      least one whole command, so a pipeline counts once), bytes written
      back to the client, and connections. A command counts for the login
      its connection has once it is handled, so a login counts for the kind
      it established; a connection counts for its first login, and for
      ``unauthenticated`` until it has one. The kinds add up to the totals.
    - Outside ``off`` mode, an XADD to a worker's stream (``[{tenant}:]worker.*``) gets
      the ``motet_stamp`` field appended: the tenant, seat and role this
      connection authenticated (``motet.core.distributed.dispatch_stamp``).
      The receiving worker trusts that, not the envelope. A fleet
      connection's XADD goes up as sent: the platform's own dispatch carries
      no stamp, as on a direct connection.
    - A fleet connection has one upstream, its tenant's Valkey: a platform
      key or channel on it is refused, and SCRIPT LOAD and the like go to
      that Valkey only.
    - A seat whose lease is revoked has its connection aborted, not closed:
      unsent replies to a client that stopped reading are dropped, so the
      session ends at once. ``Session.holder`` names who holds a link and
      with what (a reply, a subscription, MULTI, WATCH) for the front's
      busy quiesce.
    - One of several processes serves only the tenants the parent placed
      on it (``Gateway.owns``; a connection with no tenant may be on any).
      It keeps its sessions by tenant (``track``) and tells the parent when
      a tenant has none left (``placement.idle``). A login for a tenant
      that is not its own is answered with an error asking the client to
      reconnect and the connection is closed: the parent places the new
      connection by its login. When the parent moves a sleeping tenant away
      at its wake (``front``), every session of it is closed without a
      reply (``TenantMoved``): nothing it sent had reached the Valkey, and
      its client sends it again on a new connection. ``off`` mode has no
      login to place a connection by and runs as one process.
"""

from __future__ import annotations

import asyncio
import collections
import hashlib
import os
import ssl
import socket
import time
from dataclasses import dataclass
from typing import Any, Callable, Deque, Dict, List, Optional, Protocol, Set, Tuple
from urllib.parse import unquote, urlsplit

import structlog

from motet.core.distributed.dispatch_stamp import DispatchStamp, stamp_xadd
from motet.core.distributed.tenant_keys import parse_worker_stream
from motet.core.utils.env import env_flag, env_float
from motet.core.utils.redis_decode import redis_text

from . import resp
from .auth import Authenticator
from .commands import CommandTable
from .front import SERVER_CLOSE_WAIT_S, TenantFront, TenantMoved, wait_server_closed
from .handoff import TenantValkeyAsleep
from .parking import Subscriptions, encode_confirmation, local_reply, pong
from .planes import (
    EVERY,
    KEYED,
    KEYLESS,
    PLATFORM,
    CrossPlaneOperation,
    Plane,
    UnclassifiedKey,
    pattern_plane,
    plane_of_channel,
    wire_planes,
)
from .rules import FLEET_NOWAKE_SOURCE, FLEET_ROLE, MCP_SERVER_ROLE, Decision, Identity, RuleEngine

logger = structlog.get_logger(__name__)

MODES = ("off", "log", "enforce")
MAX_PENDING = 10000
_UP = "up"
_LOCAL = "local"
_SWALLOW = "swallow"
_PUBSUB = "pubsub"
# A seat's upstream connections: the platform's Valkey, and its tenant's when the planes are split.
PLATFORM_LINK = "platform"
TENANT_LINK = "tenant"
# Commands that say nothing of a tenant's use of its Valkey (a pooled connection's health check).
_NOT_USE = frozenset({b"ping", b"echo"})
_PUBSUB_COMMANDS = frozenset({"subscribe", "psubscribe", "ssubscribe", "unsubscribe", "punsubscribe", "sunsubscribe"})
# Listening is not use either: a fleet connection's subscription is parked when its tenant's Valkey sleeps.
_LISTENING = frozenset(name.encode() for name in _PUBSUB_COMMANDS)
# How long a park waits for the Valkey to hand over what it had already sent, and a restore for its confirmations.
PARK_BARRIER_SECONDS = 1.0
RESTORE_SECONDS = 3.0
# How often a tenant link is opened again when a quiesce began while it opened, before the command gets an error.
OPEN_ATTEMPTS = 3
# The most gateway processes one host runs.
MAX_PROCESSES = 64


class Placement(Protocol):
    """A gateway process's line to the parent that places tenants on processes (``processes.ChildServer``)."""

    def idle(self, tenant_id: str) -> None:
        """Tell the parent ``tenant_id`` has no session here any more: it may be placed anew."""

    async def waking(self, tenant_id: str) -> bool:
        """Ask the parent, as ``tenant_id``'s sleeping Valkey is about to be woken here, whether it moves away.

        True when it moved: every session of it here is closed and it is
        no longer this process's.
        """


@dataclass
class Upstream:
    host: str
    port: int
    tls: bool
    username: str
    password: str
    db: int
    cert_reqs: str = "required"
    ca_certs: str = ""

    @classmethod
    def from_url(cls, url: str) -> "Upstream":
        parts = urlsplit(url)
        db = parts.path.lstrip("/")
        return cls(
            host=parts.hostname or "localhost",
            port=parts.port or 6379,
            tls=parts.scheme == "rediss",
            username=unquote(parts.username or ""),
            password=unquote(parts.password or ""),
            db=int(db) if db.isdigit() else 0,
            cert_reqs=(os.getenv("MOTET_REDIS_SSL_CERT_REQS") or "required").strip().lower(),
            ca_certs=(os.getenv("MOTET_REDIS_SSL_CA_CERTS") or "").strip(),
        )

    def ssl_context(self) -> Optional[ssl.SSLContext]:
        if not self.tls:
            return None
        ctx = ssl.create_default_context(cafile=self.ca_certs or None)
        if self.cert_reqs in ("none", "cert_none"):
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
        return ctx

    def setup_commands(self) -> List[List[bytes]]:
        """What a fresh (or RESET) upstream connection is sent first: the gateway's AUTH and the database."""
        setup: List[List[bytes]] = []
        if self.password:
            setup.append([b"AUTH", *( [self.username.encode()] if self.username else [] ), self.password.encode()])
        if self.db:
            setup.append([b"SELECT", str(self.db).encode()])
        return setup

    async def open(self) -> Tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        reader, writer = await asyncio.open_connection(self.host, self.port, ssl=self.ssl_context())
        setup = self.setup_commands()
        if setup:
            writer.write(b"".join(resp.encode_command(c) for c in setup))
            await writer.drain()
            parser = resp.reply_parser()
            got = 0
            while got < len(setup):
                data = await reader.read(65536)
                if not data:
                    raise ConnectionError("upstream closed during setup")
                parser.feed(data)
                for raw, _ in parser.replies():
                    got += 1
                    if raw.startswith(b"-"):
                        raise ConnectionError(f"upstream setup refused: {raw[:80]!r}")
        return reader, writer


@dataclass
class GatewayConfig:
    listen_host: str = "0.0.0.0"
    listen_port: int = 6390
    # A second address the platform's processes on other hosts reach this
    # gateway at (the host's link address, when it is not ``listen_host``);
    # "" for none. The same sessions serve both.
    fleet_listen_host: str = ""
    fleet_listen_port: int = 0
    upstream_url: str = "redis://localhost:6379/0"
    # Tests only: the instance every tenant without a hand-off lives on (the test stack's
    # ``MOTET_TENANT_VALKEY_TEST_INSTANCE``); "" everywhere else.
    test_instance_url: str = ""
    # Where the host agent names the tenant Valkeys on this host (``handoff.HandoffUrls``);
    # "" only for a gateway built in a test without one.
    tenant_valkey_dir: str = ""
    # Where the host agent asks this gateway to quiesce a tenant Valkey before it
    # hibernates it (``front.TenantFront``); "" for none.
    control_socket: str = ""
    # How long a connection waits for a sleeping tenant Valkey to wake, and how
    # long the front keeps a tenant's activity key after its last command.
    wake_timeout_seconds: float = 30.0
    activity_seconds: float = 300.0
    # A fleet connection that only listens is parked when its tenant's Valkey sleeps (``parking``).
    park_subscriptions: bool = True
    mode: str = "log"
    recheck_seconds: float = 30.0
    summary_seconds: float = 60.0
    script_allowlist: frozenset = frozenset()
    # How many gateway processes serve this host, and which of them this one is (``processes``).
    processes: int = 1
    process_index: int = 0

    @classmethod
    def from_env(cls) -> "GatewayConfig":
        from motet.core.distributed.plane_router import TEST_INSTANCE_ENV, same_valkey

        mode = (os.getenv("MOTET_VALKEY_GATEWAY_MODE") or "log").strip().lower()
        if mode not in MODES:
            raise ValueError(f"MOTET_VALKEY_GATEWAY_MODE must be one of {', '.join(MODES)}, got {mode!r}")
        listen = (os.getenv("MOTET_VALKEY_GATEWAY_LISTEN") or "0.0.0.0:6390").strip()
        host, _, port = listen.rpartition(":")
        fleet_host, _, fleet_port = (os.getenv("MOTET_VALKEY_GATEWAY_FLEET_LISTEN") or "").strip().rpartition(":")
        upstream = (os.getenv("MOTET_VALKEY_GATEWAY_UPSTREAM_URL") or os.getenv("MOTET_REDIS_URL") or cls.upstream_url).strip()
        test = (os.getenv(TEST_INSTANCE_ENV) or "").strip()
        handoff = (os.getenv("MOTET_VALKEY_GATEWAY_TENANT_VALKEY_DIR") or "/run/motet-tenant-valkeys").strip()
        raw_processes = (os.getenv("MOTET_VALKEY_GATEWAY_PROCESSES") or "1").strip()
        if not raw_processes.isdigit() or not 1 <= int(raw_processes) <= MAX_PROCESSES:
            raise ValueError(f"MOTET_VALKEY_GATEWAY_PROCESSES must be 1 to {MAX_PROCESSES}, got {raw_processes!r}")
        if int(raw_processes) > 1 and mode == "off":
            # An ``off`` connection has no login to place it by.
            raise ValueError("MOTET_VALKEY_GATEWAY_PROCESSES above 1 needs MOTET_VALKEY_GATEWAY_MODE log or enforce")
        return cls(
            listen_host=host or "0.0.0.0",
            listen_port=int(port or 6390),
            fleet_listen_host=fleet_host,
            fleet_listen_port=int(fleet_port or 0) if fleet_host else 0,
            upstream_url=upstream,
            # A test instance that is the gateway's own upstream is no second instance.
            test_instance_url="" if not test or same_valkey(test, upstream) else test,
            tenant_valkey_dir=handoff,
            control_socket=(os.getenv("MOTET_VALKEY_GATEWAY_CONTROL_SOCKET") or "").strip(),
            wake_timeout_seconds=env_float("MOTET_VALKEY_GATEWAY_WAKE_TIMEOUT_SECONDS", 30.0),
            activity_seconds=env_float("MOTET_TENANT_VALKEY_SLEEP_GRACE_SECONDS", 300.0),
            park_subscriptions=env_flag("MOTET_VALKEY_GATEWAY_PARK_SUBSCRIPTIONS", True),
            mode=mode,
            recheck_seconds=env_float("MOTET_VALKEY_GATEWAY_RECHECK_SECONDS", 30.0),
            summary_seconds=env_float("MOTET_VALKEY_GATEWAY_SUMMARY_SECONDS", 60.0),
            script_allowlist=default_script_allowlist() | frozenset(
                s.strip().lower() for s in (os.getenv("MOTET_VALKEY_GATEWAY_SCRIPTS") or "").split(",") if s.strip()
            ),
            processes=int(raw_processes),
        )


def default_script_allowlist() -> frozenset:
    """SHA1s of the Lua scripts the runtime's own clients run: redis-py's Lock, Motet's DistributedLock, the command
    reclaim, a worker's active-command count on its own readiness row and the conversation inbox.

    It runs before the gateway can reach a tenant's Valkey, so nothing it imports may open a Valkey client.
    """
    import hashlib

    import redis.lock

    from motet.core.distributed.command_reclaim import RECLAIM_UNDELIVERED_SCRIPT
    from motet.core.distributed.inbox_scripts import SCRIPTS as INBOX_SCRIPTS
    from motet.core.distributed.readiness_scripts import ADJUST_ACTIVE_COMMANDS_SCRIPT
    from motet.core.distributed.redis_manager import RELEASE_LOCK_SCRIPT

    scripts = [RELEASE_LOCK_SCRIPT, RECLAIM_UNDELIVERED_SCRIPT, ADJUST_ACTIVE_COMMANDS_SCRIPT, *INBOX_SCRIPTS] + [
        getattr(redis.lock.Lock, name) for name in ("LUA_RELEASE_SCRIPT", "LUA_EXTEND_SCRIPT", "LUA_REACQUIRE_SCRIPT")
        if isinstance(getattr(redis.lock.Lock, name, None), str)
    ]
    return frozenset(hashlib.sha1(s.encode()).hexdigest() for s in scripts)


# The kinds of login the summary counts traffic by: a lease by its role, the platform's two, a claim, and none.
UNAUTHENTICATED = "unauthenticated"
TRAFFIC_KINDS = ("worker", "bundle", MCP_SERVER_ROLE, "fleet", FLEET_NOWAKE_SOURCE, "claim", UNAUTHENTICATED)


def traffic_kind(ident: Optional[Identity]) -> str:
    """Which kind of login ``ident`` is, for the traffic counts."""
    if ident is None:
        return UNAUTHENTICATED
    if ident.role == FLEET_ROLE:
        return FLEET_NOWAKE_SOURCE if ident.source == FLEET_NOWAKE_SOURCE else "fleet"
    return "claim" if ident.source == "claim" else ident.role


class Traffic:
    """What one kind of login has sent and been sent since the process started."""

    __slots__ = ("commands", "round_trips", "reply_bytes", "connections")

    def __init__(self) -> None:
        self.commands = 0
        # Reads from the client that carried at least one whole command: a pipeline or a transaction sent whole is one.
        self.round_trips = 0
        self.reply_bytes = 0
        self.connections = 0

    def counts(self) -> Dict[str, int]:
        return {name: getattr(self, name) for name in self.__slots__}


class RefusalLog:
    """Logs each distinct refusal once and keeps counts for the periodic summary."""

    def __init__(self) -> None:
        self.counts: Dict[Tuple[str, str, str, str], int] = collections.Counter()
        self.commands = 0
        self.connections = 0
        self.traffic: Dict[str, Traffic] = {kind: Traffic() for kind in TRAFFIC_KINDS}

    def traffic_of(self, ident: Optional[Identity]) -> Traffic:
        """The counts ``ident``'s kind of login adds to."""
        kind = traffic_kind(ident)
        if kind not in self.traffic:
            self.traffic[kind] = Traffic()
        return self.traffic[kind]

    def record(self, ident: Optional[Identity], command: str, decision: Decision, mode: str) -> None:
        tenant = ident.tenant_id if ident else "-"
        role = ident.role if ident else "unauthenticated"
        key = (tenant, role, command, decision.label or decision.reason)
        first = key not in self.counts
        self.counts[key] += 1
        if first:
            logger.warning(
                "valkey_gateway_refusal",
                mode=mode,
                tenant_id=tenant,
                role=role,
                seat_id=ident.seat_id if ident else None,
                source=ident.source if ident else None,
                command=command,
                label=decision.label or decision.reason,
                example=decision.reason,
                enforced=mode == "enforce",
            )

    def summary(self) -> Dict[str, Any]:
        top = sorted(self.counts.items(), key=lambda kv: -kv[1])[:20]
        return {
            "commands": self.commands,
            "connections": self.connections,
            "distinct_refusals": len(self.counts),
            "by_login": {kind: traffic.counts() for kind, traffic in self.traffic.items()},
            "top": [{"tenant": k[0], "role": k[1], "command": k[2], "label": k[3], "count": n} for k, n in top],
        }


class Session:
    """One client connection and its upstream connections: the platform's, and its tenant's when the planes are split."""

    def __init__(self, gateway: "Gateway", reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
                 initial: bytes = b"") -> None:
        self.gw = gateway
        self.mode = gateway.config.mode
        self.client_r = reader
        self.client_w = writer
        # What the parent read of this connection before it handed it over: served first.
        self._initial = initial
        self.links: Dict[str, Tuple[asyncio.StreamReader, asyncio.StreamWriter]] = {}
        # The link whose upstream connection is being opened (named in a failure's log line).
        self._opening = ""
        self.pumps: Dict[str, "asyncio.Task[None]"] = {}
        self.buffers: Dict[str, Deque[bytes]] = {PLATFORM_LINK: collections.deque(), TENANT_LINK: collections.deque()}
        self.sub_counts: Dict[str, int] = {}
        self.ident: Optional[Identity] = None
        self.password = ""
        self.name: Optional[bytes] = None
        # One slot per reply the client is owed, in command order: [kind, link, local reply].
        self.pending: Deque[List[Any]] = collections.deque()
        self.pending_changed = asyncio.Event()
        self.in_multi = False
        self.multi_dirty = False
        # The link a transaction runs on once bound, and the keyless commands queued before it bound.
        self.multi_link: Optional[str] = None
        self.multi_held: List[List[bytes]] = []
        # The link a WATCH went to: the transaction after it must run there.
        self.watch_link: Optional[str] = None
        # In ``off`` mode, with no identity: the tenant whose Valkey the tenant link reaches (the first touched).
        self.off_tenant = ""
        self.subscribed = False
        self.resp3 = False
        self.closed = False
        self._claim_checked = 0.0
        # The login and command that opened the tenant link last: a wake request's log names it.
        self._why = ""
        # The last command sent on the tenant link (and its key): a busy quiesce's log names it.
        self._last_tenant = ""
        # Pumps of links detached on purpose (a quiesce, a park): their end does not end the client's connection.
        self._detached: Set["asyncio.Task[None]"] = set()
        # What this connection is subscribed to on its tenant link, and whether that link is parked: closed
        # while the Valkey sleeps, the client still connected and answered here (``parking``).
        self.subs = Subscriptions()
        self.parked = False
        # Confirmations of a restore's subscribes still to come: the client had them when it subscribed.
        self._restoring = 0
        self._restored = asyncio.Event()
        # A park's barrier: the PING argument whose answer says the Valkey has sent everything before it.
        self._barrier: Optional[Tuple[bytes, asyncio.Event]] = None
        # The tenant this session is kept under by its gateway process (``Gateway.track``), when there are several.
        self._tenant_key = ""
        # The tenant this connection's tenant link is indexed under at the front.
        self._linked_tenant = ""
        # The traffic counts of this connection's kind of login (the gateway's once the session runs), and
        # whether it has counted as a login's connection.
        self._traffic = Traffic()
        self._logged_in = False

    # --- client side ---

    async def run(self) -> None:
        self.gw.refusals.connections += 1
        self._traffic = self.gw.refusals.traffic_of(self.ident)
        self._traffic.connections += 1
        parser = resp.command_parser()
        parser.feed(self._initial)
        self._initial = b""
        recheck = asyncio.create_task(self._recheck())
        try:
            while not self.closed:
                handled = 0
                for args in parser.commands():
                    await self._command(args)
                    handled += 1
                    if self.closed:
                        break
                if handled:
                    self._traffic.round_trips += 1
                    trips = self.gw.round_trips_by_tenant
                    if trips is not None and self._tenant_key:
                        trips[self._tenant_key] = trips.get(self._tenant_key, 0) + 1
                for _reader, up_w in list(self.links.values()):
                    await up_w.drain()
                await self.client_w.drain()
                if self.closed:
                    break
                data = await self.client_r.read(65536)
                if not data:
                    break
                parser.feed(data)
        except (resp.ProtocolError, ConnectionError) as exc:
            logger.warning("valkey_gateway_client_error", error=str(exc))
        finally:
            recheck.cancel()
            for pump in self.pumps.values():
                pump.cancel()
            await self._close()

    def _write(self, data: bytes) -> None:
        """Write to the client, counted for its kind of login."""
        self._traffic.reply_bytes += len(data)
        self.client_w.write(data)

    def _identified(self, ident: Identity) -> None:
        """This connection is ``ident``'s from here: its traffic counts for that kind of login."""
        self.ident = ident
        self.gw.track(self, ident.tenant_id)
        traffic = self.gw.refusals.traffic_of(ident)
        if not self._logged_in:
            # Its first login: the connection counts for that kind, no longer as one without a login.
            self._logged_in = True
            self._traffic.connections -= 1
            traffic.connections += 1
        self._traffic = traffic

    def _local(self, reply: bytes) -> None:
        """A reply the gateway makes: after every earlier command's reply, never before."""
        if self.pending:
            self.pending.append([_LOCAL, None, reply])
        else:
            self._write(reply)

    def _primary(self) -> str:
        """Where a seat's keyless commands go: its tenant's Valkey, or the platform's for a seat with no tenant."""
        if self.gw.split and self.ident is not None and self.ident.tenant_id:
            return TENANT_LINK
        return PLATFORM_LINK

    def _wakes(self) -> bool:
        """Whether this connection's commands wake its tenant's Valkey (every login but the sweeps')."""
        return self.ident is None or self.ident.source != FLEET_NOWAKE_SOURCE

    def link_holds(self, link: str) -> List[str]:
        """What ``link`` holds that the client waits on: ``reply``, ``buffered``, ``subscription``, ``multi``, ``watch``."""
        held = []
        if any(slot[1] == link for slot in self.pending):
            held.append("reply")
        if self.buffers[link]:
            held.append("buffered")
        if self.sub_counts.get(link, 0) > 0:
            held.append("subscription")
        if self.multi_link == link:
            held.append("multi")
        if self.watch_link == link:
            held.append("watch")
        return held

    def link_busy(self, link: str) -> bool:
        """Whether ``link`` holds something the client waits on: a reply, a subscription, a transaction or WATCH."""
        return bool(self.link_holds(link))

    def holder(self, link: str) -> Dict[str, Any]:
        """Who holds ``link`` and with what (a busy quiesce's log and answer)."""
        return {
            "seat_id": self.ident.seat_id if self.ident is not None else "-",
            "source": self.ident.source if self.ident is not None else "-",
            "holds": self.link_holds(link),
            "why": self._why,
            "last": self._last_tenant,
            "closed": self.closed,
        }

    def close_client(self) -> None:
        """End this client's connection (its upstreams close with it): the client reconnects."""
        self.closed = True
        self.client_r.feed_eof()

    def parkable(self) -> bool:
        """Whether this connection only listens on its tenant link: a waking fleet login holding subscriptions alone.

        A sweep's login is not: it keeps no Valkey awake and is closed at a quiesce, as before.
        """
        return (self._parks() and not self.closed and self.link_holds(TENANT_LINK) == ["subscription"])

    def _parks(self) -> bool:
        """Whether this connection's subscriptions may be parked at all: a waking fleet login, with the switch on."""
        return self.gw.config.park_subscriptions and self._fleet() and self._wakes()

    async def park(self) -> bool:
        """Close the tenant link and keep the client subscribed in name; False when the Valkey did not answer.

        A PING goes up first and its answer is waited for: a message the
        Valkey sent before it has reached the client by then, so none is
        cut off with the link.
        """
        token = b"motet-park-" + os.urandom(8).hex().encode()
        reached = asyncio.Event()
        self._barrier = (token, reached)
        try:
            writer = self.links[TENANT_LINK][1]
            writer.write(resp.encode_command([b"PING", token]))
            await writer.drain()
            await asyncio.wait_for(reached.wait(), PARK_BARRIER_SECONDS)
        except (asyncio.TimeoutError, OSError, KeyError):
            return False
        finally:
            self._barrier = None
        # Parked before anything is awaited: a quiesce cancelled from here still restores this listener.
        pump = self.unlink(TENANT_LINK)
        self.parked = True
        self.gw.front.note_parked(self)
        await self.reap(pump)
        return True

    async def restore_parked(self) -> None:
        """Open the tenant link again and subscribe to what the client holds; raises when the Valkey does not confirm.

        A quiesce that begins while the subscribes are confirmed fails the
        restore too: it may have detached the link before it counted as
        listening, and the client reconnects and subscribes anew.
        """
        tenant_id = self._link_tenant()
        epoch = self.gw.front.epoch(tenant_id)
        writer = await self._link(TENANT_LINK, wait=False)
        # Read once the link is open and sent with no wait between: a (un)subscribe the client made while it
        # opened is in the names, and one it makes from here goes up behind these, confirmed in that order.
        commands = self.subs.commands()
        self._restoring = sum(len(command) - 1 for command in commands)
        self._restored.clear()
        self.parked = False
        writer.write(b"".join(resp.encode_command(command) for command in commands))
        await writer.drain()
        if self._restoring:
            await asyncio.wait_for(self._restored.wait(), RESTORE_SECONDS)
        if self.gw.front.epoch(tenant_id) != epoch:
            raise TenantValkeyAsleep(f"tenant {tenant_id!r}'s Valkey began to quiesce during the restore")

    def _unpark(self) -> None:
        """Nothing is parked any more (the client left its last subscription, or RESET)."""
        if self.parked:
            self.parked = False
            self.gw.front.forget_parked(self)

    def _parks_at_once(self, groups: Dict[str, List[bytes]]) -> bool:
        """Whether a (un)subscribe is answered here: the link is parked, or its Valkey sleeps and a listener wakes none."""
        if not (self._parks() and set(groups) == {TENANT_LINK}):
            return False
        if self.parked:
            return True
        return (TENANT_LINK not in self.links and self.gw.front.enabled
                and not self.gw.front.is_awake(self._link_tenant()))

    async def detach_link(self, link: str) -> None:
        """Close ``link``'s upstream connection and keep the client's: its next command opens a new one."""
        await self.reap(self.unlink(link))

    def unlink(self, link: str) -> Optional["asyncio.Task[None]"]:
        """Take ``link`` away at once, with nothing awaited: the next command opens a new one; its pump to ``reap``.

        A reply the client is still owed on ``link`` can no longer come, so
        such a client is closed rather than left waiting: it reconnects. A
        quiesce detaches only links that owe nothing, all of them before it
        awaits anything, so none of its links is caught with a command sent
        in between.
        """
        if link == TENANT_LINK:
            self.gw.front.link_closed(self)
        pump = self.pumps.pop(link, None)
        connection = self.links.pop(link, None)
        if pump is not None:
            self._detached.add(pump)
            pump.add_done_callback(self._detached.discard)
            pump.cancel()
        if connection is not None:
            connection[1].close()
        self.sub_counts.pop(link, None)
        if not self.closed and any(slot[1] == link for slot in self.pending):
            logger.error("valkey_gateway_detached_link_owed_a_reply", link=link, holder=self.holder(link))
            self.close_client()
        return pump

    async def reap(self, pump: Optional["asyncio.Task[None]"]) -> None:
        """Wait for an unlinked link's pump to end; a cancel of the caller itself still propagates."""
        if pump is None:
            return
        try:
            await pump
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if current is not None and current.cancelling():
                raise

    def _link_tenant(self) -> str:
        """The tenant whose Valkey this connection's tenant link reaches."""
        return self.ident.tenant_id if self.ident is not None else self.off_tenant

    def _fleet(self) -> bool:
        return self.ident is not None and self.ident.role == FLEET_ROLE

    def _link_of(self, plane: Plane) -> Optional[str]:
        """The link that reaches ``plane``; None when this connection has none (a tenant key, no tenant Valkey,
        or a platform key on a fleet connection)."""
        if plane.name == PLATFORM:
            return None if self._fleet() else PLATFORM_LINK
        if self.ident is None and self.mode == "off" and not self.off_tenant:
            self.off_tenant = plane.tenant_id  # the off-mode bypass reaches the first tenant it touches
        own = self._link_tenant()
        if not own or (plane.tenant_id != own and (self._fleet() or not self.gw.same_tenant_valkey(own, plane.tenant_id))):
            # A fleet connection is its tenant's alone, even where tenants share a Valkey.
            return None
        return TENANT_LINK

    def _route(self, args: List[bytes]) -> Tuple[Optional[str], str, str]:
        """``(link, kind, reason)``: the upstream a command goes to and what it touches (``planes.wire_planes``).

        Keyless and every-instance commands go to the seat's primary link; no
        link (with the reason) when a key has no family, is a tenant's this
        connection does not reach, or the keys are on both planes.
        """
        if not self.gw.split:
            return PLATFORM_LINK, KEYED, ""
        try:
            kind, planes = wire_planes(self.gw.table, args)
        except (UnclassifiedKey, CrossPlaneOperation) as exc:
            return None, KEYED, str(exc)
        if kind in (KEYLESS, EVERY):
            return self._primary(), kind, ""
        links = {self._link_of(plane) for plane in planes}
        if None in links and self._fleet() and any(plane.name == PLATFORM for plane in planes):
            return None, kind, "a platform key on a tenant's fleet connection"
        if None in links:
            return None, kind, "a tenant key this connection's Valkey does not hold"
        if len(links) > 1:
            return None, kind, "keys of both planes"
        return links.pop(), kind, ""

    def _every_links(self) -> List[str]:
        """Each upstream a seat may use, its primary first: where SCRIPT LOAD and the like must land."""
        primary = self._primary()
        return [primary] + ([PLATFORM_LINK] if primary != PLATFORM_LINK and not self._fleet() else [])

    def _subscription_groups(self, name: str, args: List[bytes]) -> Optional[Dict[str, List[bytes]]]:
        """A (un)subscribe's channels or patterns on each link; None when one of them reaches no link."""
        if not self.gw.split:
            return {PLATFORM_LINK: list(args[1:])}
        if len(args) == 1:
            # An unsubscribe from everything: every link that holds a subscription.
            return {link: [] for link in [l for l, n in self.sub_counts.items() if n > 0] or [self._primary()]}
        pattern = name in ("psubscribe", "punsubscribe")
        groups: Dict[str, List[bytes]] = {}
        for item in args[1:]:
            try:
                link = self._link_of(pattern_plane(item) if pattern else plane_of_channel(item))
            except (UnclassifiedKey, CrossPlaneOperation):
                return None
            if link is None:
                return None
            groups.setdefault(link, []).append(item)
        return groups

    async def _link(self, link: str, *, wait: bool = True) -> asyncio.StreamWriter:
        """The writer of ``link``'s upstream connection, opened (with its reply pump) on first use.

        A connection opened after the client switched to RESP3 is switched
        too; that HELLO's reply is swallowed in the next slot, ahead of the
        command that opened it. ``wait=False`` is the front's own restore
        of a parked link: the Valkey is awake and nobody else is on yet.
        """
        if link not in self.links:
            if link == TENANT_LINK and not self.gw.owns(self._link_tenant()):
                # Its tenant moved to another process: nothing more of it goes to the Valkey from here.
                raise TenantMoved(f"tenant {self._link_tenant()!r} is served by another gateway process")
            if link == TENANT_LINK and self.parked and wait:
                # A command that needs the Valkey: it wakes it, and the wake restores this link first.
                await self.gw.front.wait_awake(self._link_tenant(), wakes=self._wakes(), why=self._why)
                if link in self.links:
                    return self.links[link][1]
            self._opening = link
            if link == TENANT_LINK and self.gw.front.enabled:
                self.links[link] = await self._open_tenant(wait)
            else:
                upstream = self.gw.upstream if link == PLATFORM_LINK else self.gw.tenant_upstream(self._link_tenant())
                self.links[link] = await upstream.open()
            # From here to the caller's command and its reply slot nothing is awaited: a quiesce sees both.
            self.pumps[link] = asyncio.create_task(self._pump(link))
            if link == TENANT_LINK:
                self.gw.front.link_opened(self)
            if self.resp3:
                self.links[link][1].write(resp.encode_command([b"HELLO", b"3"]))
                self.pending.append([_SWALLOW, link, b""])
        return self.links[link][1]

    async def _open_tenant(self, wait: bool) -> Tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        """The tenant link's new upstream connection, opened while no quiesce of its tenant began.

        ``wait``: hold first until the Valkey serves (a sweep's login is told
        it sleeps). A quiesce that begins while the connection opens never
        saw it, so the connection is closed unused and the command waits as
        one arriving now would: nothing reaches a Valkey being hibernated.
        Without ``wait`` (a parked link's restore) that is an error, and the
        client reconnects.
        """
        front, tenant_id = self.gw.front, self._link_tenant()
        retried = False
        for _attempt in range(OPEN_ATTEMPTS):
            if wait:
                await front.wait_awake(tenant_id, wakes=self._wakes(), why=self._why)
            epoch = front.epoch(tenant_id)
            try:
                connection = await self.gw.tenant_upstream(tenant_id).open()
            except OSError:
                if not wait or retried:
                    raise
                # The cached hand-off was a moment behind (the Valkey just went to sleep, moved or was removed):
                # read the file again and wait once, as a client arriving now would.
                retried = True
                front.forget(tenant_id)
                continue
            if front.epoch(tenant_id) == epoch:
                return connection
            connection[1].close()
            logger.info("valkey_gateway_link_opened_into_quiesce", tenant_id=tenant_id, restore=not wait)
            if not wait:
                break
        raise TenantValkeyAsleep(f"tenant {tenant_id!r}'s Valkey began to quiesce while its link opened")

    async def _forward(self, args: List[bytes], kind: Optional[str] = _UP, link: str = PLATFORM_LINK) -> None:
        """Send to ``link``; ``kind`` is the reply slot it takes (None: its replies are pushes/frames)."""
        if link == TENANT_LINK and link not in self.links:
            # What a wake request names: who, and the command (and key) that needed the Valkey.
            who = self.ident.seat_id if self.ident is not None else "-"
            self._why = f"{who} {redis_text(args[0]).upper()} {redis_text(args[1])[:80] if len(args) > 1 else ''}".strip()
        writer = await self._link(link)
        writer.write(resp.encode_command(args))
        if link == TENANT_LINK:
            self._last_tenant = f"{redis_text(args[0]).upper()} {redis_text(args[1])[:80] if len(args) > 1 else ''}".strip()
        if kind is not None and not self.subscribed:
            self.pending.append([kind, link, b""])
        if link == TENANT_LINK and kind != _SWALLOW and self._wakes() and not self._not_use(args[0].lower()):
            who = self.ident.seat_id if self.ident is not None else "-"
            self.gw.front.note(self._link_tenant(), f"{who} {redis_text(args[0]).upper()} "
                               f"{redis_text(args[1])[:80] if len(args) > 1 else ''}".strip())

    def _not_use(self, command: bytes) -> bool:
        """Whether ``command`` says nothing of a tenant's use of its Valkey: a health check, or a fleet login listening."""
        return command in _NOT_USE or (command in _LISTENING and self._parks())

    async def _command(self, args: List[bytes]) -> None:
        while len(self.pending) > MAX_PENDING:
            self.pending_changed.clear()
            await self.pending_changed.wait()
        try:
            await self._command_handled(args)
        finally:
            # Counted once handled: a login counts for the kind it established.
            self._traffic.commands += 1

    async def _command_handled(self, args: List[bytes]) -> None:
        try:
            await self._handle(args)
        except TenantMoved:
            # Its tenant moved to another process before this command reached the Valkey: no reply, so the
            # client sends it again on a new connection, placed where the tenant is now.
            self.closed = True
        except TenantValkeyAsleep as exc:
            # Asleep for a sweep, or a wake that took too long: an error reply, the connection stays.
            if self.in_multi:
                self.multi_dirty = True
            self._local(resp.error(f"ASLEEP {exc}"))
        except OSError as exc:
            # Which upstream: the platform's, or the tenant Valkey this session reached for.
            tenant = self._link_tenant() if self._opening == TENANT_LINK else ""
            logger.error("valkey_gateway_upstream_connect_failed", error=str(exc), tenant_id=tenant or None)
            self._local(resp.error("ERR gateway cannot reach the datastore"))
            self.closed = True

    async def _handle(self, args: List[bytes]) -> None:
        self.gw.refusals.commands += 1
        name = args[0].decode("utf-8", errors="replace").lower()
        sub = args[1].decode("utf-8", errors="replace").lower() if len(args) > 1 else ""
        mode = self.mode

        # Answered by the gateway.
        if name == "auth":
            self._local(await self._auth(*_credentials(args)))
            return
        if name == "hello":
            await self._hello(args)
            return
        if name == "quit":
            self._local(resp.simple("OK"))
            self.closed = True
            return
        if name == "ping" and not self.subscribed and not self.in_multi and (
                self.ident is None or (self._fleet() and TENANT_LINK not in self.links)):
            # A connection's health check is about this connection: a fleet one's never opens, wakes or counts
            # as use of its tenant's Valkey (pooled connections ping while idle).
            self._local(resp.simple("PONG") if len(args) == 1 else resp.bulk(args[1]))
            return
        if name == "ping" and self.parked and not self.in_multi:
            # A parked listener's health check: answered here, in the form a subscribed connection expects.
            self._local(pong(args[1] if len(args) > 1 else None, subscribed=self.subscribed))
            return
        if name == "client" and self.gw.table.lookup(args) is None:
            # A subcommand this server does not have (a newer client's
            # handshake): answer as the server would.
            self._local(resp.error(f"ERR unknown subcommand '{sub}'. Try CLIENT HELP."))
            return
        if name == "client" and sub in ("setname", "setinfo", "getname"):
            if sub == "setname" and len(args) > 2:
                self.name = args[2]
            self._local(resp.bulk(self.name) if sub == "getname" else resp.simple("OK"))
            return
        if name == "select":
            if len(args) == 2 and args[1] == str(self.gw.upstream.db).encode():
                self._local(resp.simple("OK"))
                return
            if mode == "off":
                self._local(resp.simple("OK"))
                return
            decision = Decision(False, f"SELECT {args[1:2]!r}: seats use database {self.gw.upstream.db}")
            self.gw.refusals.record(self.ident, "select", decision, mode)
            self._local(resp.simple("OK") if mode == "log" else resp.error(f"NOPERM {decision.reason}"))
            return

        if self.ident is None and mode == "enforce":
            self._local(resp.error("NOAUTH Authentication required."))
            return
        if self.ident is None and mode == "log":
            # enforce refuses every command before AUTH; log records each
            # one as such, then forwards it (rules below may add a reason).
            self.gw.refusals.record(None, name, Decision(False, "unauthenticated", f"unauthenticated {name}"), mode)

        if self.ident is not None and self.ident.source == "claim" and not self.ident.tenant_id:
            # A worker that connected before it registered: look its tenant up again.
            now = time.monotonic()
            if now - self._claim_checked > 2.0:
                self._claim_checked = now
                loop = asyncio.get_running_loop()
                again = await loop.run_in_executor(None, self.gw.auth.authenticate, self.ident.seat_id, self.password)
                if again is not None and again.tenant_id:
                    if (self.gw.split and self.links) or not self.gw.owns(again.tenant_id):
                        # Its connections are the platform's, or its tenant is another gateway process's:
                        # it reconnects to reach its tenant's Valkey.
                        logger.info("valkey_gateway_claim_found_tenant", seat_id=again.seat_id, tenant_id=again.tenant_id)
                        self._local(resp.error("ERR this connection's seat now has a tenant: reconnect to reach its Valkey"))
                        self.closed = True
                        return
                    self._identified(again)
        spec = self.gw.table.lookup(args)
        ident = self.ident or Identity(seat_id="", tenant_id="", role="worker", source="none")
        decision = self.gw.rules.decide(ident, args, spec) if mode != "off" else Decision(True)
        command = spec.name if spec else name
        groups: Optional[Dict[str, List[bytes]]] = None
        if name in _PUBSUB_COMMANDS:
            groups = self._subscription_groups(name, args)
            link, kind, reason = (self._primary(), KEYED, "") if groups is not None else \
                (None, KEYED, "a channel this connection cannot reach")
        else:
            link, kind, reason = self._route(args)
        if decision.allowed and link is None:
            decision = Decision(False, f"{command}: {reason}", f"cross-plane {command}")
        if not decision.allowed:
            self.gw.refusals.record(self.ident, command, decision, mode)
            if mode == "enforce" or link is None:
                if self.in_multi:
                    self.multi_dirty = True
                self._local(resp.error(f"NOPERM {decision.reason}"))
                return
        assert link is not None

        if name == "xadd" and mode != "off" and self.ident is not None and not self._fleet() and len(args) > 1 \
                and parse_worker_stream(redis_text(args[1])) is not None:
            # Dispatch to a worker: the receiver learns who sent it from this, not from the envelope.
            args = stamp_xadd(args, DispatchStamp(self.ident.tenant_id, self.ident.seat_id, self.ident.role))

        if name == "multi" and not self.in_multi:
            self.in_multi, self.multi_dirty, self.multi_held = True, False, []
            self._local(resp.simple("OK"))
            bind = self.watch_link or (None if self.gw.split else PLATFORM_LINK)
            if bind is not None:
                await self._bind_multi(bind)
            return
        if name in ("exec", "discard") and self.in_multi:
            await self._end_multi(name, args)
            return
        if name == "reset":
            await self._reset(args)
            return
        if self.in_multi:
            if name == "multi":
                self._local(resp.error("ERR MULTI calls can not be nested"))
                return
            keyless = kind in (KEYLESS, EVERY)
            if self.multi_link is None and keyless:
                # A keyless command does not name the plane: it waits for the command that does.
                self.multi_held.append(args)
                self._local(resp.simple("QUEUED"))
                return
            if self.multi_link is None:
                await self._bind_multi(link)
            elif not keyless and link != self.multi_link:
                decision = Decision(False, f"{command} is on another plane than its transaction", f"cross-plane {command}")
                self.gw.refusals.record(self.ident, command, decision, mode)
                self.multi_dirty = True
                self._local(resp.error(f"NOPERM {decision.reason}"))
                return
            await self._forward(args, _UP, self.multi_link or link)
            return
        if name == "watch":
            if self.watch_link is not None and self.watch_link != link:
                decision = Decision(False, "WATCH of keys on another plane than the keys it watches already",
                                    "cross-plane watch")
                self.gw.refusals.record(self.ident, command, decision, mode)
                self._local(resp.error(f"NOPERM {decision.reason}"))
                return
            self.watch_link = link
        elif name == "unwatch":
            link, self.watch_link = self.watch_link or link, None
        if name in _PUBSUB_COMMANDS:
            assert groups is not None
            await self._subscription(name, args, groups)
            return
        if (name == "script" and sub == "load" and len(args) == 3 and TENANT_LINK not in self.links
                and self.gw.front.enabled and self._link_tenant() and not self.gw.front.is_awake(self._link_tenant())):
            # A sleeping tenant Valkey loads no script: its SHA is the answer, and an EVALSHA after
            # its wake that finds the script missing loads it there. Nothing wakes for a SCRIPT LOAD.
            self._local(resp.bulk(hashlib.sha1(args[2]).hexdigest().encode()))
            return
        if kind == EVERY and self.gw.split:
            for i, every in enumerate(self._every_links()):
                await self._forward(args, _UP if i == 0 else _SWALLOW, every)
            return
        await self._forward(args, _UP, link)

    async def _bind_multi(self, link: str) -> None:
        """The transaction runs on ``link``: its MULTI (answered already) and the keyless commands it held go there."""
        self.multi_link = link
        for held in [[b"MULTI"], *self.multi_held]:
            await self._forward(held, _SWALLOW, link)
        self.multi_held = []

    async def _end_multi(self, name: str, args: List[bytes]) -> None:
        """EXEC or DISCARD: upstream on the transaction's link, or answered here when nothing went up."""
        dirty, bound = self.multi_dirty, self.multi_link
        self.in_multi, self.multi_dirty, self.watch_link = False, False, None
        abort = resp.error("EXECABORT Transaction discarded because of previous errors.")
        if bound is None and (dirty or name == "discard"):
            self.multi_held = []
            self._local(abort if dirty else resp.simple("OK"))
            return
        if bound is None:
            # Only keyless commands: the transaction runs on the seat's own Valkey.
            await self._bind_multi(self._primary())
            bound = self.multi_link
        self.multi_link = None
        assert bound is not None
        if dirty:
            await self._forward([b"DISCARD"], _SWALLOW, bound)
            self._local(abort)
            return
        await self._forward(args, _UP, bound)

    async def _reset(self, args: List[bytes]) -> None:
        """RESET ends the transaction, every WATCH and subscription: on each open upstream, then re-authenticated.

        The primary's reply is the client's; a RESET drops the upstream's AUTH
        and database, so the gateway's own setup follows it, swallowed.
        """
        self.in_multi, self.multi_dirty, self.multi_link, self.multi_held, self.watch_link = False, False, None, [], None
        self.subscribed, self.resp3 = False, False
        self.sub_counts.clear()
        self.subs.clear()
        self._unpark()
        primary = self._primary()
        links = [primary] + [link for link in self.links if link != primary]
        for link in links:
            await self._forward(args, _UP if link == primary else _SWALLOW, link)
            upstream = self.gw.upstream if link == PLATFORM_LINK else self.gw.tenant_upstream(self._link_tenant())
            for setup in upstream.setup_commands():
                await self._forward(setup, _SWALLOW, link)

    async def _subscription(self, name: str, args: List[bytes], groups: Dict[str, List[bytes]]) -> None:
        """(Un)subscribe on each link its channels or patterns are on."""
        subscribing = name.endswith("subscribe") and not name.endswith("unsubscribe")
        if self._parks_at_once(groups):
            # Its Valkey sleeps: the gateway keeps the names and confirms them itself. Nothing wakes for a listener.
            self._local(local_reply(self.subs, name, groups[TENANT_LINK], resp3=self.resp3))
            if not self.resp3:
                self.subscribed = bool(self.subs.total())
            if self.subs and not self.parked:
                self.parked = True
                self.gw.front.note_parked(self)
            elif not self.subs:
                self._unpark()
            return
        for i, (link, channels) in enumerate(groups.items()):
            if link == TENANT_LINK:
                self.subs.apply(name, channels)
            cmd = [args[0], *channels]
            if self.resp3:
                # RESP3: (un)subscribe confirmations are pushes; they take no reply slot.
                await self._forward(cmd, None, link)
            elif subscribing and not self.subscribed:
                await self._forward(cmd, _PUBSUB if i == 0 else None, link)
            else:
                await self._forward(cmd, _UP if i == 0 else None, link)

    async def _auth(self, user: str, password: str) -> bytes:
        if self.mode == "off":
            return resp.simple("OK")
        loop = asyncio.get_running_loop()
        ident = await loop.run_in_executor(None, self.gw.auth.authenticate, user, password)
        if ident is None:
            logger.warning("valkey_gateway_auth_refused", user=user)
            return resp.error("WRONGPASS invalid username-password pair or user is disabled.")
        if self.gw.split and self.links and self.ident is not None and ident.tenant_id != self.ident.tenant_id:
            # Its open connections are another plane's: a new tenant needs a new connection.
            logger.warning("valkey_gateway_reauth_other_tenant_refused", seat_id=ident.seat_id)
            return resp.error("WRONGPASS this connection already serves another tenant")
        if not self.gw.owns(ident.tenant_id):
            # Another gateway process serves this tenant: the parent places the client's next connection there.
            logger.warning("valkey_gateway_login_not_this_process", seat_id=ident.seat_id, tenant_id=ident.tenant_id,
                           **self.gw._process_fields())
            self.closed = True
            return resp.error("ERR this connection is on another gateway process than its login's tenant: reconnect")
        self.password = password
        self._identified(ident)
        logger.info("valkey_gateway_authenticated", seat_id=ident.seat_id, tenant_id=ident.tenant_id,
                    role=ident.role, source=ident.source)
        return resp.simple("OK")

    async def _hello(self, args: List[bytes]) -> None:
        credentials = _credentials(args)
        if credentials == _SYNTAX:
            self._local(resp.error("ERR syntax error"))
            return
        if credentials is not None:
            reply = await self._auth(*credentials)
            if reply.startswith(b"-"):
                self._local(reply)
                return
        upper = [a.upper() for a in args]
        if b"SETNAME" in upper:
            j = upper.index(b"SETNAME")
            if j + 1 < len(args):
                self.name = args[j + 1]
        if self.ident is None and self.mode == "enforce":
            self._local(resp.error("NOAUTH HELLO must be called with the client already authenticated."))
            return
        if len(args) >= 2 and args[1] == b"3":
            protocol = args[:2]
        else:
            protocol = None
        primary = self._primary()
        await self._forward(args[:2] if len(args) >= 2 else args, _UP, primary)
        if protocol is not None:
            self.resp3 = True
            for link, (_reader, writer) in self.links.items():
                if link != primary:
                    # The other upstream speaks the same protocol; its answer is the gateway's.
                    writer.write(resp.encode_command(protocol))
                    self.pending.append([_SWALLOW, link, b""])

    # --- upstream side ---

    async def _pump(self, link: str) -> None:
        reader = self.links[link][0]
        parser = resp.reply_parser()
        try:
            while True:
                data = await reader.read(65536)
                if not data:
                    break
                parser.feed(data)
                for raw, is_push in parser.replies():
                    if self._barrier is not None and link == TENANT_LINK and self._barrier[0] in raw:
                        self._barrier[1].set()  # the park's own PING: everything sent before it has been passed on
                        continue
                    if is_push or self.subscribed:
                        self._frame(link, raw)
                    else:
                        self.buffers[link].append(raw)
                self._drain()
                self.pending_changed.set()
                await self.client_w.drain()
        except (ConnectionError, asyncio.IncompleteReadError, resp.ProtocolError) as exc:
            logger.warning("valkey_gateway_upstream_error", error=str(exc), link=link)
        except asyncio.CancelledError:
            raise
        finally:
            if not self.closed and asyncio.current_task() not in self._detached:
                # An upstream went away: end the client's read loop too.
                self.closed = True
                self.client_r.feed_eof()

    def _drain(self) -> None:
        """Hand the client every reply whose turn has come, in command order."""
        while self.pending:
            slot = self.pending[0]
            kind, link, payload = slot
            if kind == _LOCAL:
                self.pending.popleft()
                self._write(payload)
                continue
            if link is None or not self.buffers[link]:
                break  # a held MULTI, or a reply still on its way
            raw = self.buffers[link].popleft()
            self.pending.popleft()
            if kind == _SWALLOW:
                continue
            if kind == _PUBSUB:
                self._frame(link, raw)
                # Replies from here on are pub/sub frames, on every link.
                self.subscribed = True
                for other, buffered in self.buffers.items():
                    while buffered:
                        self._frame(other, buffered.popleft())
                return
            self._write(raw)
        if not self.pending:
            for buffered in self.buffers.values():
                while buffered:
                    self._write(buffered.popleft())  # an unsolicited reply: pass it on

    def _frame(self, link: str, raw: bytes) -> None:
        """A pub/sub frame or push: a (un)subscribe confirmation carries the count over every link."""
        confirmation = _confirmation(raw)
        if confirmation is not None:
            kind, channel, count = confirmation
            self.sub_counts[link] = count
            if self._restoring and link == TENANT_LINK:
                # A restore's subscribe: the client was told when it subscribed.
                self._restoring -= 1
                if not self._restoring:
                    self._restored.set()
                return
            total = sum(self.sub_counts.values())
            if len(self.sub_counts) > 1:
                raw = encode_confirmation(raw[:1], kind, channel, total)
            if self.subscribed and kind.endswith(b"unsubscribe") and total == 0:
                self.subscribed = False
        self._write(raw)

    async def _recheck(self) -> None:
        loop = asyncio.get_running_loop()
        while not self.closed:
            await asyncio.sleep(self.gw.config.recheck_seconds)
            ident = self.ident
            if ident is None or ident.source == "claim":
                continue
            valid = await loop.run_in_executor(None, self.gw.auth.still_valid, ident, self.password)
            if not valid:
                logger.warning("valkey_gateway_lease_revoked", seat_id=ident.seat_id, tenant_id=ident.tenant_id)
                self.closed = True
                # Aborted, not closed: a client that stopped reading (a seat paused or stopped mid-reply)
                # would hold a closed connection's unsent replies, and this session with them, for minutes.
                self.client_w.transport.abort()
                await self._close()
                return

    async def _close(self) -> None:
        self.closed = True
        self.gw.front.link_closed(self)
        self.gw.front.forget_parked(self)
        for w in [w for _r, w in self.links.values()] + [self.client_w]:
            try:
                w.close()
            except Exception as exc:
                logger.debug("valkey_gateway_close_failed", error=str(exc))


_SYNTAX = "syntax"


def _credentials(args: List[bytes]) -> Any:
    """``(user, password)`` from ``AUTH [user] password`` or ``HELLO … AUTH user password``;
    None when HELLO carries no AUTH; ``_SYNTAX`` when its AUTH is incomplete."""
    if args[0].lower() == b"auth":
        user, password = (args[1], args[2]) if len(args) >= 3 else (b"", args[1] if len(args) > 1 else b"")
        return user.decode(errors="replace"), password.decode(errors="replace")
    upper = [a.upper() for a in args]
    if b"AUTH" not in upper:
        return None
    i = upper.index(b"AUTH")
    if i + 2 >= len(args):
        return _SYNTAX
    return args[i + 1].decode(errors="replace"), args[i + 2].decode(errors="replace")


_CONFIRMATIONS = (b"subscribe", b"unsubscribe", b"psubscribe", b"punsubscribe", b"ssubscribe", b"sunsubscribe")


def _confirmation(raw: bytes) -> Optional[Tuple[bytes, Optional[bytes], int]]:
    """``(kind, channel, count)`` of a (un)subscribe confirmation; None for any other frame."""
    if b"subscribe" not in raw[:40].lower():
        return None
    try:
        value = resp.parse_value(raw)
    except Exception:
        return None
    if not (isinstance(value, list) and len(value) == 3 and isinstance(value[2], int)
            and isinstance(value[0], bytes) and value[0].lower() in _CONFIRMATIONS):
        return None
    return value[0], value[1], value[2]


class Gateway:
    def __init__(self, config: GatewayConfig, *, url_for_tenant: Optional[Callable[[str], str]] = None) -> None:
        """The host agent's hand-off (``config.tenant_valkey_dir``) names each tenant's Valkey on this host; a
        tenant without one is refused, and on a test stack is on its test instance. ``url_for_tenant``
        replaces the hand-off (a test's own resolver)."""
        from motet.core.distributed.plane_router import same_valkey
        from motet.core.valkey_gateway.handoff import HandoffUrls

        self.config = config
        self.upstream = Upstream.from_url(config.upstream_url)
        self.split = bool(config.tenant_valkey_dir) or bool(url_for_tenant) or (
            bool(config.test_instance_url) and not same_valkey(config.test_instance_url, config.upstream_url))
        handoff = HandoffUrls(config.tenant_valkey_dir) if config.tenant_valkey_dir else None
        if url_for_tenant is None:
            url_for_tenant = (lambda tid: self._from_handoff(handoff, tid)) if handoff is not None else (
                lambda _tenant_id: config.test_instance_url)
        self._url_for_tenant = url_for_tenant
        self.sessions: Set[Session] = set()
        self.front = TenantFront(self, handoff, wake_timeout=config.wake_timeout_seconds,
                                 activity_seconds=config.activity_seconds)
        self._same_valkey = same_valkey
        self._tenant_upstreams: Dict[str, Upstream] = {}
        self.auth = Authenticator(config.mode, tenant_password=self.tenant_password if self.split else None)
        self.rules = RuleEngine(script_allowlist=config.script_allowlist, may_dispatch_to=_may_dispatch_to)
        self.table = CommandTable({})
        self.refusals = RefusalLog()
        self._server: Optional[asyncio.base_events.Server] = None
        self._fleet_server: Optional[asyncio.base_events.Server] = None
        # The connections handed to this process (``adopt``), while they are served.
        self._adopted: Set["asyncio.Task[None]"] = set()
        # One of several processes: the tenants the parent placed here (``own``), with the number of the last
        # message that did (``seq``), its sessions by tenant, and its line to the parent (``ChildServer``).
        # None while this process is the host's only one: it serves every tenant.
        self.owned: Optional[Dict[str, int]] = {} if config.processes > 1 else None
        self.by_tenant: Dict[str, Set["Session"]] = {}
        # Connections handed here for a tenant whose session is not in ``by_tenant`` yet.
        self._arriving: Dict[str, int] = {}
        self.placement: Optional[Placement] = None
        # One of several processes: each tenant's round trips since the process last reported its load.
        self.round_trips_by_tenant: Optional[Dict[str, int]] = {} if config.processes > 1 else None

    def owns(self, tenant_id: str) -> bool:
        """Whether this process serves ``tenant_id``: always as the host's only one, and a connection with no
        tenant on any process; otherwise the tenants the parent placed here."""
        return self.owned is None or not tenant_id or tenant_id in self.owned

    def own(self, tenant_id: str, seq: int) -> None:
        """The parent placed ``tenant_id`` here (message ``seq``): this process serves it from now."""
        if self.owned is not None and tenant_id:
            self.owned[tenant_id] = seq

    def track(self, session: "Session", tenant_id: str) -> None:
        """``session`` serves ``tenant_id`` from now (handed for it, or logged in to it)."""
        if self.owned is None:
            return
        old = session._tenant_key
        if old == tenant_id:
            return
        session._tenant_key = tenant_id
        if tenant_id:
            self.by_tenant.setdefault(tenant_id, set()).add(session)
        self._untrack(session, old)

    def _untrack(self, session: "Session", tenant_id: str) -> None:
        sessions = self.by_tenant.get(tenant_id)
        if sessions is None:
            return
        sessions.discard(session)
        if not sessions:
            del self.by_tenant[tenant_id]
            self.maybe_idle(tenant_id)

    def maybe_idle(self, tenant_id: str) -> None:
        """Tell the parent ``tenant_id`` holds nothing here (no session, none arriving, no quiesce)."""
        if (self.placement is not None and self.owned is not None and tenant_id in self.owned
                and not self.by_tenant.get(tenant_id) and not self._arriving.get(tenant_id)
                and tenant_id not in self.front.quiescing):
            self.placement.idle(tenant_id)

    def drop(self, tenant_id: str, seq: Optional[int] = None) -> int:
        """``tenant_id`` is no longer this process's: end its sessions and forget what was kept for it.

        ``seq``: only when no message placed it here since (the parent's
        answer to ``idle``). The number of sessions closed.
        """
        if self.owned is None or tenant_id not in self.owned:
            return 0
        if seq is not None and self.owned[tenant_id] != seq:
            return 0
        del self.owned[tenant_id]
        sessions = list(self.by_tenant.pop(tenant_id, ()))
        for session in sessions:
            session._tenant_key = ""
            session.close_client()
        self.front.drop(tenant_id)
        return len(sessions)

    def _from_handoff(self, handoff: Any, tenant_id: str) -> str:
        """A tenant's Valkey from the hand-off; a test stack's tenant without one is on the test instance."""
        from motet.core.valkey_gateway.handoff import TenantValkeyAbsent, TenantValkeyAsleep

        try:
            return str(handoff(tenant_id))
        except TenantValkeyAsleep:
            raise
        except TenantValkeyAbsent:
            if self.config.test_instance_url:
                return self.config.test_instance_url
            raise

    def tenant_url(self, tenant_id: str) -> str:
        """The URL of ``tenant_id``'s Valkey."""
        return self._url_for_tenant(tenant_id)

    def tenant_password(self, tenant_id: str) -> str:
        """The password this gateway reaches ``tenant_id``'s Valkey with (asleep too); "" when none runs here."""
        from motet.core.valkey_gateway.handoff import TenantValkeyAbsent

        if self.front.handoff is not None:
            entry = self.front.handoff.entry(tenant_id)
            if not entry.password:
                # A Valkey that started within the cache window: the file is the truth.
                entry = self.front.handoff.entry(tenant_id, fresh=True)
            return entry.password
        try:
            url = self.tenant_url(tenant_id)
        except TenantValkeyAbsent:
            return ""
        password = urlsplit(url).password if url else None
        return unquote(password) if password else ""

    def same_tenant_valkey(self, a: str, b: str) -> bool:
        """Whether two tenants' keys live in the same Valkey (never, when either has none on this host)."""
        from motet.core.valkey_gateway.handoff import TenantValkeyAbsent

        try:
            return self._same_valkey(self.tenant_url(a), self.tenant_url(b))
        except TenantValkeyAbsent:
            return False

    def tenant_upstream(self, tenant_id: str) -> Upstream:
        """The upstream of ``tenant_id``'s Valkey."""
        url = self.tenant_url(tenant_id)
        if url not in self._tenant_upstreams:
            self._tenant_upstreams[url] = Upstream.from_url(url)
        return self._tenant_upstreams[url]

    async def load_command_table(self) -> None:
        reader, writer = await self.upstream.open()
        try:
            writer.write(resp.encode_command([b"COMMAND"]))
            await writer.drain()
            parser = resp.reply_parser()
            while True:
                data = await reader.read(1 << 20)
                if not data:
                    raise ConnectionError("upstream closed while sending COMMAND")
                parser.feed(data)
                for raw, _ in parser.replies():
                    self.table = CommandTable.from_command_reply(resp.parse_value(raw))
                    logger.info("valkey_gateway_command_table_loaded", commands=len(self.table))
                    return
        finally:
            writer.close()

    async def start(self) -> None:
        await self.load_command_table()
        self._server = await asyncio.start_server(self._session, self.config.listen_host, self.config.listen_port)
        logger.info("valkey_gateway_listening", host=self.config.listen_host, port=self.config.listen_port,
                    mode=self.config.mode, upstream_host=self.upstream.host, upstream_db=self.upstream.db)
        if self.config.control_socket:
            await self.front.serve_control(self.config.control_socket)
        if self.config.fleet_listen_host:
            self._fleet_server = await asyncio.start_server(
                self._session, self.config.fleet_listen_host, self.config.fleet_listen_port)
            logger.info("valkey_gateway_fleet_listening", host=self.config.fleet_listen_host,
                        port=self.config.fleet_listen_port)

    @property
    def port(self) -> int:
        assert self._server is not None
        return self._server.sockets[0].getsockname()[1]

    async def serve_forever(self) -> None:
        await self.start()
        background = self.background()
        try:
            assert self._server is not None
            await self._server.serve_forever()
        finally:
            for task in background:
                task.cancel()

    def background(self) -> List["asyncio.Task[None]"]:
        """Start what runs beside the sessions: the summary line, and the front's flush when tenant Valkeys sleep."""
        tasks = [asyncio.create_task(self._summaries())]
        if self.front.enabled:
            tasks.append(asyncio.create_task(self.front.run_flush()))
        return tasks

    def adopt(self, sock: socket.socket, initial: bytes = b"", tenant_id: str = "") -> None:
        """Serve a connection another process accepted; ``initial`` is what that process read of it, and
        ``tenant_id`` the tenant its login named there.

        It counts as the tenant's from here, before its session starts: another of the tenant's connections
        ending in between does not report the tenant idle, which would close this one.
        """
        if tenant_id:
            self._arriving[tenant_id] = self._arriving.get(tenant_id, 0) + 1
        task = asyncio.create_task(self._adopt(sock, initial, tenant_id))
        self._adopted.add(task)
        task.add_done_callback(self._adopted.discard)

    def _arrived(self, tenant_id: str) -> None:
        """A handed connection of ``tenant_id`` has its session, or never gets one."""
        left = self._arriving.get(tenant_id, 0) - 1
        if left > 0:
            self._arriving[tenant_id] = left
        else:
            self._arriving.pop(tenant_id, None)

    async def _adopt(self, sock: socket.socket, initial: bytes, tenant_id: str) -> None:
        try:
            reader, writer = await asyncio.open_connection(sock=sock)
        except OSError as exc:
            logger.warning("valkey_gateway_adopt_failed", error=str(exc))
            sock.close()
            self._arrived(tenant_id)
            self.maybe_idle(tenant_id)
            return
        await self._session(reader, writer, initial, tenant_id, handed=True)

    async def close(self) -> None:
        """Stop listening, end every session and wait for their connections to close."""
        await self.front.close()
        servers = [s for s in (self._server, self._fleet_server) if s is not None]
        for server in servers:
            server.close()
        for session in list(self.sessions):
            session.close_client()
        for server in servers:
            await wait_server_closed(server, "sessions")
        if self._adopted:
            _done, pending = await asyncio.wait(self._adopted, timeout=SERVER_CLOSE_WAIT_S)
            for task in pending:
                task.cancel()

    async def _session(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
                       initial: bytes = b"", tenant_id: str = "", handed: bool = False) -> None:
        session = Session(self, reader, writer, initial)
        self.sessions.add(session)
        self.track(session, tenant_id)
        if handed:
            self._arrived(tenant_id)
        try:
            await session.run()
        finally:
            self.sessions.discard(session)
            self._untrack(session, session._tenant_key)

    async def _summaries(self) -> None:
        while True:
            await asyncio.sleep(self.config.summary_seconds)
            logger.info("valkey_gateway_summary", mode=self.config.mode, **self._process_fields(),
                        **self._tenant_fields(), **self.refusals.summary())

    def _process_fields(self) -> Dict[str, int]:
        """Which gateway process writes a line, when the host runs several."""
        if self.config.processes <= 1:
            return {}
        return {"process": self.config.process_index, "processes": self.config.processes}

    def _tenant_fields(self) -> Dict[str, int]:
        """How many tenants a process of several serves, for its summary line."""
        return {} if self.owned is None else {"tenants": len(self.owned)}


_DISPATCH_CACHE: Dict[Tuple[str, str], Tuple[float, bool]] = {}
_DISPATCH_TTL_SECONDS = 30.0


def _cached_lookup(cache: Dict[Tuple[str, str], Tuple[float, bool]], key: Tuple[str, str],
                   lookup: Any, event: str) -> bool:
    """``lookup(*key)`` cached for 30 s; a lookup that fails refuses (and is logged as ``event``)."""
    now = time.monotonic()
    hit = cache.get(key)
    if hit and now - hit[0] < _DISPATCH_TTL_SECONDS:
        return hit[1]
    try:
        allowed = bool(lookup(*key))
    except Exception as exc:
        logger.warning(event, key=key[1], error=str(exc))
        allowed = False
    if len(cache) > 10000:
        cache.clear()
    cache[key] = (now, allowed)
    return allowed


def _may_dispatch_to(tenant_id: str, worker_id: str) -> bool:
    """``_lookup_dispatch``, cached (it reads the roster and the seat registry)."""
    return _cached_lookup(_DISPATCH_CACHE, (tenant_id, worker_id), _lookup_dispatch,
                          "valkey_gateway_dispatch_lookup_failed")


def _lookup_dispatch(tenant_id: str, worker_id: str) -> bool:
    """A seat may XADD to the streams of its own tenant's workers and to the platform role's lane streams.

    The target's tenant is the platform's record of it (its seat record),
    never only the worker's own roster claim: a worker with no record is
    refused. A platform member's own stream is not the role's:
    a seat addresses the role, never a member.
    """
    from motet.core.workers.worker_utils import PLATFORM_TARGET

    if worker_id == PLATFORM_TARGET:
        return True
    from motet.core.distributed.worker_readiness import get_readiness_service
    from motet.core.distributed.worker_tenancy import record_tenant, routing_tenant

    if record_tenant(worker_id) is None:
        return False
    info = get_readiness_service().get_worker_info(worker_id, tenant_id)
    return routing_tenant(worker_id, getattr(info, "assigned_tenant_id", None) if info else None) == tenant_id


__all__ = ["Gateway", "GatewayConfig", "MAX_PROCESSES", "MODES", "Placement", "TRAFFIC_KINDS", "Upstream", "traffic_kind"]
