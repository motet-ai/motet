"""
Motet SDK - The device link session: wire frames inside a Noise IK session.

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-17

Description:
    A ``SecureLink`` carries the bundle process wire's frames
    (``motet_sdk.process.wire``) over any asyncio byte stream, encrypted end
    to end between a device and its tenant's device broker seat. The relay
    between them splices bytes; it can misroute a link but cannot read or
    forge a frame, since only the two ends hold the session's keys.

    **Handshake.** ``Noise_IK_25519_ChaChaPoly_BLAKE2s`` (``noise``), two
    messages, each a 2-byte big-endian length and the Noise message. The
    device initiates with the broker's static public key; the broker learns
    the device's static key from the first message and accepts it only if
    ``check_static`` says it is the device record's. The prologue binds the
    protocol and the device id, so both ends agree on which device this is.

    **Transport.** A frame is split into Noise messages of at most 65535
    bytes; each plaintext starts with one byte, 1 when more of the frame
    follows and 0 on its last part. A reassembled frame larger than the
    wire's limit, a part that does not decrypt, or a reordered part closes
    the link.

Dependencies:
    - motet_sdk.link.noise: the handshake and the transport ciphers
    - motet_sdk.process.wire: frame encoding, the size limit
    - asyncio: the byte stream

Usage:
    link = await initiate(reader, writer, keys=device_keys, broker_public=pub, device_id="dev_1")
    await link.send({"jsonrpc": "2.0", "id": 1, "method": "ready", "params": {...}})
    message = await link.receive()      # None when the other end closed

Notes:
    - ``send`` is safe from several tasks at once (one frame's parts are
      never interleaved with another's); ``receive`` has one reader.
    - The writer is any ``ByteWriter`` (write, drain, close, wait_closed,
      is_closing): an ``asyncio.StreamWriter`` or a relay attachment's
      writer (``relay.ChannelStream``).
"""

from __future__ import annotations

import asyncio
import inspect
from typing import Any, Awaitable, Callable, Dict, Optional, Protocol, Union

from motet_sdk.link import noise
from motet_sdk.link.device import PROTOCOL_NAME, PROTOCOL_VERSION
from motet_sdk.process import wire

MORE = b"\x01"
LAST = b"\x00"
MAX_PART = noise.MAX_MESSAGE - noise.TAGLEN - 1

StaticCheck = Callable[[bytes], Union[bool, Awaitable[bool]]]


class ByteWriter(Protocol):
    """The writer half a link runs over: an ``asyncio.StreamWriter``, or a relay attachment's writer."""

    def write(self, data: bytes) -> None: ...

    async def drain(self) -> None: ...

    def close(self) -> None: ...

    async def wait_closed(self) -> None: ...

    def is_closing(self) -> bool: ...


class LinkClosed(ConnectionError):
    """The other end closed the stream."""


class LinkRefused(PermissionError):
    """The broker did not accept the device's static key."""


def prologue(device_id: str) -> bytes:
    """What both ends mix into the handshake: the protocol, its version and the device."""
    return f"{PROTOCOL_NAME}/{PROTOCOL_VERSION}\x00{device_id}".encode("utf-8")


async def _write_message(writer: ByteWriter, message: bytes) -> None:
    writer.write(len(message).to_bytes(2, "big") + message)
    await writer.drain()


async def _read_message(reader: asyncio.StreamReader) -> Optional[bytes]:
    try:
        header = await reader.readexactly(2)
    except asyncio.IncompleteReadError as exc:
        if not exc.partial:
            return None
        raise LinkClosed("the stream closed inside a message") from exc
    try:
        return await reader.readexactly(int.from_bytes(header, "big"))
    except asyncio.IncompleteReadError as exc:
        raise LinkClosed("the stream closed inside a message") from exc


