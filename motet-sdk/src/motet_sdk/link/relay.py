"""
Motet SDK - The device relay protocol: how a device and a broker seat reach each other.

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-28

Description:
    The platform's device relay is the public door. Devices and their
    tenant's device broker seat both dial it; it splices them and reads
    nothing of what they say, which travels inside their Noise session
    (``session``). This module is the relay's outer protocol, inside TLS:

    **Frame.** 1-byte type, 4-byte channel (big-endian), 4-byte payload
    length, payload; at most ``MAX_PAYLOAD`` bytes of payload.

    **Device.** It sends ``HELLO_DEVICE`` (JSON: device token, device id,
    protocol ``DEVICE_PROTOCOL``); the relay answers ``WELCOME`` (JSON:
    ``token``, the device's next token) or ``REFUSED`` and closes. The
    device keeps the next token (``on_token``) and connects with it next
    time; the token it sent stops working once it does, and sending a
    replaced token again revokes the device.
    While its tenant's broker is attached the relay sends ``ATTACHED`` with
    the attachment's channel, and the device's Noise messages travel as
    ``DATA`` on that channel; when the broker goes (it parked) the relay
    sends ``DETACHED`` for it and the device waits for the next
    ``ATTACHED`` on the same connection. The device ends an attachment with
    ``DETACHED`` on its channel. A frame naming an attachment that is
    already over is ignored by both ends, so an end that crosses a new
    attachment never ends the new one. The relay pings an idle device
    (``PING`` / ``PONG``, channel 0).

    **Broker seat.** It sends ``HELLO_BROKER`` (JSON: protocol, seat lease, seat id)
    and gets ``WELCOME`` or ``REFUSED``. Each of its tenant's connected
    devices is a channel on that one connection: ``ATTACHED`` (JSON: device
    id, owner principal) opens it, ``DATA`` carries its bytes both ways and
    ``DETACHED`` closes it.

    **Preview relay.** The preview relay speaks the same frames on its
    workspace port (``PREVIEW_PROTOCOL``). A workspace's link server sends
    ``HELLO_PREVIEW`` (JSON: protocol, preview id, the preview's dial
    token) and gets ``WELCOME``, or ``REFUSED`` (``ended: true`` when the
    preview is over). Each browser connection is a channel: the relay
    sends ``ATTACHED``, the workspace answers ``ATTACHED`` once it holds a
    connection to the preview's port (``DETACHED`` when it cannot), then
    ``DATA`` carries the bytes both ways and ``DETACHED`` closes it. The
    workspace sends ``ENDED`` (JSON: reason) when the preview's process
    stopped.

    ``ChannelStream`` turns one attachment into the asyncio reader and the
    writer (a ``session.ByteWriter``) ``session.initiate`` /
    ``session.accept`` take. ``FrameWriter`` writes each frame whole under
    a lock, for every end that shares one connection among tasks (both
    clients and the relay itself). ``parse_host_port`` reads every
    ``host:port`` setting of the link (relay addresses, listen addresses).

Dependencies:
    - asyncio, json, struct (stdlib)

Usage:
    host, port = parse_host_port("devices.motet.dev:6393", what="relay address")

    device = RelayDeviceClient(open_connection, token="ld_...", device_id="dev_1", on_token=save_token)
    reader, writer = await device.attached()      # waits for the broker
    link = await session.initiate(reader, writer, ...)

    broker = RelayBrokerClient(open_connection, lease="sl_...", seat_id="broker_1")
    async for channel in broker.channels():        # one per device
        link = await session.accept(channel.reader, channel.writer, device_id=channel.device_id, ...)

Notes:
    - A device's hello names ``DEVICE_PROTOCOL``; a broker seat's or a workspace's
      may name one in ``SEAT_PROTOCOLS`` / ``PREVIEW_SEAT_PROTOCOLS``, which
      hold the name a seat on an older guest sends until it restarts.
    - The relay never forwards from one device to another and buffers no
      more than the frame in flight.
    - Stdlib only (``session`` is imported for typing alone).
"""

from __future__ import annotations

import asyncio
import json
import struct
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, AsyncIterator, Awaitable, Callable, Dict, Optional, Tuple

if TYPE_CHECKING:  # session needs cryptography; this module is stdlib only
    from motet_sdk.link.session import ByteWriter

