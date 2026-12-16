"""
Motet - Developer Docs Meaning Index

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-10

Description:
    The meaning half of the docs search: one vector per section of the
    documentation, so a question finds the page that answers it when the two
    share no words ("invite a teammate" finds the page on adding people).

    The documentation is the same for every organization, so the platform
    builds the index once and every tenant holds a copy, as with the tool
    catalog. ``build_pass`` runs on the platform worker: it embeds the
    sections the platform holds no vector for, a few a pass, and when every
    section has one it stores the index and copies it into each tenant. A
    seat reads its tenant's copy on its first docs search (``tenant_index``)
    and ranks in memory by cosine similarity.

Dependencies:
    - motet.core.developer_docs.sections: the corpus cut into sections
    - motet.core.distributed.redis_manager: the platform's and a seat's Valkey clients
    - motet.core.tenancy.platform_copies: every tenant's copy of the index
    - numpy: the similarity ranking on a seat (imported on first search)

Usage:
    from motet.core.developer_docs.vector_index import build_pass, tenant_index

    # Platform worker, each pass of the imf.docs.index job.
    report = build_pass(service.embed_batch, model="google/embeddinggemma-2", dim=768)

    # A seat, per search.
    index = tenant_index()
    if index is not None:
        for doc_id, heading, similarity in index.nearest(service.embed_query("invite a teammate"), 40):
            ...

Notes:
    - Keys: ``motet:docs_index:data`` and ``motet:docs_index:current`` (the
      index and its version, written together), ``motet:docs_index:vectors``
      (a hash: one field per section, keyed by a digest of the section's
      text, the model and the dimension). A tenant's copy is
      ``{tenant}:docs_index`` and ``{tenant}:docs_index:version``.
    - The version is a digest of the corpus, the embedding model and its
      dimension: a changed page or another model builds a new index. Only
      sections whose text changed are embedded again.
    - Wire format: ``DXB1``, a 4-byte big-endian header length, the gzipped
      JSON header (version, model, dimension, each row's page and heading),
      then the vectors as little-endian float16 of unit length, row after row.
    - Until the first index is published, and whenever the embedding service
      does not answer, the docs search ranks by words alone.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import math
import struct
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import structlog

from motet.core.distributed.tenant_keys import product_key
from motet.core.utils.redis_decode import redis_text

from .sections import DocSection, corpus_sections

logger = structlog.get_logger(__name__)

REDIS_CLIENT_ID = "developer_docs_index"
MAGIC = b"DXB1"
PLATFORM_INDEX_KEY = product_key("docs_index:data")
PLATFORM_INDEX_CURRENT_KEY = product_key("docs_index:current")
PLATFORM_VECTORS_KEY = product_key("docs_index:vectors")

# Sections one pass of the platform's job embeds, in requests of EMBED_BATCH texts.
BUILD_SECTIONS_PER_PASS = 32
EMBED_BATCH = 8
# How long a seat uses the index it holds before it reads the copy's version again.
_RECHECK_SECONDS = 60.0

EmbedBatch = Callable[[List[str]], Sequence[Sequence[float]]]


@dataclass
class DocsIndex:
    """The docs index: each row's page and heading, and the rows' unit vectors (float16, row-major)."""

    version: str
    embedding_model: str
    dim: int
    rows: List[Tuple[str, Optional[str]]]
    vectors: bytes
    _matrix: Any = field(default=None, repr=False, compare=False)

    def nearest(self, query_vector: Sequence[float], n_results: int) -> List[Tuple[str, Optional[str], float]]:
        """The ``n_results`` sections nearest ``query_vector``: ``(doc_id, heading, cosine similarity)``, best first."""
        import numpy as np

        if not self.rows or n_results <= 0:
            return []
        query = np.asarray(query_vector, dtype=np.float32)
        if query.shape != (self.dim,):
            raise ValueError(f"a {query.shape[0] if query.ndim == 1 else query.shape}-dimension question "
                             f"against a {self.dim}-dimension docs index")
        norm = float(np.linalg.norm(query))
        if norm == 0.0:
            return []
        if self._matrix is None:
            self._matrix = np.frombuffer(self.vectors, dtype="<f2").reshape(len(self.rows), self.dim).astype(np.float32)
        scores = self._matrix @ (query / norm)
        count = min(int(n_results), len(self.rows))
        top = np.argpartition(-scores, count - 1)[:count]
        top = top[np.argsort(-scores[top], kind="stable")]
        return [(self.rows[int(i)][0], self.rows[int(i)][1], float(scores[int(i)])) for i in top]


def encode_index(index: DocsIndex) -> bytes:
    """``index`` in the wire format (see the module notes)."""
    header = gzip.compress(json.dumps({
        "version": index.version, "embedding_model": index.embedding_model, "dim": index.dim,
        "rows": [[doc_id, heading] for doc_id, heading in index.rows],
    }, sort_keys=True).encode("utf-8"), compresslevel=6)
    return MAGIC + struct.pack(">I", len(header)) + header + index.vectors


def decode_index(raw: Any) -> DocsIndex:
    """The inverse of ``encode_index``; ``ValueError`` when ``raw`` is not a docs index."""
    data = bytes(raw or b"")
    if data[:4] != MAGIC or len(data) < 8:
        raise ValueError("not a docs index")
    (length,) = struct.unpack(">I", data[4:8])
    header = json.loads(gzip.decompress(data[8:8 + length]).decode("utf-8"))
    vectors = data[8 + length:]
    rows = [(str(row[0]), (str(row[1]) if row[1] is not None else None)) for row in header.get("rows") or []]
    dim = int(header.get("dim") or 0)
    if len(vectors) != len(rows) * dim * 2:
        raise ValueError(f"docs index {header.get('version')!r}: {len(vectors)} vector bytes for {len(rows)} x {dim}")
    return DocsIndex(version=str(header["version"]), embedding_model=str(header.get("embedding_model") or ""),
                     dim=dim, rows=rows, vectors=vectors)


def index_version(corpus_digest: str, model: str, dim: int) -> str:
    """The version of the index of this corpus under this model."""
    return hashlib.sha256(f"{corpus_digest}\x00{model}\x00{dim}".encode("utf-8")).hexdigest()[:24]


def section_field(section: DocSection, model: str, dim: int) -> str:
    """The field of ``motet:docs_index:vectors`` that holds this section's vector under this model."""
    return hashlib.sha256(f"{model}\x00{dim}\x00{section.embed_text}".encode("utf-8")).hexdigest()[:32]


