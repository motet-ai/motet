"""
Motet - Keyed vector transform for stored embeddings

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-18

Description:
    Every embedding of tenant text (memory facts, transcript records,
    artifact chunks, the tools a person's own MCP server lists) is stored,
    logged and queried as ``E(x) = s·R·x``: a secret orthogonal map ``R`` and a scale ``s`` derived from the tenant's
    derivation version of its key (``EncryptionService.derivation_key``) for the project and surface. Cosine similarity between two vectors
    is the same before and after the map (``R`` is orthogonal, ``s`` is one
    scale for the whole space), so Valkey Search ranks transformed vectors
    exactly as it would the model's, while a vector read from the index or
    the change log is in a space no public model produced: an inversion
    model trained on the embedding model recovers nothing from it, and a
    query cannot be formed without the key.

    ``R`` is a product of ``ROUNDS`` keyed layers, each a sign flip of every
    coordinate, a Walsh-Hadamard transform over blocks of ``block`` (the
    largest power of two dividing the dimension), and a permutation of all
    coordinates. Each layer is orthogonal, so their product is; the
    permutation mixes blocks between rounds. The layers come from a
    SHAKE-256 stream of the key and the dimension, in pure Python, so the
    transform is the same bytes on every host and pinned by golden tests.
    The approximation noise the construction allows (``BETA``) is 0: noise
    costs cosine margin on every question and, against an attacker holding
    known-text pairs from the project, only raises the number of pairs a
    least-squares solve of ``R`` needs. The known limit of the transform is
    that solve: an attacker who holds the index and can place enough texts
    they know into one project. Per-project keys bound it to that project.

Dependencies:
    - cryptography (HKDF): the per-project, per-surface key from the tenant key
    - hashlib (SHAKE-256): the keyed stream the layers are drawn from

Usage:
    from motet.core.retrieval.vector_transform import transform_for

    t = transform_for(encryption_service, "acme", project_id="default", surface="memory", dim=768)
    stored = t.apply(embedding)          # what the index and the change log hold
    knn_vector = t.apply(query_vector)   # the same map on the question

Notes:
    - A vector row names the key version its vector is under (``dv``,
      ``DV_FIELD``) beside ``vt``. An emergency rotation moves the
      derivation version; the re-key step (``motet.core.retrieval.rekey``)
      moves every row whose ``dv`` is not the new version with ``remap``
      (``invert`` under the old key, ``apply`` under the new), exact because
      the map is orthogonal and ``BETA`` is 0.
    - ``VECTOR_TRANSFORM_VERSION`` is stored format: a vector row carries it
      (``vt``), and a change to the layers, the stream, the salt or ``BETA``
      is a new version and a re-embed migration. There is no untransformed
      mode: a stack without a key cannot index or query.
    - A transform is built once per (key, dimension, derivation version) and cached in-process.
    - Surfaces: ``memory`` (every memory vector row, facts and transcript
      records in one index), ``chunk`` (artifact chunks) and ``tool`` (the
      tools a person's own MCP server lists beyond its service's stored
      list, ``motet.core.mcp.person_tool_vectors``).
"""

from __future__ import annotations

import hashlib
import math
from functools import lru_cache
from typing import Any, List, Sequence

VECTOR_TRANSFORM_VERSION = 1
#: The approximation noise bound of the construction. Zero: the map is exactly orthogonal, cosine order is exact.
BETA = 0.0
ROUNDS = 3
TRANSFORM_KEY_SALT = b"motet.vector_transform.v1"
SURFACE_MEMORY = "memory"
SURFACE_CHUNK = "chunk"
SURFACE_TOOL = "tool"
#: The vector row field that names the transform version a stored vector was written under.
VT_FIELD = "vt"
#: The vector row field that names the key version (the derivation version) a stored vector was written under.
DV_FIELD = "dv"


def transform_key(tenant_key: bytes, *, project_id: str, surface: str) -> bytes:
    """The 32-byte key one project's surface vectors are transformed under."""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    if not tenant_key or not project_id or not surface:
        raise ValueError("a vector transform key needs the tenant key, a project and a surface")
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=TRANSFORM_KEY_SALT,
                info=f"{project_id}:{surface}".encode("utf-8")).derive(tenant_key)


def _block_size(dim: int) -> int:
    """The largest power of two that divides ``dim`` (the Walsh-Hadamard block)."""
    block = 1
    while dim % (block * 2) == 0:
        block *= 2
    return block


class _Stream:
    """Deterministic 32-bit words from SHAKE-256 of the key and the dimension."""

    def __init__(self, key: bytes, dim: int) -> None:
        self._shake = hashlib.shake_256(TRANSFORM_KEY_SALT + key + dim.to_bytes(4, "big"))
        self._buf = b""
        self._pos = 0
        self._drawn = 0

    def word(self) -> int:
        if self._pos + 4 > len(self._buf):
            self._drawn += 1 << 16
            self._buf = self._shake.digest(self._drawn)[self._drawn - (1 << 16):]
            self._pos = 0
        w = int.from_bytes(self._buf[self._pos:self._pos + 4], "big")
        self._pos += 4
        return w