PROTOCOL = "motet.device-relay/1"
# A device's hello: its welcome carries the device's next token.
DEVICE_PROTOCOL = "motet.device-relay/2"
HEADER = struct.Struct(">BII")
MAX_PAYLOAD = 70_000  # a Noise message (65535) and its 2-byte length, with room

HELLO_DEVICE = 1
HELLO_BROKER = 2
WELCOME = 3
REFUSED = 4
ATTACHED = 5
DETACHED = 6
DATA = 7
PING = 8
PONG = 9
HELLO_PREVIEW = 10
ENDED = 11
PREVIEW_PROTOCOL = "motet.preview-relay/1"
# What the relay also takes from a broker seat's or a workspace's hello: the name a seat running an older guest
# sends until it restarts. A device's hello must name PROTOCOL; an older device is told to update.
SEAT_PROTOCOLS = frozenset({PROTOCOL, "org.motet.device-relay/1"})
PREVIEW_SEAT_PROTOCOLS = frozenset({PREVIEW_PROTOCOL, "org.motet.preview-relay/1"})

OpenConnection = Callable[[], Awaitable[Tuple[asyncio.StreamReader, asyncio.StreamWriter]]]


class RelayError(ConnectionError):
    """The relay refused the connection or broke the protocol."""


def parse_host_port(value: str, *, what: str) -> Tuple[str, int]:
    """``(host, port)`` from ``host:port`` (an IPv6 host in brackets: ``[::1]:6393``).

    Raises:
        ValueError: Not ``host:port`` with a port from 0 to 65535; the message names ``what``.
    """
    host, _, port = value.strip().rpartition(":")
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    if not host or not port.isdigit() or int(port) > 65535:
        raise ValueError(f"{what} {value!r} is not host:port")
    return host, int(port)


@dataclass(frozen=True)
class Frame:
    kind: int
    channel: int
    payload: bytes

    def json(self) -> Dict[str, Any]:
        return json.loads(self.payload.decode("utf-8")) if self.payload else {}


def encode(kind: int, channel: int = 0, payload: bytes = b"") -> bytes:
    if len(payload) > MAX_PAYLOAD:
        raise RelayError(f"a relay payload of {len(payload)} bytes is over the limit of {MAX_PAYLOAD}")
    return HEADER.pack(kind, channel, len(payload)) + payload


def encode_json(kind: int, body: Dict[str, Any], channel: int = 0) -> bytes:
    return encode(kind, channel, json.dumps(body, separators=(",", ":")).encode("utf-8"))


async def read_frame(reader: asyncio.StreamReader) -> Optional[Frame]:
    """The next frame, or None at a clean end of stream."""
    try:
        header = await reader.readexactly(HEADER.size)
    except asyncio.IncompleteReadError as exc:
        if not exc.partial:
            return None
        raise RelayError("the stream closed inside a frame header") from exc
    kind, channel, length = HEADER.unpack(header)
    if length > MAX_PAYLOAD:
        raise RelayError(f"a relay frame of {length} bytes is over the limit of {MAX_PAYLOAD}")
    try:
        payload = await reader.readexactly(length) if length else b""
    except asyncio.IncompleteReadError as exc:
        raise RelayError("the stream closed inside a frame") from exc
    return Frame(kind, channel, payload)


class FrameWriter:
    """Relay frames out on one connection, each written whole under a lock (several tasks share a connection)."""

    def __init__(self, writer: asyncio.StreamWriter) -> None:
        self.writer = writer
        self._lock = asyncio.Lock()

    async def send(self, kind: int, channel: int = 0, payload: bytes = b"") -> None:
        await self._write(encode(kind, channel, payload))

    async def send_json(self, kind: int, body: Dict[str, Any], channel: int = 0) -> None:
        await self._write(encode_json(kind, body, channel))

    async def _write(self, frame: bytes) -> None:
        async with self._lock:
            self.writer.write(frame)
            await self.writer.drain()

    def close(self) -> None:
        self.writer.close()


# --- one attachment as a byte stream ---


class _ChannelWriter:
    """The writer half of a ``ChannelStream`` (a ``session.ByteWriter``): bytes go out as DATA frames on the shared connection."""

    def __init__(self, send: Callable[[bytes], Awaitable[None]], on_close: Callable[[], None]) -> None:
        self._send = send
        self._on_close = on_close
        self._pending = bytearray()
        self._closed = False

    def write(self, data: bytes) -> None:
        if self._closed:
            raise ConnectionResetError("the relay channel is closed")
        self._pending += data

    async def drain(self) -> None:
        while self._pending:
            chunk = bytes(self._pending[:MAX_PAYLOAD])
            del self._pending[:MAX_PAYLOAD]
            await self._send(chunk)

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self._on_close()

    async def wait_closed(self) -> None:
        return None

    def is_closing(self) -> bool:
        return self._closed


