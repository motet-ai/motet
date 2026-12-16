"""
Motet - Device relay: the public door devices and their tenant's broker seat meet at

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-30

Description:
    A host process beside the Valkey gateway, on its own TLS port, shared by
    every tenant. A device dials it with its device token on that public
    port; its tenant's device broker seat dials it with its seat lease on
    the relay's internal broker port (plain TCP on the platform network,
    as seats reach the gateway), which takes no device. The relay checks both
    against the platform's records, then splices each device to its
    tenant's broker as a channel on the broker's one connection
    (``motet_sdk.link.relay``). What they say travels inside their Noise
    session, so the relay can misroute a frame but never read or forge one.

    - The tenant of a device or a broker comes from the platform's record
      (the device registry, the seat registry), never from what it sends.
      A broker gets channels only for its own tenant's devices, and DATA on
      a channel goes only to that channel's device.
    - A device stays connected while its broker is away (released): it is
      told ``DETACHED`` and attached again when the broker returns. The
      relay pings idle devices and drops one that stops answering.
    - It records which of a person's devices are connected (``record``:
      added on connect, refreshed for every device each ping round, removed
      when it goes), which decides the device tools a turn shows.
    - It reads no tenant data, holds no lease and wakes nothing.

    Its certificate (``tls_cert``, e.g. the stack's Let's Encrypt one): a
    relay started before the files exist waits for them before it listens,
    and a renewed certificate is loaded for new connections at the next
    ping round, without dropping the devices connected.

    A device's hello names ``relay.DEVICE_PROTOCOL``; a device that names
    another is told to update the motet CLI. A broker seat's may name any in
    ``relay.SEAT_PROTOCOLS`` (the one a seat on an older guest sends until
    it restarts).

    A device's welcome carries its next token (JSON ``token``): the
    authenticator (the device registry's ``connect``) hands one out at each
    accepted connect, and the device connects with it next time.

    Limits: a hello must arrive within ``hello_timeout_seconds``; payloads
    are capped by the protocol; an address with too many failed
    authentications in a minute is refused without checking; a tenant has
    at most ``max_devices_per_tenant`` connected devices.

Dependencies:
    - motet_sdk.link.relay: the outer protocol (frames, hello, channels, host:port)
    - motet.core.devices.registry: ``DeviceConnection`` / ``DeviceIdentity``, what a device token is
    - asyncio / ssl (stdlib): the listeners

Usage:
    relay = DeviceRelay(RelayConfig.from_env(), authenticate_device=..., authenticate_broker=...)
    await relay.serve_forever()

    # Tests: any free ports
    relay = DeviceRelay(RelayConfig(host="127.0.0.1", port=0, broker_host="127.0.0.1", broker_port=0), ...)
    await relay.start()          # relay.port, relay.broker_port are the ports bound

Notes:
    - Two listeners, each taking one hello: devices on ``port`` (TLS when
      ``tls_cert`` is set), broker seats on ``broker_port``.
    - A connection that ends badly (a reset, a broken frame) is logged at
      info with its ``error_type`` and cleaned up like a clean end.
    - The two authenticators are injected: ``identity.py`` builds them on
      the device and seat registries; tests pass fakes.
    - One broker connection per tenant per relay; a second one for the same
      tenant replaces the first (its channels detach and attach to the new
      one).
"""

from __future__ import annotations

import asyncio
import os
import socket
import ssl
import time
from collections import defaultdict, deque
from dataclasses import dataclass, field
from typing import Awaitable, Callable, Deque, Dict, List, Optional

import structlog

from motet.core.devices.registry import DeviceConnection, DeviceIdentity
from motet_sdk.link import relay as proto

logger = structlog.get_logger(__name__)

ENV_LISTEN = "MOTET_DEVICE_RELAY_LISTEN"
ENV_BROKER_LISTEN = "MOTET_DEVICE_RELAY_BROKER_LISTEN"


@dataclass(frozen=True)
class BrokerIdentity:
    """What the seat registry says a broker seat's lease is."""

    seat_id: str
    tenant_id: str


DeviceAuth = Callable[[str, str], Awaitable[Optional[DeviceConnection]]]
BrokerAuth = Callable[[str, str], Awaitable[Optional[BrokerIdentity]]]
# (devices, connected): told which devices are connected (each ping round too) or have gone.
Recorder = Callable[[List[DeviceIdentity], bool], Awaitable[None]]