class VectorTransform:
    """``E(x) = s·R·x`` for one key and dimension (see the module description)."""

    def __init__(self, key: bytes, dim: int) -> None:
        if dim <= 0:
            raise ValueError("a vector transform needs a positive dimension")
        self.dim = dim
        self.block = _block_size(dim)
        self.version = VECTOR_TRANSFORM_VERSION
        #: The tenant's key version the key was derived from (set by ``transform_for``; 0 for a bare transform).
        self.derivation_version = 0
        stream = _Stream(key, dim)
        self._signs: List[List[float]] = []
        self._perms: List[List[int]] = []
        for _ in range(ROUNDS):
            self._signs.append([1.0 if stream.word() & 1 else -1.0 for _ in range(dim)])
            order = list(range(dim))
            for i in range(dim - 1, 0, -1):  # Fisher-Yates over the keyed stream
                j = stream.word() % (i + 1)
                order[i], order[j] = order[j], order[i]
            self._perms.append(order)
        # The scale: one for the whole space, in [1, 1.5), so a stored norm is not the model's.
        self.scale = 1.0 + (stream.word() / 4294967296.0) * 0.5
        self._norm = 1.0 / math.sqrt(self.block)

    def _hadamard(self, x: List[float]) -> None:
        """In place: the normalised Walsh-Hadamard transform over each block of ``self.block``."""
        block = self.block
        if block == 1:
            return
        for start in range(0, self.dim, block):
            h = 1
            while h < block:
                for i in range(start, start + block, h * 2):
                    for j in range(i, i + h):
                        a, b = x[j], x[j + h]
                        x[j], x[j + h] = a + b, a - b
                h *= 2
        norm = self._norm
        for i in range(self.dim):
            x[i] *= norm

    def apply(self, vector: Sequence[float]) -> List[float]:
        """The stored form of ``vector`` (a float list of the same dimension)."""
        if len(vector) != self.dim:
            raise ValueError(f"vector of dimension {len(vector)} for a transform of dimension {self.dim}")
        x = [float(v) for v in vector]
        for signs, perm in zip(self._signs, self._perms):
            x = [v * s for v, s in zip(x, signs)]
            self._hadamard(x)
            x = [x[i] for i in perm]
        scale = self.scale
        return [v * scale for v in x]


    def invert(self, stored: Sequence[float]) -> List[float]:
        """The model's vector a stored one was made from: every layer undone, last first."""
        if len(stored) != self.dim:
            raise ValueError(f"vector of dimension {len(stored)} for a transform of dimension {self.dim}")
        inverse_scale = 1.0 / self.scale
        x = [float(v) * inverse_scale for v in stored]
        for signs, perm in zip(reversed(self._signs), reversed(self._perms)):
            unpermuted = [0.0] * self.dim
            for position, source in enumerate(perm):
                unpermuted[source] = x[position]
            x = unpermuted
            self._hadamard(x)  # the normalised Walsh-Hadamard transform is its own inverse
            x = [v * s for v, s in zip(x, signs)]
        return x


@lru_cache(maxsize=64)
def _cached(key: bytes, dim: int, derivation_version: int) -> VectorTransform:
    transform = VectorTransform(key, dim)
    transform.derivation_version = derivation_version
    return transform


def transform_under(tenant_secret: bytes, *, project_id: str, surface: str, dim: int,
                    derivation_version: int) -> VectorTransform:
    """The transform of one project's surface under a given version of the tenant's key (the re-key step)."""
    return _cached(transform_key(tenant_secret, project_id=project_id, surface=surface), dim, derivation_version)


def transform_for(encryption_service: Any, tenant_id: str, *, project_id: str, surface: str,
                  dim: int) -> VectorTransform:
    """The transform of one project's surface under the tenant's derivation version
    (``EncryptionService.derivation_key``); ``derivation_version`` names that version."""
    if encryption_service is None:
        from motet.core.security.encryption_service import get_encryption_service

        encryption_service = get_encryption_service()
    version, tenant_secret = encryption_service.derivation_key(tenant_id)
    return transform_under(tenant_secret, project_id=project_id, surface=surface, dim=dim,
                           derivation_version=version)


def remap(stored: Sequence[float], old: VectorTransform, new: VectorTransform) -> List[float]:
    """A stored vector moved from ``old``'s key to ``new``'s: no model call (``BETA = 0``, the map is exact)."""
    return new.apply(old.invert(stored))


__all__ = ["BETA", "DV_FIELD", "ROUNDS", "SURFACE_CHUNK", "SURFACE_MEMORY", "SURFACE_TOOL", "VECTOR_TRANSFORM_VERSION",
           "VT_FIELD", "VectorTransform", "remap", "transform_for", "transform_key", "transform_under"]