class ChannelStream:
    """One device's attachment through the relay, as an asyncio reader and writer."""

    def __init__(self, send: Callable[[bytes], Awaitable[None]], on_close: Callable[[], None], *,
                 device_id: str = "", principal_id: str = "") -> None:
        self.reader = asyncio.StreamReader(limit=MAX_PAYLOAD * 2)
        self.writer = _ChannelWriter(send, on_close)
        self.device_id = device_id
        self.principal_id = principal_id

    def feed(self, data: bytes) -> None:
        self.reader.feed_data(data)

    def end(self) -> None:
        if not self.reader.at_eof():
            self.reader.feed_eof()


# --- the device's side ---


class RelayDeviceClient:
    """A device's connection to the relay: one TCP/TLS connection, an attachment each time its broker is there."""

    def __init__(self, open_connection: OpenConnection, *, token: str, device_id: str,
                 on_token: Optional[Callable[[str], None]] = None,
                 on_connected: Optional[Callable[[], None]] = None) -> None:
        self._open = open_connection
        self._token = token
        self._on_token = on_token
        self._on_connected = on_connected
        self.device_id = device_id
        self._reader: Optional[asyncio.StreamReader] = None
        self._frames: Optional[FrameWriter] = None
        self._stream: Optional[ChannelStream] = None
        self._channel = 0
        self._pending_attach: Optional[Frame] = None

    async def _connect(self) -> None:
        reader, writer = await self._open()
        frames = FrameWriter(writer)
        await frames.send_json(HELLO_DEVICE, {"token": self._token, "device_id": self.device_id,
                                              "protocol": DEVICE_PROTOCOL})
        answer = await read_frame(reader)
        if answer is None or answer.kind == REFUSED:
            frames.close()
            reason = answer.json().get("reason") if answer else "the relay closed the connection"
            raise RelayError(f"the relay refused this device: {reason}")
        if answer.kind != WELCOME:
            frames.close()
            raise RelayError(f"the relay answered hello with frame type {answer.kind}")
        try:
            next_token = str(answer.json().get("token") or "")
        except ValueError:
            next_token = ""
        if not next_token:
            frames.close()
            raise RelayError("the relay's welcome carried no next token")
        if self._on_token is not None:
            self._on_token(next_token)  # kept before the link is used: the next connect needs it
        self._token = next_token
        self._reader, self._frames = reader, frames
        if self._on_connected is not None:
            self._on_connected()  # the relay holds this device: its person's agents reach it

    @property
    def connected(self) -> bool:
        """The relay holds this device's connection now."""
        return self._reader is not None

    async def _send(self, kind: int, channel: int = 0, payload: bytes = b"") -> None:
        if self._frames is None:
            raise ConnectionResetError("the relay connection is closed")
        await self._frames.send(kind, channel, payload)

    async def attached(self) -> Tuple[asyncio.StreamReader, ByteWriter]:
        """Wait until the tenant's broker is attached; the attachment's reader and writer.

        Connects (again) when there is no connection. Frames are pumped by a
        task until the attachment ends (DETACHED: the reader reaches EOF) or
        the connection drops (RelayError from the next ``attached``).
        """
        if self._reader is None:
            await self._connect()
        reader = self._reader
        assert reader is not None
        while True:
            pending, self._pending_attach = self._pending_attach, None
            frame = pending or await read_frame(reader)
            if frame is None:
                self._drop()
                raise RelayError("the relay closed the connection")
            if frame.kind == PING:
                await self._send(PONG)
            elif frame.kind == ATTACHED:
                channel = frame.channel
                self._channel = channel
                # Closing the session ends the attachment: the relay tells the broker, then attaches again.
                stream = ChannelStream(lambda data, c=channel: self._send(DATA, c, data),
                                       lambda c=channel: asyncio.ensure_future(self._end_attachment(c)),
                                       device_id=self.device_id)
                self._stream = stream
                asyncio.ensure_future(self._pump(stream, channel))
                return stream.reader, stream.writer

    async def _pump(self, stream: ChannelStream, channel: int) -> None:
        reader = self._reader
        assert reader is not None
        try:
            while True:
                frame = await read_frame(reader)
                if frame is None:
                    self._drop()
                    break
                if frame.kind == DATA and frame.channel == channel:
                    stream.feed(frame.payload)
                elif frame.kind == PING:
                    await self._send(PONG)
                elif frame.kind == DETACHED and frame.channel == channel:
                    break
                elif frame.kind == ATTACHED:
                    # A newer attachment while this one runs: this one is over.
                    self._pending_attach = frame
                    break
        except (RelayError, ConnectionError, OSError):
            self._drop()
        finally:
            stream.end()

    async def _end_attachment(self, channel: int) -> None:
        if self._frames is not None and channel == self._channel:
            try:
                await self._send(DETACHED, channel)
            except (ConnectionError, OSError):
                self._drop()

    def _drop(self) -> None:
        if self._frames is not None:
            self._frames.close()
        self._reader = self._frames = None

    def close(self) -> None:
        """Close the connection to the relay (the attachment ends with it); ``attached`` connects again."""
        self._drop()


