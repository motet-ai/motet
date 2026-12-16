"""
Motet - Platform seal: secrets only platform processes can read back

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-11

Description:
    Seals a small secret the platform keeps in Valkey (a user's identity
    provider refresh token) so that reading the key is not enough to use
    it. ``seal`` encrypts with AES-256-GCM under a key derived from
    ``MOTET_VAULT_MASTER_KEY`` with HKDF-SHA256, one key per ``purpose``;
    ``binding`` (for example the principal id) is the associated data, so
    a sealed value copied under another principal's key does not open.
    Only processes that hold the master key (the API and the platform
    worker) can open a sealed value; seats in lease mode do not hold it.

Dependencies:
    - cryptography: AESGCM and HKDF
    - os / base64: the nonce and the text encoding

Usage:
    from motet.core.security.platform_seal import seal, open_sealed, is_sealed
    stored = seal(refresh_token, purpose="auth.refresh_token", binding=principal_id)
    refresh_token = open_sealed(stored, purpose="auth.refresh_token", binding=principal_id)

Notes:
    - Format: ``ps1:`` + urlsafe base64 of (12-byte nonce || ciphertext
      and tag). ``is_sealed`` tells a sealed value from plain text.
    - ``open_sealed`` raises ``SealedValueUnreadable`` (a ``SealError``) for
      a value that is not sealed or not valid base64, a wrong purpose or
      binding, a tampered value, or a different master key: a fact about
      the value, which a stored record reports as ``RecordUnreadable``,
      never as "not stored".
    - Without ``MOTET_VAULT_MASTER_KEY`` both functions raise a plain
      ``SealError`` (the process, not the value); nothing falls back to
      plain text.
    - ``purpose_key(purpose)`` is the same derived key for other uses of a
      master-key-held secret: the vault record request signature
      (``vault_record.sign_record_request``, purpose ``vault.record``).
"""

from __future__ import annotations

import base64
import os

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

PREFIX = "ps1:"
_NONCE_BYTES = 12


class SealError(Exception):
    """A value could not be sealed or opened."""


class SealedValueUnreadable(SealError):
    """The value itself does not open: not sealed, malformed, or sealed under another key, purpose or binding."""


def _key(purpose: str) -> bytes:
    master = (os.environ.get("MOTET_VAULT_MASTER_KEY") or "").strip()
    if not master:
        raise SealError("MOTET_VAULT_MASTER_KEY is not set on this process")
    if not purpose:
        raise SealError("a seal needs a purpose")
    return HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=b"motet-platform-seal",
        info=f"motet:seal:{purpose}".encode("utf-8"),
    ).derive(master.encode("utf-8"))


def purpose_key(purpose: str) -> bytes:
    """The 32-byte key HKDF derives from the master key for ``purpose``; ``SealError`` without one."""
    return _key(purpose)


def _aad(purpose: str, binding: str) -> bytes:
    return f"{purpose}\x00{binding}".encode("utf-8")


def is_sealed(value: object) -> bool:
    return isinstance(value, str) and value.startswith(PREFIX)


def seal(plaintext: str, *, purpose: str, binding: str) -> str:
    """``plaintext`` sealed for ``purpose``, openable only with the same ``binding``."""
    nonce = os.urandom(_NONCE_BYTES)
    body = AESGCM(_key(purpose)).encrypt(nonce, plaintext.encode("utf-8"), _aad(purpose, binding))
    return PREFIX + base64.urlsafe_b64encode(nonce + body).decode("ascii")


def open_sealed(value: str, *, purpose: str, binding: str) -> str:
    """The plaintext of a sealed value; ``SealError`` when it does not open."""
    if not is_sealed(value):
        raise SealedValueUnreadable("not a sealed value")
    try:
        raw = base64.urlsafe_b64decode(value[len(PREFIX):].encode("ascii"))
    except (ValueError, UnicodeEncodeError) as exc:
        raise SealedValueUnreadable("sealed value is not valid base64") from exc
    if len(raw) <= _NONCE_BYTES:
        raise SealedValueUnreadable("sealed value is too short")
    key = _key(purpose)  # a missing master key is the process's fault: plain SealError
    try:
        plain = AESGCM(key).decrypt(raw[:_NONCE_BYTES], raw[_NONCE_BYTES:], _aad(purpose, binding))
    except InvalidTag as exc:
        raise SealedValueUnreadable(
            "sealed value does not open (wrong purpose, binding or master key, or tampered)"
        ) from exc
    try:
        return plain.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise SealedValueUnreadable("sealed value is not UTF-8 text") from exc


__all__ = ["PREFIX", "SealError", "SealedValueUnreadable", "is_sealed", "open_sealed", "purpose_key", "seal"]
