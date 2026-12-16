"""
Motet SDK - Noise IK: the encrypted session between a device and its tenant's broker.

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-17

Description:
    ``Noise_IK_25519_ChaChaPoly_BLAKE2s`` from the Noise Protocol Framework
    (revision 34), on the ``cryptography`` package. The device is the
    initiator: it knows the broker's static public key (handed to it at
    registration) and sends its own static key encrypted in the first
    message. The broker is the responder: it learns the device's static key
    from that message and checks it against the device record before it
    answers. Two handshake messages, then two transport ciphers with
    forward secrecy.

    Only what the link uses is here: the IK pattern, X25519, ChaCha20-Poly1305
    (IETF, 96-bit nonce of four zero bytes and the little-endian counter) and
    BLAKE2s with its HMAC-based HKDF. Transport messages are at most 65535
    bytes (``MAX_MESSAGE``), as the framework says; ``session`` splits a
    larger frame.

Dependencies:
    - cryptography: X25519 and ChaCha20-Poly1305
    - hashlib / hmac (stdlib): BLAKE2s and HMAC-BLAKE2s
    - base64 (stdlib): public keys as text (``public_b64``, ``encode_public_key``,
      ``decode_public_key``)

Usage:
    from motet_sdk.link.noise import KeyPair, decode_public_key, initiator, responder

    device = initiator(device_keys, broker_public, prologue=b"motet-device/1")
    m1 = device.write_message(b"")
    broker = responder(broker_keys, prologue=b"motet-device/1")
    broker.read_message(m1)          # broker.remote_static is the device's public key
    m2 = broker.write_message(b"")
    device.read_message(m2)
    send, receive = device.split()   # CipherStates for transport

    text = device_keys.public_b64()                 # what registration sends
    broker_public = decode_public_key(text)          # 32 bytes, or ValueError

Notes:
    - Held to the published Noise test vectors in
      ``tests/unit/sdk/link/test_link_noise_vectors.py``.
    - A test may fix the ephemeral key (``ephemeral=``) to reproduce a
      vector; nothing else does.
    - A nonce past 2**64 - 1 raises; a session that long would rekey or
      reconnect first.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
from dataclasses import dataclass
from typing import Optional, Tuple

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat, PublicFormat

PROTOCOL_NAME = b"Noise_IK_25519_ChaChaPoly_BLAKE2s"
DHLEN = 32
HASHLEN = 32
TAGLEN = 16
MAX_MESSAGE = 65535
MAX_NONCE = 2**64 - 1


class NoiseError(Exception):
    """A handshake or transport message that does not decrypt, or a session used out of order."""


@dataclass(frozen=True)
class KeyPair:
    """An X25519 key pair as raw 32-byte keys."""

    private: bytes
    public: bytes

    @classmethod
    def generate(cls) -> "KeyPair":
        return cls.from_private(X25519PrivateKey.generate().private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption()))

    @classmethod
    def from_private(cls, private: bytes) -> "KeyPair":
        key = X25519PrivateKey.from_private_bytes(private)
        return cls(private=private, public=key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw))

    def public_b64(self) -> str:
        """The public key as base64 text, the form registration and the device home carry."""
        return encode_public_key(self.public)


def encode_public_key(raw: bytes) -> str:
    """A raw X25519 public key as base64 text (``decode_public_key`` reads it back)."""
    return base64.b64encode(raw).decode("ascii")


def decode_public_key(value: str) -> bytes:
    """A base64 X25519 public key, checked: the 32 raw bytes.

    Raises:
        ValueError: Not base64, or not 32 bytes.
    """
    try:
        raw = base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("the public key is not base64") from exc
    if len(raw) != DHLEN:
        raise ValueError(f"the public key is {len(raw)} bytes; an X25519 key is {DHLEN}")
    return raw


def _dh(keys: KeyPair, public: bytes) -> bytes:
    return X25519PrivateKey.from_private_bytes(keys.private).exchange(X25519PublicKey.from_public_bytes(public))


def _hash(data: bytes) -> bytes:
    return hashlib.blake2s(data).digest()


def _hmac(key: bytes, data: bytes) -> bytes:
    return hmac.new(key, data, hashlib.blake2s).digest()


def _hkdf(chaining_key: bytes, material: bytes, outputs: int) -> Tuple[bytes, ...]:
    temp = _hmac(chaining_key, material)
    out1 = _hmac(temp, b"\x01")
    out2 = _hmac(temp, out1 + b"\x02")
    if outputs == 2:
        return out1, out2
    return out1, out2, _hmac(temp, out2 + b"\x03")


class CipherState:
    """A key and a counting nonce; with no key, plaintext passes through (the framework's empty state)."""

    def __init__(self, key: Optional[bytes] = None) -> None:
        self._key = key
        self._nonce = 0

    def has_key(self) -> bool:
        return self._key is not None

    def _next_nonce(self) -> bytes:
        if self._nonce >= MAX_NONCE:
            raise NoiseError("the session's nonce is used up; reconnect")
        nonce = b"\x00\x00\x00\x00" + self._nonce.to_bytes(8, "little")
        self._nonce += 1
        return nonce

    def encrypt(self, ad: bytes, plaintext: bytes) -> bytes:
        if self._key is None:
            return plaintext
        return ChaCha20Poly1305(self._key).encrypt(self._next_nonce(), plaintext, ad)

    def decrypt(self, ad: bytes, ciphertext: bytes) -> bytes:
        if self._key is None:
            return ciphertext
        nonce = self._next_nonce()
        try:
            return ChaCha20Poly1305(self._key).decrypt(nonce, ciphertext, ad)
        except InvalidTag as exc:
            raise NoiseError("a message did not decrypt (wrong key, reordered, or altered)") from exc


class _SymmetricState:
    def __init__(self, protocol_name: bytes) -> None:
        self.h = protocol_name.ljust(HASHLEN, b"\x00") if len(protocol_name) <= HASHLEN else _hash(protocol_name)
        self.ck = self.h
        self.cipher = CipherState()

    def mix_key(self, material: bytes) -> None:
        self.ck, key = _hkdf(self.ck, material, 2)
        self.cipher = CipherState(key)

    def mix_hash(self, data: bytes) -> None:
        self.h = _hash(self.h + data)

    def encrypt_and_hash(self, plaintext: bytes) -> bytes:
        ciphertext = self.cipher.encrypt(self.h, plaintext)
        self.mix_hash(ciphertext)
        return ciphertext

    def decrypt_and_hash(self, ciphertext: bytes) -> bytes:
        plaintext = self.cipher.decrypt(self.h, ciphertext)
        self.mix_hash(ciphertext)
        return plaintext

    def split(self) -> Tuple[CipherState, CipherState]:
        key1, key2 = _hkdf(self.ck, b"", 2)
        return CipherState(key1), CipherState(key2)


class Handshake:
    """One side of an IK handshake: two messages, then ``split``.

    ``-> e, es, s, ss`` from the initiator, ``<- e, ee, se`` from the
    responder, with the responder's static key known to the initiator
    beforehand (``<- s``).
    """

    def __init__(self, *, initiator: bool, static: KeyPair, remote_static: Optional[bytes], prologue: bytes,
                 ephemeral: Optional[KeyPair] = None) -> None:
        self.initiator = initiator
        self._s = static
        self._e = ephemeral
        self.remote_static = remote_static
        self._re: Optional[bytes] = None
        self._state = _SymmetricState(PROTOCOL_NAME)
        self._state.mix_hash(prologue)
        # The pre-message: the responder's static key.
        self._state.mix_hash(remote_static if initiator else static.public)  # type: ignore[arg-type]
        self._step = 0
        self._done = False

    @property
    def handshake_hash(self) -> bytes:
        """The transcript hash ``h``; both sides hold the same one after the handshake (channel binding)."""
        return self._state.h

    def _ephemeral(self) -> KeyPair:
        if self._e is None:
            self._e = KeyPair.generate()
        return self._e

    def write_message(self, payload: bytes = b"") -> bytes:
        """The next handshake message from this side, carrying ``payload``."""
        st = self._state
        if self.initiator and self._step == 0:
            e = self._ephemeral()
            st.mix_hash(e.public)
            st.mix_key(_dh(e, self.remote_static))  # es
            out = e.public + st.encrypt_and_hash(self._s.public)
            st.mix_key(_dh(self._s, self.remote_static))  # ss
            out += st.encrypt_and_hash(payload)
        elif not self.initiator and self._step == 1:
            e = self._ephemeral()
            st.mix_hash(e.public)
            st.mix_key(_dh(e, self._re))  # ee
            st.mix_key(_dh(e, self.remote_static))  # se
            out = e.public + st.encrypt_and_hash(payload)
            self._done = True
        else:
            raise NoiseError("a handshake message written out of turn")
        self._step += 1
        if len(out) > MAX_MESSAGE:
            raise NoiseError("a handshake payload larger than a Noise message")
        return out

    def read_message(self, message: bytes) -> bytes:
        """The payload of the other side's handshake message."""
        st = self._state
        if not self.initiator and self._step == 0:
            if len(message) < DHLEN + DHLEN + TAGLEN + TAGLEN:
                raise NoiseError("the first handshake message is too short")
            self._re = message[:DHLEN]
            st.mix_hash(self._re)
            st.mix_key(_dh(self._s, self._re))  # es
            encrypted_static = message[DHLEN:DHLEN + DHLEN + TAGLEN]
            self.remote_static = st.decrypt_and_hash(encrypted_static)
            st.mix_key(_dh(self._s, self.remote_static))  # ss
            payload = st.decrypt_and_hash(message[DHLEN + DHLEN + TAGLEN:])
        elif self.initiator and self._step == 1:
            if len(message) < DHLEN + TAGLEN:
                raise NoiseError("the second handshake message is too short")
            self._re = message[:DHLEN]
            st.mix_hash(self._re)
            st.mix_key(_dh(self._ephemeral(), self._re))  # ee
            st.mix_key(_dh(self._s, self._re))  # se
            payload = st.decrypt_and_hash(message[DHLEN:])
            self._done = True
        else:
            raise NoiseError("a handshake message read out of turn")
        self._step += 1
        return payload

    def split(self) -> Tuple[CipherState, CipherState]:
        """``(send, receive)`` for this side once the handshake is done."""
        if not self._done:
            raise NoiseError("the handshake is not finished")
        first, second = self._state.split()
        return (first, second) if self.initiator else (second, first)


def initiator(static: KeyPair, responder_public: bytes, *, prologue: bytes = b"",
              ephemeral: Optional[KeyPair] = None) -> Handshake:
    """The device's side: it knows the broker's static key."""
    return Handshake(initiator=True, static=static, remote_static=responder_public, prologue=prologue,
                     ephemeral=ephemeral)


def responder(static: KeyPair, *, prologue: bytes = b"", ephemeral: Optional[KeyPair] = None) -> Handshake:
    """The broker's side: it learns the device's static key from the first message."""
    return Handshake(initiator=False, static=static, remote_static=None, prologue=prologue, ephemeral=ephemeral)


__all__ = [
    "CipherState",
    "DHLEN",
    "Handshake",
    "KeyPair",
    "MAX_MESSAGE",
    "NoiseError",
    "PROTOCOL_NAME",
    "TAGLEN",
    "decode_public_key",
    "encode_public_key",
    "initiator",
    "responder",
]