# --- the broker seat's side ---


class RelayBrokerClient:
    """A broker seat's connection to one relay: its tenant's devices as channels on it."""

    def __init__(self, open_connection: OpenConnection, *, lease: str, seat_id: str) -> None:
        self._open = open_connection
        self._lease = lease
        self.seat_id = seat_id
        self._frames: Optional[FrameWriter] = None
        self._channels: Dict[int, ChannelStream] = {}

    async def _send(self, kind: int, channel: int, payload: bytes = b"") -> None:
        if self._frames is None:
            raise ConnectionResetError("the relay connection is closed")
        await self._frames.send(kind, channel, payload)

    async def channels(self) -> AsyncIterator[ChannelStream]:
        """Connect, then yield a ``ChannelStream`` per device as it attaches, until the relay goes."""
        reader, writer = await self._open()
        frames = FrameWriter(writer)
        await frames.send_json(HELLO_BROKER, {"lease": self._lease, "seat_id": self.seat_id, "protocol": PROTOCOL})
        answer = await read_frame(reader)
        if answer is None or answer.kind != WELCOME:
            frames.close()
            reason = answer.json().get("reason") if answer and answer.kind == REFUSED else "no welcome"
            raise RelayError(f"the relay refused this broker seat: {reason}")
        self._frames = frames
        try:
            while True:
                frame = await read_frame(reader)
                if frame is None:
                    break
                if frame.kind == ATTACHED:
                    info = frame.json()
                    channel_id = frame.channel
                    stream = ChannelStream(
                        lambda data, c=channel_id: self._send(DATA, c, data),
                        lambda c=channel_id: asyncio.ensure_future(self._close_channel(c)),
                        device_id=str(info.get("device_id") or ""), principal_id=str(info.get("principal_id") or ""),
                    )
                    self._channels[channel_id] = stream
                    yield stream
                elif frame.kind == DATA:
                    stream = self._channels.get(frame.channel)
                    if stream is not None:
                        stream.feed(frame.payload)
                elif frame.kind == DETACHED:
                    stream = self._channels.pop(frame.channel, None)
                    if stream is not None:
                        stream.end()
                elif frame.kind == PING:
                    await self._send(PONG, 0)
        finally:
            for stream in self._channels.values():
                stream.end()
            self._channels.clear()
            self._frames = None
            frames.close()

    async def _close_channel(self, channel_id: int) -> None:
        if self._channels.pop(channel_id, None) is not None and self._frames is not None:
            await self._send(DETACHED, channel_id)


__all__ = [
    "ATTACHED",
    "ChannelStream",
    "DATA",
    "DETACHED",
    "DEVICE_PROTOCOL",
    "ENDED",
    "Frame",
    "FrameWriter",
    "HELLO_BROKER",
    "HELLO_DEVICE",
    "HELLO_PREVIEW",
    "MAX_PAYLOAD",
    "PING",
    "PONG",
    "PREVIEW_PROTOCOL",
    "PREVIEW_SEAT_PROTOCOLS",
    "PROTOCOL",
    "REFUSED",
    "RelayBrokerClient",
    "RelayDeviceClient",
    "RelayError",
    "SEAT_PROTOCOLS",
    "WELCOME",
    "encode",
    "encode_json",
    "parse_host_port",
    "read_frame",
]