class SecureLink:
    """A handshaken link: encrypted frames in both directions."""

    def __init__(self, reader: asyncio.StreamReader, writer: ByteWriter, *, send: noise.CipherState,
                 receive: noise.CipherState, remote_static: bytes, handshake_hash: bytes) -> None:
        self._reader = reader
        self._writer = writer
        self._send = send
        self._receive = receive
        self.remote_static = remote_static
        self.handshake_hash = handshake_hash
        self._send_lock = asyncio.Lock()

    async def send(self, message: Dict[str, Any]) -> None:
        """Send one JSON-RPC message as one frame."""
        frame = wire.encode_frame(message)
        async with self._send_lock:
            for start in range(0, len(frame), MAX_PART):
                part = frame[start:start + MAX_PART]
                flag = MORE if start + MAX_PART < len(frame) else LAST
                await _write_message(self._writer, self._send.encrypt(b"", flag + part))

    async def receive(self) -> Optional[Dict[str, Any]]:
        """The next message, or None when the other end closed between frames."""
        parts = []
        size = 0
        while True:
            message = await _read_message(self._reader)
            if message is None:
                if parts:
                    raise LinkClosed("the stream closed inside a frame")
                return None
            plain = self._receive.decrypt(b"", message)
            if not plain:
                raise wire.FrameError("an empty link part")
            parts.append(plain[1:])
            size += len(plain) - 1
            if size > wire.MAX_FRAME_BYTES:
                raise wire.FrameError(f"incoming frame over the limit of {wire.MAX_FRAME_BYTES} bytes")
            if plain[:1] == LAST:
                break
            if plain[:1] != MORE:
                raise wire.FrameError("a link part with an unknown flag")
        frame = b"".join(parts)
        if len(frame) < wire.HEADER.size:
            raise wire.FrameError("a frame shorter than its header")
        json_len, blob_len = wire.HEADER.unpack(frame[:wire.HEADER.size])
        body = frame[wire.HEADER.size:]
        if len(body) != json_len + blob_len:
            raise wire.FrameError("a frame whose lengths do not match its header")
        return wire.decode_frame(body[:json_len], body[json_len:])

    async def close(self) -> None:
        self._writer.close()
        try:
            await self._writer.wait_closed()
        except (ConnectionError, OSError):
            pass


async def initiate(reader: asyncio.StreamReader, writer: ByteWriter, *, keys: noise.KeyPair,
                   broker_public: bytes, device_id: str) -> SecureLink:
    """The device's side of the handshake."""
    handshake = noise.initiator(keys, broker_public, prologue=prologue(device_id))
    await _write_message(writer, handshake.write_message(b""))
    answer = await _read_message(reader)
    if answer is None:
        raise LinkRefused("the broker closed the link during the handshake (it does not accept this device's key)")
    handshake.read_message(answer)
    send, receive = handshake.split()
    return SecureLink(reader, writer, send=send, receive=receive, remote_static=broker_public,
                      handshake_hash=handshake.handshake_hash)


async def accept(reader: asyncio.StreamReader, writer: ByteWriter, *, keys: noise.KeyPair, device_id: str,
                 check_static: StaticCheck) -> SecureLink:
    """The broker's side: answer only a device whose static key ``check_static`` accepts."""
    handshake = noise.responder(keys, prologue=prologue(device_id))
    first = await _read_message(reader)
    if first is None:
        raise LinkClosed("the device closed the link before the handshake")
    handshake.read_message(first)
    remote = handshake.remote_static or b""
    accepted = check_static(remote)
    if inspect.isawaitable(accepted):
        accepted = await accepted
    if not accepted:
        writer.close()
        raise LinkRefused(f"device {device_id!r} presented a static key its record does not hold")
    await _write_message(writer, handshake.write_message(b""))
    send, receive = handshake.split()
    return SecureLink(reader, writer, send=send, receive=receive, remote_static=remote,
                      handshake_hash=handshake.handshake_hash)


__all__ = ["ByteWriter", "LinkClosed", "LinkRefused", "MAX_PART", "SecureLink", "accept", "initiate", "prologue"]