def unit_float16(vector: Sequence[float], dim: int) -> bytes:
    """``vector`` at unit length as little-endian float16; ``ValueError`` when it is not ``dim`` long or is zero."""
    values = [float(value) for value in vector]
    if len(values) != dim:
        raise ValueError(f"the embedding service answered {len(values)} dimensions, not {dim}")
    norm = math.sqrt(sum(value * value for value in values))
    if norm == 0.0:
        raise ValueError("the embedding service answered a zero vector")
    return struct.pack(f"<{dim}e", *(value / norm for value in values))


def _binary_client() -> Any:
    from motet.core.distributed.redis_manager import get_sync_binary_redis_client

    return get_sync_binary_redis_client(REDIS_CLIENT_ID)


def current_platform_version(redis_client: Optional[Any] = None) -> str:
    """The version ``motet:docs_index:current`` names, or ""."""
    client = redis_client if redis_client is not None else _binary_client()
    return redis_text(client.get(PLATFORM_INDEX_CURRENT_KEY))


def build_pass(embed_batch: EmbedBatch, *, model: str, dim: int, max_sections: int = BUILD_SECTIONS_PER_PASS,
               redis_client: Optional[Any] = None, copy_to_tenants: bool = True) -> Dict[str, Any]:
    """One pass of the platform's index build: embed up to ``max_sections`` sections, publish when none is left.

    Returns ``{"status", "version", "sections", "embedded", "remaining"}``;
    ``status`` is ``current`` (the published index is this corpus's),
    ``building`` (sections are left for a later pass), ``published`` or
    ``no_docs``. ``embed_batch`` embeds texts as documents; what it raises
    ends the pass, and the vectors already stored are kept.
    """
    corpus = corpus_sections()
    if not corpus.sections:
        return {"status": "no_docs", "version": "", "sections": 0, "embedded": 0, "remaining": 0}
    version = index_version(corpus.digest, model, dim)
    client = redis_client if redis_client is not None else _binary_client()
    report: Dict[str, Any] = {"status": "current", "version": version, "sections": len(corpus.sections),
                              "embedded": 0, "remaining": 0}
    if current_platform_version(client) == version:
        return report

    fields = [section_field(section, model, dim) for section in corpus.sections]
    width = dim * 2
    stored: Dict[str, bytes] = {}
    for name, raw in zip(fields, client.hmget(PLATFORM_VECTORS_KEY, fields)):
        if raw is not None and len(bytes(raw)) == width:
            stored[name] = bytes(raw)
    missing: Dict[str, str] = {}
    for name, section in zip(fields, corpus.sections):
        if name not in stored:
            missing.setdefault(name, section.embed_text)
    todo = list(missing.items())[:max(0, int(max_sections))]
    for start in range(0, len(todo), EMBED_BATCH):
        chunk = todo[start:start + EMBED_BATCH]
        vectors = list(embed_batch([text for _, text in chunk]))
        if len(vectors) != len(chunk):
            raise ValueError(f"the embedding service answered {len(vectors)} vectors for {len(chunk)} texts")
        packed = {name: unit_float16(vector, dim) for (name, _), vector in zip(chunk, vectors)}
        client.hset(PLATFORM_VECTORS_KEY, mapping=packed)
        stored.update(packed)
        report["embedded"] += len(packed)
    report["remaining"] = len(missing) - len(todo)
    if report["remaining"]:
        report["status"] = "building"
        logger.info("docs_index_building", **report)
        return report

    index = DocsIndex(version=version, embedding_model=model, dim=dim,
                      rows=[(section.doc_id, section.heading) for section in corpus.sections],
                      vectors=b"".join(stored[name] for name in fields))
    encoded = encode_index(index)
    pipe = client.pipeline(transaction=True)
    pipe.set(PLATFORM_INDEX_KEY, encoded)
    pipe.set(PLATFORM_INDEX_CURRENT_KEY, version)
    pipe.execute()
    stale = [name for name in client.hkeys(PLATFORM_VECTORS_KEY) if redis_text(name) not in stored]
    if stale:
        client.hdel(PLATFORM_VECTORS_KEY, *stale)
    report["status"] = "published"
    report["bytes"] = len(encoded)
    if copy_to_tenants:
        from motet.core.tenancy.platform_copies import copy_platform_keys

        report["copies"] = copy_platform_keys([PLATFORM_INDEX_KEY, PLATFORM_INDEX_CURRENT_KEY])
    logger.info("docs_index_published", **report)
    return report


