"""
Motet - Noise IK against the published test vectors

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-17

Description:
    Holds ``motet_sdk.link.noise`` to the cacophony project's vectors for
    ``Noise_IK_25519_ChaChaPoly_BLAKE2s``: with the vector's static and
    ephemeral keys and prologue, both sides must produce exactly its
    handshake ciphertexts and hash, and the transport messages after it.

Dependencies:
    - tests/fixtures/noise/cacophony_ik_25519_chachapoly_blake2s.json: the
      vectors (public domain, source named in the file)
    - motet_sdk.link.noise

Usage:
    pytest tests/unit/sdk/link/test_link_noise_vectors.py -q

Notes:
    - Message ``i`` is the initiator's when ``i`` is even and the
      responder's when odd, during the handshake and after it.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List

import pytest

from motet_sdk.link import noise

FIXTURE = Path(__file__).resolve().parents[3] / "fixtures" / "noise" / "cacophony_ik_25519_chachapoly_blake2s.json"


def _vectors() -> List[Dict[str, Any]]:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))["vectors"]


def _b(value: str) -> bytes:
    return bytes.fromhex(value)


@pytest.mark.parametrize("vector", _vectors(), ids=lambda v: v["protocol_name"])
def test_the_published_ik_vector(vector: Dict[str, Any]) -> None:
    assert vector["protocol_name"] == noise.PROTOCOL_NAME.decode()
    initiator = noise.initiator(
        noise.KeyPair.from_private(_b(vector["init_static"])), _b(vector["init_remote_static"]),
        prologue=_b(vector["init_prologue"]), ephemeral=noise.KeyPair.from_private(_b(vector["init_ephemeral"])),
    )
    responder = noise.responder(
        noise.KeyPair.from_private(_b(vector["resp_static"])), prologue=_b(vector["resp_prologue"]),
        ephemeral=noise.KeyPair.from_private(_b(vector["resp_ephemeral"])),
    )
    messages = vector["messages"]
    # The handshake: two messages.
    for index in (0, 1):
        sender, receiver = (initiator, responder) if index % 2 == 0 else (responder, initiator)
        payload, ciphertext = _b(messages[index]["payload"]), _b(messages[index]["ciphertext"])
        assert sender.write_message(payload) == ciphertext
        assert receiver.read_message(ciphertext) == payload
    assert initiator.handshake_hash == responder.handshake_hash == _b(vector["handshake_hash"])
    # Transport: alternating, each side with its own cipher pair.
    i_send, i_recv = initiator.split()
    r_send, r_recv = responder.split()
    for index, message in enumerate(messages[2:], start=2):
        payload, ciphertext = _b(message["payload"]), _b(message["ciphertext"])
        send, receive = (i_send, r_recv) if index % 2 == 0 else (r_send, i_recv)
        assert send.encrypt(b"", payload) == ciphertext
        assert receive.decrypt(b"", ciphertext) == payload
