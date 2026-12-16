"""
Motet - Terms: the index tokenizer, keyed term handles and BM25

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-20

Description:
    The one tokenizer the sealed term index uses for the text it indexes and
    for the question it is asked (``tokenize``): lowercase; a token is a run
    of letters and digits with ``-``, ``.``, ``/`` and ``'`` allowed inside
    it, so ``CC-3``, ``3.8.2``, ``KX7-004418-B`` and ``X-HF-Signature`` are
    one term each, and a joined token also yields its parts; stopwords and
    one-character tokens are dropped; a purely alphabetic token is stemmed
    (Porter, the runtime's own ``porter`` module). A term's handle (``handle``) is the urlsafe base64 of its
    HMAC-SHA256 under the index key, cut to 22 characters: nothing readable
    leaves this module. The index key (``index_key``) is derived from the
    tenant's key with HKDF-SHA256 for one project and surface, so no handle
    is shared across projects, tenants or surfaces. ``bm25`` scores
    candidates from term counts alone.

Dependencies:
    - motet.core.retrieval.porter: the stemmer (stored format, owned here)
    - cryptography: HKDF
    - hmac, hashlib, base64: the handle

Usage:
    from motet.core.retrieval.terms import bm25, handle, index_key, tokenize

    key = index_key(tenant_key, project_id="default", surface="chunk")
    handles = [handle(key, term) for term in tokenize("Serial number KX7-004418-B")]

Notes:
    - The tokenizer, the HKDF salt and info, the handle length and the BM25
      constants are stored format: ``tests/unit/core/retrieval/test_terms.py``
      pins them, and a change ships as a data migration that rebuilds the
      postings.
    - The scorers that run over opened text (the artifact retriever's
      ``lexical_score``, conversation search's ``keyword_coverage``, memory
      recall's keyword relevance) keep their own tokenizers; this one
      decides what the index can find, not how an opened candidate ranks.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import math
import re
from typing import Dict, Iterable, List, Mapping, Sequence, Tuple

from motet.core.retrieval.porter import stem as porter_stem

# Stored format (see the module notes): a change to any of these rebuilds every project's postings.
INDEX_KEY_SALT = b"motet.term_index.v1"
HANDLE_CHARS = 22
BM25_K1 = 1.2
BM25_B = 0.75

_TOKEN = re.compile(r"[0-9a-zÀ-￿]+(?:[-./'][0-9a-zÀ-￿]+)*")
_JOINER = re.compile(r"[-./']")
_ALPHA = re.compile(r"^[a-z]+$")

STOPWORDS = frozenset("""
a about above after again against all also am an and any are around as ask at be because been before being below
between both but by can could did do does doing down during each few for from further get give had has have having
he her here hers him his how i if in into is it its me more most my no nor not of off on once only or other our ours
out over own same she should so some such than that the their theirs them then there these they this those through to
too under until up very was we were what when where which while who whom why will with would you your yours
""".split())


def stem(word: str) -> str:
    """The Porter stem of an alphabetic word (``porter.stem``); any other token is itself."""
    if not _ALPHA.match(word) or len(word) < 3:
        return word
    return porter_stem(word)


def tokenize(text: str) -> List[str]:
    """The index terms of ``text``, in order, repeats kept (the counts are the index's term frequencies)."""
    terms: List[str] = []
    for token in _TOKEN.findall((text or "").lower()):
        candidates = [token]
        if _JOINER.search(token):
            candidates.extend(_JOINER.split(token))
        for candidate in candidates:
            if len(candidate) < 2 or candidate in STOPWORDS:
                continue
            terms.append(stem(candidate))
    return terms


def index_key(tenant_key: bytes, *, project_id: str, surface: str) -> bytes:
    """The 32-byte key the handles of one project's surface are taken under."""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    if not tenant_key or not project_id or not surface:
        raise ValueError("a term index key needs the tenant key, a project and a surface")
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=INDEX_KEY_SALT,
                info=f"{project_id}:{surface}".encode("utf-8")).derive(tenant_key)


def handle(key: bytes, term: str) -> str:
    """The term's handle under ``key``: urlsafe base64 of HMAC-SHA256, ``HANDLE_CHARS`` long."""
    digest = hmac.new(key, term.encode("utf-8"), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")[:HANDLE_CHARS]


def term_counts(key: bytes, text: str) -> Dict[str, int]:
    """Handle to count for every term of ``text``."""
    counts: Dict[str, int] = {}
    for term in tokenize(text):
        h = handle(key, term)
        counts[h] = counts.get(h, 0) + 1
    return counts


def bm25(
    query_handles: Sequence[str],
    postings: Mapping[str, Mapping[str, int]],
    doc_lengths: Mapping[str, int],
    *,
    doc_count: int,
    k1: float = BM25_K1,
    b: float = BM25_B,
) -> List[Tuple[str, float]]:
    """Candidates scored by BM25, best first.

    ``postings`` maps a query handle to the documents that hold it and the
    term's count in each; ``doc_lengths`` the length in terms of every
    document named; ``doc_count`` how many documents the surface indexes.
    """
    if doc_count <= 0 or not query_handles:
        return []
    lengths = {d: max(1, int(n)) for d, n in doc_lengths.items()}
    avg_len = (sum(lengths.values()) / len(lengths)) if lengths else 1.0
    scores: Dict[str, float] = {}
    for h in dict.fromkeys(query_handles):
        docs = postings.get(h) or {}
        if not docs:
            continue
        idf = math.log(1.0 + (doc_count - len(docs) + 0.5) / (len(docs) + 0.5))
        for doc, count in docs.items():
            freq = float(count)
            norm = k1 * (1.0 - b + b * lengths.get(doc, avg_len) / avg_len)
            scores[doc] = scores.get(doc, 0.0) + idf * (freq * (k1 + 1.0)) / (freq + norm)
    return sorted(scores.items(), key=lambda pair: (-pair[1], pair[0]))


# A term in more than this share of a surface's documents is dropped from scoring as uninformative, once the
# surface holds enough documents for the share to mean something (below the floor every term is kept).
INFORMATIVE_MAX_SHARE = 1.0 / 3.0
INFORMATIVE_MIN_DOCS = 30


def informative(query_handles: Iterable[str], postings: Mapping[str, Mapping[str, int]], *, doc_count: int,
                max_share: float = INFORMATIVE_MAX_SHARE) -> List[str]:
    """The query handles worth scoring: those with a posting, minus the ones in most of a large surface's documents.

    A query whose every term is common keeps its rarest term, so it still
    names candidates.
    """
    if doc_count <= 0:
        return []
    present = [h for h in dict.fromkeys(query_handles) if postings.get(h)]
    if doc_count < INFORMATIVE_MIN_DOCS:
        return present
    limit = max(1, int(doc_count * max_share))
    kept = [h for h in present if len(postings[h]) <= limit]
    if kept or not present:
        return kept
    return [min(present, key=lambda h: len(postings[h]))]


__all__ = ["BM25_B", "BM25_K1", "HANDLE_CHARS", "INDEX_KEY_SALT", "INFORMATIVE_MAX_SHARE", "INFORMATIVE_MIN_DOCS",
           "STOPWORDS", "bm25", "handle", "index_key", "informative", "stem", "term_counts", "tokenize"]
