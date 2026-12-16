"""
Motet - Sealed seat log lines: content kept under the tenant's key at rest

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-17

Description:
    A seat log line whose source is content (a bundle's, an MCP server's or
    a workspace command's output: code Motet does not write) leaves the
    guest sealed: AES-256-GCM under a data key, the data key wrapped under
    the tenant's key, bound to the tenant, the command, the source and the
    stream. The host, S3 and the live tail hold only the sealed field; the
    logs API opens a line after the access check let its reader see it.

    ``LineSealer`` seals. A seat that holds its tenant's key lease (a
    worker, a bundle seat) makes its own (``for_tenant``:
    a fresh data key, wrapped through the encryption service, replaced
    every ``ROTATE_SECONDS``). A seat that holds no key (an MCP server
    seat, which runs third-party code) gets one from its owner when the
    owner starts it (``handoff`` / ``from_handoff``): it can seal its own
    lines and read nothing else of the tenant's.

Dependencies:
    - cryptography: AES-GCM
    - motet.core.security.encryption_service: wrapping and unwrapping the data key

Usage:
    sealer = LineSealer.for_tenant("acme")
    entry = sealer.seal_entry({"source": "bundle", "stream": "stdout", "line": "hello", "command_id": "c1"})
    text = open_entry(entry, tenant_id="acme")            # in the API, after the access check

Notes:
    - The time is not bound: the host replaces a guest time it does not
      trust. A sealed line keeps ``line`` empty; its metadata stay in clear.
    - ``open_entry`` caches unwrapped data keys per call site (``KeyCache``):
      a page's lines share a few keys.
"""

from __future__ import annotations

import base64
import json
import os
import time
from dataclasses import dataclass, field
from typing import Any, Dict, Optional

from motet.core.seat.tenant_log import CONTENT_SOURCES  # the log names which sources are content
#: A seat's own data key is replaced this often.
ROTATE_SECONDS = 3600.0
SEAL_VERSION = 1
#: The largest sealed field the host keeps (a line is at most 8,192 characters before sealing).
SEALED_MAX_CHARS = 16_384


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _unb64(text: str) -> bytes:
    return base64.b64decode(text.encode("ascii"))


def _aad(tenant_id: str, entry: Dict[str, Any]) -> bytes:
    return json.dumps([str(tenant_id), str(entry.get("command_id") or ""), str(entry.get("source") or ""),
                       str(entry.get("stream") or "")], separators=(",", ":")).encode("utf-8")


@dataclass
class LineSealer:
    """A data key (and its wrapped form) a seat seals its content lines with."""

    tenant_id: str
    dek: bytes
    wrapped: Dict[str, str]
    created: float = field(default_factory=time.monotonic)

    @classmethod
    def for_tenant(cls, tenant_id: str) -> "LineSealer":
        """A fresh data key, wrapped under the tenant's key (the seat's lease reaches it)."""
        from motet.core.security.encryption_service import get_encryption_service

        dek = os.urandom(32)
        blob = get_encryption_service().wrap_key(dek, tenant_id)
        return cls(tenant_id=tenant_id, dek=dek, wrapped={"k": str(blob["wrapped_key"]), "i": str(blob["iv"])})

    @classmethod
    def from_handoff(cls, raw: Any) -> Optional["LineSealer"]:
        """The sealer an owner handed a keyless seat; None when ``raw`` is not one."""
        if not isinstance(raw, dict):
            return None
        try:
            return cls(tenant_id=str(raw["tenant_id"]), dek=_unb64(str(raw["dek"])),
                       wrapped={"k": str(raw["k"]), "i": str(raw["i"])})
        except (KeyError, ValueError, TypeError):
            return None

    def handoff(self) -> Dict[str, str]:
        """What an owner sends a keyless seat it starts: the data key, its wrapped form, the tenant."""
        return {"tenant_id": self.tenant_id, "dek": _b64(self.dek), **self.wrapped}

    @property
    def stale(self) -> bool:
        return time.monotonic() - self.created > ROTATE_SECONDS

    def seal_entry(self, entry: Dict[str, Any]) -> Dict[str, Any]:
        """The entry with its line sealed into ``sealed`` and ``line`` emptied."""
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        nonce = os.urandom(12)
        ciphertext = AESGCM(self.dek).encrypt(nonce, str(entry.get("line") or "").encode("utf-8"),
                                              _aad(self.tenant_id, entry))
        out = dict(entry)
        out["line"] = ""
        out["sealed"] = {"v": SEAL_VERSION, **self.wrapped, "n": _b64(nonce), "c": _b64(ciphertext)}
        return out


class KeyCache:
    """Unwrapped data keys by their wrapped form, for one read."""

    def __init__(self) -> None:
        self._keys: Dict[str, bytes] = {}

    def dek(self, tenant_id: str, sealed: Dict[str, Any]) -> bytes:
        from motet.core.security.encryption_service import get_encryption_service

        wrapped = str(sealed.get("k") or "")
        found = self._keys.get(wrapped)
        if found is None:
            found = get_encryption_service().unwrap_key({
                "wrapped_key": wrapped, "iv": str(sealed.get("i") or ""), "tenant_id": tenant_id,
                "encryption_version": "aes-256-gcm-v1"})
            self._keys[wrapped] = found
        return found


def is_sealed(entry: Dict[str, Any]) -> bool:
    return isinstance(entry.get("sealed"), dict)


def open_entry(entry: Dict[str, Any], *, tenant_id: str, cache: Optional[KeyCache] = None) -> str:
    """A sealed line's text (raises when it does not open); an unsealed line's ``line`` as it is."""
    sealed = entry.get("sealed")
    if not isinstance(sealed, dict):
        return str(entry.get("line") or "")
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    if int(sealed.get("v") or 0) != SEAL_VERSION:
        raise ValueError(f"unknown sealed log line version {sealed.get('v')!r}")
    dek = (cache or KeyCache()).dek(tenant_id, sealed)
    plain = AESGCM(dek).decrypt(_unb64(str(sealed.get("n") or "")), _unb64(str(sealed.get("c") or "")),
                                _aad(tenant_id, entry))
    return plain.decode("utf-8", errors="replace")


__all__ = ["CONTENT_SOURCES", "KeyCache", "LineSealer", "ROTATE_SECONDS", "SEALED_MAX_CHARS", "SEAL_VERSION",
           "is_sealed", "open_entry"]