@dataclass(frozen=True, kw_only=True)
class RelayConfig:
    """Where and how the relay listens: devices on the public port, broker seats on the broker port (0: any free one)."""

    port: int
    broker_port: int
    host: str = "0.0.0.0"
    broker_host: str = "0.0.0.0"
    tls_cert: str = ""
    tls_key: str = ""
    relay_id: str = ""
    hello_timeout_seconds: float = 10.0
    ping_interval_seconds: float = 30.0
    missed_pings: int = 3
    failed_auth_per_minute: int = 10
    max_devices_per_tenant: int = 1000
    # How often a relay waiting for its certificate looks again.
    certificate_wait_seconds: float = 30.0

    @classmethod
    def from_env(cls) -> "RelayConfig":
        """The config from ``MOTET_DEVICE_RELAY_*``.

        Raises:
            ValueError: A listen address is not ``host:port``.
        """
        host, port = proto.parse_host_port(os.environ.get(ENV_LISTEN, "0.0.0.0:6393"), what=ENV_LISTEN)
        broker_host, broker_port = proto.parse_host_port(os.environ.get(ENV_BROKER_LISTEN, "0.0.0.0:6394"),
                                                         what=ENV_BROKER_LISTEN)
        return cls(
            broker_host=broker_host,
            broker_port=broker_port,
            host=host,
            port=port,
            tls_cert=os.environ.get("MOTET_DEVICE_RELAY_TLS_CERT", ""),
            tls_key=os.environ.get("MOTET_DEVICE_RELAY_TLS_KEY", ""),
            relay_id=os.environ.get("MOTET_DEVICE_RELAY_ID") or socket.gethostname(),
            hello_timeout_seconds=float(os.environ.get("MOTET_DEVICE_RELAY_HELLO_TIMEOUT_SECONDS", "10")),
            ping_interval_seconds=float(os.environ.get("MOTET_DEVICE_RELAY_PING_SECONDS", "30")),
            certificate_wait_seconds=float(os.environ.get("MOTET_DEVICE_RELAY_CERTIFICATE_WAIT_SECONDS", "30")),
            max_devices_per_tenant=int(os.environ.get("MOTET_DEVICE_RELAY_MAX_DEVICES_PER_TENANT", "1000")),
        )

    def ssl_context(self) -> Optional[ssl.SSLContext]:
        if not self.tls_cert:
            return None
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(self.tls_cert, self.tls_key or None)
        return ctx


@dataclass(eq=False)
class _Conn:
    """One accepted connection; its frames go out whole (``FrameWriter``)."""

    writer: asyncio.StreamWriter
    frames: proto.FrameWriter = field(init=False)

    def __post_init__(self) -> None:
        self.frames = proto.FrameWriter(self.writer)

    def close(self) -> None:
        self.frames.close()


@dataclass(eq=False)
class _Device(_Conn):
    identity: Optional[DeviceIdentity] = None
    channel: Optional[int] = None
    broker: Optional["_Broker"] = None
    last_seen: float = field(default_factory=time.monotonic)


@dataclass(eq=False)
class _Broker(_Conn):
    identity: Optional[BrokerIdentity] = None
    channels: Dict[int, _Device] = field(default_factory=dict)


