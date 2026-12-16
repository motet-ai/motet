"""
Motet - Device link Noise IK and session tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-17

Description:
    The Noise IK handshake agrees on keys and a transcript hash, refuses a
    message altered, reordered or sent to the wrong broker; the session
    carries frames larger than one Noise message, refuses a device whose
    static key is not the record's, and closes on a tampered part. Public
    keys travel as base64 checked to be 32 bytes.

Dependencies:
    - motet_sdk.link.noise / motet_sdk.link.session
    - asyncio socket pairs as the byte stream

Usage:
    pytest tests/unit/sdk/link/test_link_noise_session.py -q

Notes:
    - The published Noise test vectors are held separately
      (test_link_noise_vectors.py, cacophony IK vector).
"""

from __future__ import annotations

import asyncio
import socket
from typing import Any, Tuple

import pytest

from motet_sdk.link import noise, session
from motet_sdk.process import wire

DEVICE = noise.KeyPair.generate()
BROKER = noise.KeyPair.generate()


def _handshake(device_keys: noise.KeyPair = DEVICE, broker_public: bytes = BROKER.public) -> Tuple[Any, Any]:
    device = noise.initiator(device_keys, broker_public, prologue=b"p")
    broker = noise.responder(BROKER, prologue=b"p")
    broker.read_message(device.write_message(b"hello"))
    device.read_message(broker.write_message(b"world"))
    return device, broker


def test_ik_agrees_on_keys_and_transcript_and_learns_the_device_key() -> None:
    device, broker = _handshake()
    assert broker.remote_static == DEVICE.public
    assert device.handshake_hash == broker.handshake_hash
    d_send, d_recv = device.split()
    b_send, b_recv = broker.split()
    for n in range(3):
        assert b_recv.decrypt(b"", d_send.encrypt(b"", f"up {n}".encode())) == f"up {n}".encode()
        assert d_recv.decrypt(b"", b_send.encrypt(b"", f"down {n}".encode())) == f"down {n}".encode()


def test_payloads_ride_the_handshake() -> None:
    device = noise.initiator(DEVICE, BROKER.public, prologue=b"p")
    broker = noise.responder(BROKER, prologue=b"p")
    assert broker.read_message(device.write_message(b"hello")) == b"hello"
    assert device.read_message(broker.write_message(b"world")) == b"world"


def test_a_device_dialling_the_wrong_broker_cannot_finish() -> None:
    impostor = noise.KeyPair.generate()
    device = noise.initiator(DEVICE, impostor.public, prologue=b"p")
    broker = noise.responder(BROKER, prologue=b"p")
    with pytest.raises(noise.NoiseError):
        broker.read_message(device.write_message(b""))


def test_a_different_prologue_fails() -> None:
    device = noise.initiator(DEVICE, BROKER.public, prologue=b"device dev_1")
    broker = noise.responder(BROKER, prologue=b"device dev_2")
    with pytest.raises(noise.NoiseError):
        broker.read_message(device.write_message(b""))


def test_altered_or_reordered_transport_messages_fail() -> None:
    device, broker = _handshake()
    send, _ = device.split()
    _, receive = broker.split()
    first = send.encrypt(b"", b"one")
    tampered = bytearray(first)
    tampered[0] ^= 1
    with pytest.raises(noise.NoiseError):
        receive.decrypt(b"", bytes(tampered))
    device2, broker2 = _handshake()
    send2, _ = device2.split()
    _, receive2 = broker2.split()
    send2.encrypt(b"", b"one")
    two = send2.encrypt(b"", b"two")
    with pytest.raises(noise.NoiseError):
        receive2.decrypt(b"", two)  # out of order


async def _pair() -> Tuple[Any, Any, Any, Any]:
    left, right = socket.socketpair()
    dr, dw = await asyncio.open_connection(sock=left)
    br, bw = await asyncio.open_connection(sock=right)
    return dr, dw, br, bw


async def test_a_session_carries_frames_larger_than_a_noise_message() -> None:
    dr, dw, br, bw = await _pair()
    accepting = asyncio.ensure_future(
        session.accept(br, bw, keys=BROKER, device_id="dev_1", check_static=lambda key: key == DEVICE.public))
    device = await session.initiate(dr, dw, keys=DEVICE, broker_public=BROKER.public, device_id="dev_1")
    broker = await accepting
    assert device.handshake_hash == broker.handshake_hash
    big = {"jsonrpc": "2.0", "id": 1, "result": {"content": b"\x00\x01" * 200_000, "text": "x" * 70_000}}
    _sent, received = await asyncio.gather(device.send(big), broker.receive())
    assert received["result"]["content"] == big["result"]["content"]
    assert received["result"]["text"] == big["result"]["text"]
    await broker.send({"jsonrpc": "2.0", "method": "cancel", "params": {"call": "c1"}})
    assert (await device.receive())["params"] == {"call": "c1"}
    await device.close()
    assert await broker.receive() is None


async def test_a_device_key_the_record_does_not_hold_is_refused() -> None:
    dr, dw, br, bw = await _pair()
    stranger = noise.KeyPair.generate()
    accepting = asyncio.ensure_future(
        session.accept(br, bw, keys=BROKER, device_id="dev_1", check_static=lambda key: key == DEVICE.public))
    with pytest.raises(session.LinkRefused):
        await session.initiate(dr, dw, keys=stranger, broker_public=BROKER.public, device_id="dev_1")
    with pytest.raises(session.LinkRefused):
        await accepting


async def test_a_tampered_part_closes_the_session() -> None:
    dr, dw, br, bw = await _pair()
    accepting = asyncio.ensure_future(
        session.accept(br, bw, keys=BROKER, device_id="dev_1", check_static=lambda key: True))
    device = await session.initiate(dr, dw, keys=DEVICE, broker_public=BROKER.public, device_id="dev_1")
    broker = await accepting
    message = device._send.encrypt(b"", session.LAST + wire.encode_frame({"jsonrpc": "2.0", "method": "log", "params": {}}))
    forged = bytearray(message)
    forged[-1] ^= 1
    dw.write(len(forged).to_bytes(2, "big") + bytes(forged))
    await dw.drain()
    with pytest.raises(noise.NoiseError):
        await broker.receive()


def test_public_keys_travel_as_checked_base64() -> None:
    text = DEVICE.public_b64()
    assert noise.decode_public_key(text) == DEVICE.public
    assert noise.encode_public_key(DEVICE.public) == text
    for bad in ("not base64!", noise.encode_public_key(b"k" * 31)):
        with pytest.raises(ValueError):
            noise.decode_public_key(bad)
