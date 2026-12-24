"""
Motet - Sealed term index: keyed term postings for lexical retrieval

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-18

Description:
    The lexical candidate source for a surface of sealed text (artifact
    chunks, transcript records): every indexed text's terms are hashed
    under the project's index key (``terms.handle``) and the handles go
    into posting lists in the tenant's working set. A question's terms are
    hashed the same way, so the postings name a deterministic candidate set
    over the whole project, scored by BM25 from counts alone, before any
    row is opened. Nothing readable is stored.

    The postings are sorted sets, so they are (zset, member, score) index
    entries like a memory row's ``idx:*`` members, ride a row's change-log
    entry and are restored by a tenant rebuild:

    - ``tidx:{project}:{surface}:t:{handle}``: member document id, score the
      term's count in it
    - ``tidx:{project}:{surface}:docs``: member document id, score its length
      in terms (its cardinality is the surface's document count)
    - ``tidx:{project}:{surface}:d:{doc}``: member handle, score count; what
      removes a document's postings without opening it

Dependencies:
    - motet.core.retrieval.terms: tokenizer, handles, BM25
    - motet.core.distributed.tenant_keys: the tenant prefix
    - motet.core.security.encryption_service: the tenant's derivation
      version of its key (``derivation_key``), which the index key derives from

Usage:
    index = TermIndex.for_tenant(tenant_id, project_id="default", surface="chunk")
    entries = index.entries(doc_id, text)              # (logical zset, member, score) to zadd and to log
    index.queue_add(pipe, doc_id, text)                 # the zadds, on a tenant-prefixed pipeline
    index.queue_remove(pipe, doc_id, redis)             # reads d:{doc}, then zrems
    for doc_id, score in index.candidates(redis, question, limit=20): ...

Notes:
    - A document whose row is gone (an expired chunk) can still be named by
      its postings; a reader that finds no row for a candidate calls
      ``queue_remove`` for it, so the index heals as it is used.
    - Key derivation is per tenant, project and surface, from the
      derivation version of the tenant's key; a handle says nothing outside
      the postings it is in. An emergency rotation moves the derivation
      version and the re-key step (``motet.core.retrieval.rekey``) indexes
      every document again under it (``TermIndex.under`` is the index under
      a named version's key).
    - ``candidates`` is a pipeline of ZRANGE WITHSCORES per query handle,
      one ZCARD and one ZSCORE per candidate; no key is read whole.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence, Tuple

from motet.core.distributed.tenant_keys import decode_redis_id, tenant_key
from motet.core.retrieval.terms import bm25, handle, index_key, informative, term_counts, tokenize

SURFACE_CHUNK = "chunk"
SURFACE_EXCHANGE = "exchange"
SURFACE_FACT = "fact"

IndexEntry = Tuple[str, str, float]


class TermIndex:
    """One project's term postings for one surface, under one derived key."""

    def __init__(self, *, tenant_id: str, project_id: str, surface: str, key: bytes) -> None:
        if not tenant_id or not project_id or not surface:
            raise ValueError("a term index needs a tenant, a project and a surface")
        self.tenant_id = tenant_id
        self.project_id = project_id
        self.surface = surface
        self._key = key
        self._logical_prefix = f"tidx:{project_id}:{surface}:"

    @classmethod
    def for_tenant(cls, tenant_id: str, *, project_id: str, surface: str, encryption_service: Any = None) -> "TermIndex":
        """The index under the key derived from the tenant's derivation version (``EncryptionService.derivation_key``)."""
        if encryption_service is None:
            from motet.core.security.encryption_service import get_encryption_service

            encryption_service = get_encryption_service()
        _version, tenant_secret = encryption_service.derivation_key(tenant_id)
        return cls.under(tenant_secret, tenant_id=tenant_id, project_id=project_id, surface=surface)

    @classmethod
    def under(cls, tenant_secret: bytes, *, tenant_id: str, project_id: str, surface: str) -> "TermIndex":
        """The index under the key derived from a given version of the tenant's key (the re-key step)."""
        return cls(tenant_id=tenant_id, project_id=project_id, surface=surface,
                   key=index_key(tenant_secret, project_id=project_id, surface=surface))

    # --- keys ---------------------------------------------------------------

    def logical(self, name: str) -> str:
        """A key of this index without the tenant prefix (as the change log names it)."""
        return self._logical_prefix + name

    def key(self, name: str) -> str:
        return tenant_key(self.tenant_id, self.logical(name))

    def term_key(self, h: str) -> str:
        return self.logical(f"t:{h}")

    def doc_key(self, doc_id: str) -> str:
        return self.logical(f"d:{doc_id}")

    @property
    def docs_key(self) -> str:
        return self.logical("docs")

    # --- writes -------------------------------------------------------------

    def entries(self, doc_id: str, text: str) -> List[IndexEntry]:
        """The (logical zset, member, score) entries that index ``text`` as ``doc_id``; empty for no terms."""
        counts = term_counts(self._key, text)
        if not counts:
            return []
        out: List[IndexEntry] = [(self.docs_key, doc_id, float(sum(counts.values())))]
        for h, count in counts.items():
            out.append((self.term_key(h), doc_id, float(count)))
            out.append((self.doc_key(doc_id), h, float(count)))
        return out

    def queue_add(self, pipe: Any, doc_id: str, text: str, *, expires_at: Optional[float] = None) -> List[IndexEntry]:
        """Queue the zadds that index ``text``; the entries, for the caller's change-log record."""
        entries = self.entries(doc_id, text)
        for zset, member, score in entries:
            pipe.zadd(tenant_key(self.tenant_id, zset), {member: score})
        if entries and expires_at:
            pipe.expireat(self.key(f"d:{doc_id}"), int(expires_at))
        return entries

    def handles_of(self, redis: Any, doc_id: str) -> List[str]:
        """The handles a document's postings hold, from its ``d:`` set."""
        return [str(decode_redis_id(m)) for m in (redis.zrange(self.key(f"d:{doc_id}"), 0, -1) or [])]

    def queue_remove(self, pipe: Any, doc_id: str, redis: Any) -> int:
        """Queue the removal of ``doc_id``'s postings (read first from its ``d:`` set); how many handles."""
        handles = self.handles_of(redis, doc_id)
        for h in handles:
            pipe.zrem(self.key(f"t:{h}"), doc_id)
        pipe.zrem(self.key("docs"), doc_id)
        pipe.delete(self.key(f"d:{doc_id}"))
        return len(handles)

    # --- reads --------------------------------------------------------------

    def query_handles(self, question: str) -> List[str]:
        return [handle(self._key, term) for term in dict.fromkeys(tokenize(question))]

    def candidates(self, redis: Any, question: str, *, limit: int = 20) -> List[Tuple[str, float]]:
        """Document ids that share an informative term with ``question``, best BM25 first, at most ``limit``."""
        handles = self.query_handles(question)
        if not handles:
            return []
        pipe = redis.pipeline()
        for h in handles:
            pipe.zrange(self.key(f"t:{h}"), 0, -1, withscores=True)
        pipe.zcard(self.key("docs"))
        replies = pipe.execute()
        doc_count = int(replies[-1] or 0)
        postings: Dict[str, Dict[str, int]] = {}
        for h, reply in zip(handles, replies[:-1]):
            docs = {str(decode_redis_id(member)): int(score) for member, score in (reply or [])}
            if docs:
                postings[h] = docs
        scored_handles = informative(handles, postings, doc_count=doc_count)
        named = {doc for h in scored_handles for doc in postings.get(h, {})}
        if not named:
            return []
        docs_sorted = sorted(named)
        pipe = redis.pipeline()
        for doc in docs_sorted:
            pipe.zscore(self.key("docs"), doc)
        lengths = {doc: int(length or 0) for doc, length in zip(docs_sorted, pipe.execute())}
        return bm25(scored_handles, postings, lengths, doc_count=doc_count)[: max(1, int(limit))]


def as_zadds(entries: Sequence[IndexEntry], tenant_id: str) -> List[Tuple[str, str, float]]:
    """The entries with their tenant-prefixed zset keys (what a direct zadd needs)."""
    return [(tenant_key(tenant_id, zset), member, score) for zset, member, score in entries]


__all__ = ["IndexEntry", "SURFACE_CHUNK", "SURFACE_EXCHANGE", "SURFACE_FACT", "TermIndex", "as_zadds"]
