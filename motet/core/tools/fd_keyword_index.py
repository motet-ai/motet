"""
Motet - Function Discovery Keyword Index

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-05

Description:
    ``_KeywordIndex`` is the tokenized corpus and IDF table behind the keyword
    half of function discovery's hybrid search: per document, the set of
    stemmed tokens from its name, description and keywords; per token, its
    document frequency. ``idf`` is Robertson-Sparck-Jones IDF floored above
    zero, and ``length_norm`` is BM25 length normalisation for a set-based
    (tf = 1) match.

    The store builds one from its entry map and caches it until the entries
    change (``fingerprint``), so a token every sibling of a large MCP family
    shares weighs almost nothing and a rare token dominates.

Dependencies:
    - math: IDF logarithm

Usage:
    from motet.core.tools.fd_keyword_index import _KeywordIndex

    index = _KeywordIndex(
        {"tool:a": {"send", "email"}, "tool:b": {"list", "email"}},
        {"send": 1, "email": 2, "list": 1},
        fingerprint=(2, 1, 0),
        k1=1.2, b=0.75, normalize=str.lower,
    )
    index.idf("send") > index.idf("email")
    index.length_norm(2)

Notes:
    - ``idf`` normalises (stems) the token before the lookup: document
      frequencies are keyed by stemmed token, and an unstemmed miss would
      read as maximally rare.
"""

from __future__ import annotations

from typing import Any, Callable, Dict, Tuple
import math


class _KeywordIndex:
    """
    Tokenized corpus + IDF table for the keyword half of hybrid search.

    Built from ``_id_to_entry`` and cached until the entry map changes. Exists so
    keyword ranking can weight terms by discriminative power instead of counting
    raw hits: a token present in every sibling of a large MCP family contributes
    almost nothing, while a rare token dominates.
    """

    __slots__ = (
        "doc_tokens",
        "n_docs",
        "avgdl",
        "fingerprint",
        "_df",
        "_idf_cache",
        "_k1",
        "_b",
        "_normalize",
    )

    def __init__(
        self,
        doc_tokens: Dict[str, set],
        df: Dict[str, int],
        fingerprint: Tuple[Any, ...],
        *,
        k1: float,
        b: float,
        normalize: Callable[[str], str],
    ) -> None:
        self.doc_tokens = doc_tokens
        self._df = df
        self.fingerprint = fingerprint
        self.n_docs = len(doc_tokens)
        total_len = sum(len(tokens) for tokens in doc_tokens.values())
        self.avgdl = (total_len / float(self.n_docs)) if self.n_docs else 0.0
        self._idf_cache: Dict[str, float] = {}
        self._k1 = k1
        self._b = b
        self._normalize = normalize

    def idf(self, token: str) -> float:
        """
        Robertson-Sparck-Jones IDF, floored so a ubiquitous term still scores > 0.

        The token is stemmed before lookup. Document frequencies are keyed by
        stemmed token, so an unstemmed argument would miss the table and be
        treated as maximally rare — silently inverting its weight.
        """
        cached = self._idf_cache.get(token)
        if cached is not None:
            return cached
        if self.n_docs <= 0:
            value = 0.0
        else:
            df = self._df.get(self._normalize(token), 0)
            value = max(
                math.log(1.0 + ((self.n_docs - df + 0.5) / (df + 0.5))), 0.01
            )
        self._idf_cache[token] = value
        return value

    def length_norm(self, doc_len: int) -> float:
        """BM25 length normalization for a set-based (tf = 1) match."""
        if self.avgdl <= 0:
            return 1.0
        denom = 1.0 + self._k1 * (
            1.0 - self._b + self._b * (float(doc_len) / self.avgdl)
        )
        return (self._k1 + 1.0) / denom
