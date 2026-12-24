"""
Motet - An organization's key versions: row names and the current row's fields

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-18

Description:
    An organization (tenant) has one current key and every key a rotation
    replaced, each a vault row stored in the tenant's home:

    - ``encryption:tenant:{tid}``: the current key. Its data is ``key``
      (base64, 32 bytes) and, once the tenant has been rotated, ``version``,
      ``derivation_version``, ``versions`` and, while an emergency
      rotation's re-key step has not finished, ``rekey_from``.
    - ``encryption:tenant:{tid}:v{n}``: the key that was version ``n``,
      kept after a rotation replaced it (``key`` and ``version``).

    The current row's fields:

    - ``version``: the current key's number. A key no rotation has replaced
      yet is written with ``key`` alone (``EncryptionService`` mints it so)
      and is version 1.
    - ``derivation_version``: the version search (the vector transform, the
      keyword index) and workspace authorities derive from. Absent, it is the
      current version. A routine rotation keeps it; an emergency rotation
      moves it to the new key.
    - ``versions``: ``{"<n>": "<sha256 fingerprint>"}`` of every kept
      version, so a wrap's ``kek_fingerprint_sha256`` names the row to read.
    - ``rekey_from``: the derivation version an emergency rotation moved away
      from, set until the re-key step has moved every vector and keyword
      entry onto ``derivation_version``.

Dependencies:
    - base64, hashlib, re: the row's key and fingerprints, row names
    - motet_sdk.vault_ids: ``TENANT_KEK_CREDENTIAL_PREFIX``

Usage:
    from motet.core.security.tenant_key_versions import KeyRow, current_credential_id, version_credential_id

    row = KeyRow.from_data(vault_row_data)
    row.version, row.derivation_version, row.version_of(fingerprint)
    version_credential_id("acme", 2)   # "encryption:tenant:acme:v2"

Notes:
    - ``kek_tenant`` names the tenant of a current or a version row (None for
      any other id), for the vault's resolve guard and the cache observer.
    - A row is parsed strictly: a ``key`` that is not 32 bytes, a version
      below 1 or a ``derivation_version`` above ``version`` raises
      ``ValueError``.
"""

from __future__ import annotations

import base64
import hashlib
import re
from dataclasses import dataclass, field
from typing import Any, Dict, Mapping, Optional

from motet_sdk.vault_ids import TENANT_KEK_CREDENTIAL_PREFIX

KEY_BYTES = 32
_VERSION_SUFFIX = re.compile(r"^(?P<tenant>.+):v(?P<n>[1-9][0-9]*)$")


def current_credential_id(tenant_id: str) -> str:
    """The vault row of the tenant's current key."""
    return f"{TENANT_KEK_CREDENTIAL_PREFIX}{tenant_id}"


def version_credential_id(tenant_id: str, version: int) -> str:
    """The vault row that keeps version ``version`` of the tenant's key after a rotation replaced it."""
    if int(version) < 1:
        raise ValueError(f"a key version is 1 or more, not {version}")
    return f"{TENANT_KEK_CREDENTIAL_PREFIX}{tenant_id}:v{int(version)}"


def kek_tenant(credential_id: str) -> Optional[str]:
    """The tenant a current or version key row names; None for any other credential id."""
    if not credential_id.startswith(TENANT_KEK_CREDENTIAL_PREFIX):
        return None
    named = credential_id[len(TENANT_KEK_CREDENTIAL_PREFIX):]
    found = _VERSION_SUFFIX.match(named)
    if found:
        named = found.group("tenant")
    return named or None


def fingerprint(key: bytes) -> str:
    """The SHA-256 fingerprint a wrap records as ``kek_fingerprint_sha256``."""
    return hashlib.sha256(key).hexdigest()


def decode_key(value: Any, credential_id: str) -> bytes:
    """The 32 key bytes of a row's ``key`` field; ``ValueError`` when it is missing or not 32 bytes."""
    if not value:
        raise ValueError(f"key row {credential_id} has no 'key' field")
    key = base64.b64decode(value)
    if len(key) != KEY_BYTES:
        raise ValueError(f"key row {credential_id} holds {len(key)} bytes (expected {KEY_BYTES})")
    return key


def encode_key(key: bytes) -> str:
    return base64.b64encode(key).decode("ascii")


@dataclass(frozen=True)
class KeyRow:
    """The tenant's current key row."""

    key: bytes = field(repr=False)  # never in a log line or a traceback's repr
    version: int = 1
    derivation_version: int = 1
    # Kept version -> fingerprint.
    versions: Dict[int, str] = field(default_factory=dict)
    rekey_from: Optional[int] = None

    @classmethod
    def from_data(cls, data: Mapping[str, Any], *, credential_id: str = "current key row") -> "KeyRow":
        key = decode_key(data.get("key"), credential_id)
        version = int(data.get("version") or 1)
        derivation = int(data.get("derivation_version") or version)
        if version < 1 or derivation < 1 or derivation > version:
            raise ValueError(f"key row {credential_id}: version {version}, derivation version {derivation}")
        versions = {int(n): str(f) for n, f in (data.get("versions") or {}).items()}
        rekey = data.get("rekey_from")
        return cls(key=key, version=version, derivation_version=derivation, versions=versions,
                   rekey_from=int(rekey) if rekey else None)

    def to_data(self) -> Dict[str, Any]:
        data: Dict[str, Any] = {"key": encode_key(self.key), "version": self.version,
                                "derivation_version": self.derivation_version,
                                "versions": {str(n): f for n, f in sorted(self.versions.items())}}
        if self.rekey_from:
            data["rekey_from"] = self.rekey_from
        return data

    @property
    def fingerprint(self) -> str:
        return fingerprint(self.key)

    def version_of(self, fpr: Optional[str]) -> Optional[int]:
        """The version whose key has fingerprint ``fpr`` (the current one included); None when none has."""
        if not fpr:
            return None
        if fpr == self.fingerprint:
            return self.version
        for n, known in self.versions.items():
            if known == fpr:
                return n
        return None


__all__ = ["KEY_BYTES", "KeyRow", "current_credential_id", "decode_key", "encode_key", "fingerprint", "kek_tenant",
           "version_credential_id"]