_held: Optional[DocsIndex] = None
_held_key: str = ""
_checked_at: float = 0.0


def tenant_index(*, redis_client: Optional[Any] = None) -> Optional[DocsIndex]:
    """The docs index this process reads (a seat: its tenant's copy), or None while none is published.

    The index is held in memory; the copy's version is read again at most
    once a minute, and the index only when the version changed.
    """
    global _held, _held_key, _checked_at
    from motet.core.tenancy.platform_copies import read_key

    version_key = read_key(PLATFORM_INDEX_CURRENT_KEY)
    now = time.monotonic()
    if redis_client is None and _held_key == version_key and _checked_at and now - _checked_at < _RECHECK_SECONDS:
        return _held
    if redis_client is None:
        from motet.core.distributed.redis_manager import get_portal_redis_client

        client = get_portal_redis_client(REDIS_CLIENT_ID, binary=True)
    else:
        client = redis_client
    version = redis_text(client.get(version_key))
    held = _held if _held_key == version_key else None
    if not version:
        held = None
    elif held is None or held.version != version:
        raw = client.get(read_key(PLATFORM_INDEX_KEY))
        held = decode_index(raw) if raw else None
        if held is not None:
            logger.info("docs_index_loaded", version=held.version, sections=len(held.rows), dim=held.dim)
    _held, _held_key, _checked_at = held, version_key, now
    return held


def forget_held_index() -> None:
    """Drop the index this process holds (tests, and a process that changes the tenant it serves)."""
    global _held, _held_key, _checked_at
    _held, _held_key, _checked_at = None, "", 0.0


__all__ = [
    "BUILD_SECTIONS_PER_PASS", "DocsIndex", "EMBED_BATCH", "PLATFORM_INDEX_CURRENT_KEY", "PLATFORM_INDEX_KEY",
    "PLATFORM_VECTORS_KEY", "build_pass", "current_platform_version", "decode_index", "encode_index",
    "forget_held_index", "index_version", "section_field", "tenant_index", "unit_float16",
]