class DeviceRelay:
    """The relay process: devices and broker seats meet here, per tenant."""

    def __init__(self, config: RelayConfig, *, authenticate_device: DeviceAuth, authenticate_broker: BrokerAuth,
                 record: Optional[Recorder] = None) -> None:
        self.config = config
        self._auth_device = authenticate_device
        self._auth_broker = authenticate_broker
        self._record = record
        self._devices: Dict[str, _Device] = {}
        self._brokers: Dict[str, _Broker] = {}
        self._next_channel = 0
        self._failures: Dict[str, Deque[float]] = defaultdict(deque)
        self._server: Optional[asyncio.base_events.Server] = None
        self._broker_server: Optional[asyncio.base_events.Server] = None
        self.port = 0
        self.broker_port = 0
        self._pinger: Optional[asyncio.Task] = None
        self._ssl: Optional[ssl.SSLContext] = None
        self._certificate: tuple = ()

    # --- listening ---

    async def start(self) -> int:
        """Listen on both ports; the public port bound. ``port`` and ``broker_port`` are the ports bound (0 picks one).

        With ``tls_cert`` set it first waits for the certificate files.
        """
        await self._wait_for_certificate()
        self._ssl = self.config.ssl_context()
        self._certificate = self._certificate_stamp()
        self._server = await asyncio.start_server(
            lambda r, w: self._handle(r, w, proto.HELLO_DEVICE), self.config.host, self.config.port, ssl=self._ssl)
        self._broker_server = await asyncio.start_server(
            lambda r, w: self._handle(r, w, proto.HELLO_BROKER), self.config.broker_host, self.config.broker_port)
        self.port = self._server.sockets[0].getsockname()[1]
        self.broker_port = self._broker_server.sockets[0].getsockname()[1]
        self._pinger = asyncio.ensure_future(self._ping_loop())
        logger.info("device_relay_listening", relay_id=self.config.relay_id, port=self.port,
                    tls=bool(self.config.tls_cert), broker_port=self.broker_port)
        return self.port

    def _certificate_files(self) -> List[str]:
        return [path for path in (self.config.tls_cert, self.config.tls_key) if path]

    def _certificate_stamp(self) -> tuple:
        """What the certificate files are now (through symlinks, as a renewal swaps them); () when one is missing."""
        try:
            return tuple((st.st_mtime_ns, st.st_size) for st in map(os.stat, self._certificate_files()))
        except OSError:
            return ()

    async def _wait_for_certificate(self) -> None:
        if not self.config.tls_cert:
            return
        waited = False
        while not self._certificate_stamp():
            if not waited:
                logger.warning("device_relay_waiting_for_certificate", files=self._certificate_files(),
                               check_seconds=self.config.certificate_wait_seconds)
                waited = True
            await asyncio.sleep(self.config.certificate_wait_seconds)
        if waited:
            logger.info("device_relay_certificate_found", files=self._certificate_files())

    def _reload_certificate_if_changed(self) -> None:
        """Load a renewed certificate into the listener's context: new connections get it, connected devices stay."""
        if self._ssl is None:
            return
        stamp = self._certificate_stamp()
        if not stamp or stamp == self._certificate:
            return
        try:
            self._ssl.load_cert_chain(self.config.tls_cert, self.config.tls_key or None)
        except (OSError, ssl.SSLError) as exc:  # half-written renewal: keep the loaded one, try next round
            logger.error("device_relay_certificate_reload_failed", error=str(exc), error_type=type(exc).__name__)
            return
        self._certificate = stamp
        logger.info("device_relay_certificate_reloaded", files=self._certificate_files())

    async def serve_forever(self) -> None:
        if self._server is None:
            await self.start()
        assert self._server is not None
        await self._server.serve_forever()

    async def close(self) -> None:
        if self._pinger is not None:
            self._pinger.cancel()
        for server in (self._server, self._broker_server):
            if server is not None:
                server.close()
        for conn in [*self._devices.values(), *self._brokers.values()]:
            conn.close()

    def snapshot(self) -> Dict[str, object]:
        """Counts for health and tests: connected devices, brokers, attached channels."""
        return {"devices": len(self._devices), "brokers": len(self._brokers),
                "attached": sum(len(b.channels) for b in self._brokers.values())}

    # --- one connection ---

    def _too_many_failures(self, address: str) -> bool:
        window = self._failures[address]
        cutoff = time.monotonic() - 60.0
        while window and window[0] < cutoff:
            window.popleft()
        return len(window) >= self.config.failed_auth_per_minute

    def _failed(self, address: str) -> None:
        self._failures[address].append(time.monotonic())

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, takes: int) -> None:
        """One connection on a listener that takes one hello: devices on the public port, brokers on the broker port."""
        peer = writer.get_extra_info("peername")
        address = str(peer[0]) if isinstance(peer, tuple) else "local"
        try:
            hello = await asyncio.wait_for(proto.read_frame(reader), self.config.hello_timeout_seconds)
        except (asyncio.TimeoutError, proto.RelayError):
            writer.close()
            return
        if hello is None:
            writer.close()
            return
        if self._too_many_failures(address):
            await self._refuse(writer, "too many failed attempts from this address; try again later")
            return
        try:
            body = hello.json()
        except ValueError:
            await self._refuse(writer, "a hello that is not JSON")
            return
        spoken = body.get("protocol")
        if hello.kind == proto.HELLO_DEVICE and spoken != proto.DEVICE_PROTOCOL:
            await self._refuse(writer, f"this relay speaks {proto.DEVICE_PROTOCOL}; update the motet CLI")
            return
        if hello.kind == proto.HELLO_BROKER and spoken not in proto.SEAT_PROTOCOLS:
            await self._refuse(writer, f"this relay speaks {proto.PROTOCOL}; update the motet CLI")
            return
        if hello.kind not in (proto.HELLO_DEVICE, proto.HELLO_BROKER):
            await self._refuse(writer, "the first frame must be a hello")
        elif hello.kind != takes:
            await self._refuse(writer, "this port does not take that hello; devices and broker seats dial different ports")
        elif hello.kind == proto.HELLO_DEVICE:
            await self._serve_device(reader, writer, body, address)
        else:
            await self._serve_broker(reader, writer, body, address)

    async def _refuse(self, writer: asyncio.StreamWriter, reason: str) -> None:
        frames = proto.FrameWriter(writer)
        try:
            await frames.send_json(proto.REFUSED, {"reason": reason})
        except (ConnectionError, OSError) as exc:
            logger.info("device_relay_refusal_not_delivered", reason=reason, error_type=type(exc).__name__)
        frames.close()

    # --- devices ---

    async def _serve_device(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, body: dict,
                            address: str) -> None:
        connection = await self._auth_device(str(body.get("token") or ""), str(body.get("device_id") or ""))
        if connection is None:
            self._failed(address)
            logger.warning("device_relay_device_refused", address=address, device_id=body.get("device_id"))
            await self._refuse(writer, "the device token is not valid for this device")
            return
        identity = connection.identity
        tenant_devices = sum(1 for d in self._devices.values() if d.identity and d.identity.tenant_id == identity.tenant_id)
        if tenant_devices >= self.config.max_devices_per_tenant and identity.device_id not in self._devices:
            await self._refuse(writer, "the organization has as many devices connected as it may")
            return
        device = _Device(writer=writer, identity=identity)
        previous = self._devices.get(identity.device_id)
        if previous is not None:
            # The newest connection of a device wins (a laptop that reconnected).
            await self._detach_device(previous, tell_broker=True)
            previous.close()
        self._devices[identity.device_id] = device
        await device.frames.send_json(proto.WELCOME, {"token": connection.next_token})
        await self._recorded([identity], True)
        logger.info("device_relay_device_connected", device_id=identity.device_id, tenant_id=identity.tenant_id)
        broker = self._brokers.get(identity.tenant_id)
        if broker is not None:
            await self._attach(broker, device)
        try:
            while True:
                frame = await proto.read_frame(reader)
                if frame is None:
                    break
                device.last_seen = time.monotonic()
                current = device.channel is not None and frame.channel == device.channel
                if frame.kind == proto.DATA and current and device.broker is not None:
                    await device.broker.frames.send(proto.DATA, frame.channel, frame.payload)
                elif frame.kind == proto.DETACHED and current:
                    # The device ended its session: tell the broker, then offer a fresh one.
                    broker = device.broker
                    await self._detach_device(device, tell_broker=True)
                    if broker is not None and self._brokers.get(identity.tenant_id) is broker:
                        await self._attach(broker, device)
        except (proto.RelayError, ConnectionError, OSError) as exc:
            logger.info("device_relay_device_connection_lost", device_id=identity.device_id, error=str(exc),
                        error_type=type(exc).__name__)
        finally:
            if self._devices.get(identity.device_id) is device:
                del self._devices[identity.device_id]
                await self._recorded([identity], False)
            await self._detach_device(device, tell_broker=True)
            device.close()
            logger.info("device_relay_device_disconnected", device_id=identity.device_id)

    async def _attach(self, broker: _Broker, device: _Device) -> None:
        assert device.identity is not None
        self._next_channel += 1
        channel = self._next_channel
        device.channel, device.broker = channel, broker
        broker.channels[channel] = device
        await broker.frames.send_json(proto.ATTACHED, {"device_id": device.identity.device_id,
                                                       "principal_id": device.identity.principal_id}, channel)
        await device.frames.send(proto.ATTACHED, channel)

    async def _detach_device(self, device: _Device, *, tell_broker: bool) -> None:
        broker, channel = device.broker, device.channel
        device.broker = device.channel = None
        if broker is None or channel is None:
            return
        broker.channels.pop(channel, None)
        if tell_broker:
            try:
                await broker.frames.send(proto.DETACHED, channel)
            except (ConnectionError, OSError) as exc:
                # The broker's own connection is going; its loop ends and releases the rest.
                logger.info("device_relay_detach_not_delivered", channel=channel,
                            device_id=device.identity.device_id if device.identity else "",
                            error_type=type(exc).__name__)

    # --- brokers ---

    async def _serve_broker(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, body: dict,
                            address: str) -> None:
        identity = await self._auth_broker(str(body.get("lease") or ""), str(body.get("seat_id") or ""))
        if identity is None:
            self._failed(address)
            logger.warning("device_relay_broker_refused", address=address, seat_id=body.get("seat_id"))
            await self._refuse(writer, "the lease is not a device broker seat's")
            return
        broker = _Broker(writer=writer, identity=identity)
        previous = self._brokers.get(identity.tenant_id)
        if previous is not None:
            await self._release_broker(previous)
            previous.close()
        self._brokers[identity.tenant_id] = broker
        await broker.frames.send(proto.WELCOME)
        logger.info("device_relay_broker_connected", seat_id=identity.seat_id, tenant_id=identity.tenant_id)
        for device in list(self._devices.values()):
            if device.identity and device.identity.tenant_id == identity.tenant_id and device.broker is None:
                await self._attach(broker, device)
        try:
            while True:
                frame = await proto.read_frame(reader)
                if frame is None:
                    break
                device = broker.channels.get(frame.channel)
                if device is None:
                    continue  # a channel this broker does not hold
                if frame.kind == proto.DATA:
                    await device.frames.send(proto.DATA, frame.channel, frame.payload)
                elif frame.kind == proto.DETACHED:
                    # The broker ended this device's session (it refused it, or is being released).
                    broker.channels.pop(frame.channel, None)
                    device.broker = device.channel = None
                    await device.frames.send(proto.DETACHED, frame.channel)
        except (proto.RelayError, ConnectionError, OSError) as exc:
            logger.info("device_relay_broker_connection_lost", seat_id=identity.seat_id, tenant_id=identity.tenant_id,
                        error=str(exc), error_type=type(exc).__name__)
        finally:
            if self._brokers.get(identity.tenant_id) is broker:
                del self._brokers[identity.tenant_id]
            await self._release_broker(broker)
            broker.close()
            logger.info("device_relay_broker_disconnected", seat_id=identity.seat_id, tenant_id=identity.tenant_id)

    async def _release_broker(self, broker: _Broker) -> None:
        """Every device of a broker that went away: told DETACHED, kept connected."""
        for channel, device in list(broker.channels.items()):
            broker.channels.pop(channel, None)
            device.broker = device.channel = None
            try:
                await device.frames.send(proto.DETACHED, channel)
            except (ConnectionError, OSError) as exc:
                # The device's own connection is going; its loop ends and forgets it.
                logger.info("device_relay_detach_not_delivered", channel=channel,
                            device_id=device.identity.device_id if device.identity else "",
                            error_type=type(exc).__name__)

    # --- liveness and records ---

    async def _ping_loop(self) -> None:
        interval = self.config.ping_interval_seconds
        while True:
            await asyncio.sleep(interval)
            self._reload_certificate_if_changed()
            cutoff = time.monotonic() - interval * self.config.missed_pings
            for device in list(self._devices.values()):
                if device.last_seen < cutoff:
                    logger.info("device_relay_device_silent", device_id=device.identity.device_id if device.identity else "")
                    device.close()
                    continue
                try:
                    await device.frames.send(proto.PING)
                except (ConnectionError, OSError) as exc:
                    logger.info("device_relay_ping_failed", device_id=device.identity.device_id if device.identity else "",
                                error_type=type(exc).__name__)
                    device.close()
            await self._recorded([d.identity for d in self._devices.values() if d.identity is not None], True)

    async def _recorded(self, identities: List[DeviceIdentity], connected: bool) -> None:
        if self._record is None or not identities:
            return
        try:
            await self._record(identities, connected)
        except Exception as exc:  # the relay keeps serving; the record decides which tools a turn shows
            logger.error("device_relay_record_failed", devices=len(identities), connected=connected, error=str(exc),
                         error_type=type(exc).__name__)


__all__ = ["BrokerIdentity", "DeviceRelay", "RelayConfig"]
