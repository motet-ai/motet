"""
Motet - Function Discovery Lexical Ranking

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    The keyword half of function discovery's hybrid search, as a mixin of
    ``FunctionDiscoveryVectorStore``: tokenizing (``_normalize_token``'s light
    stemming, ``_tokenize_meaningful`` dropping filler words), the text an
    entry is matched on (name, description and keywords, the same signal the
    embedded document carries), the cached ``_KeywordIndex`` built from the
    store's entries, BM25-style ranking with partial credit for prefix and
    stem matches (``_rank_by_keywords``) and the
    synonym clusters a query is expanded with (browse/browser, read/get/fetch,
    ...).

    ``search_functions`` on the store fuses this ranking with the vector
    half by reciprocal rank. A search's side pool (entries outside the
    catalog) is scored by the same function with the catalog's IDF table
    and length norm (``_rank_by_keywords(extra_entries=...)``), in the same
    ranked list; a token the table has never seen takes its maximum weight.

Dependencies:
    - motet.core.tools.fd_keyword_index: _KeywordIndex, the token sets and IDF table
    - structlog: the keyword index build is logged at debug

Usage:
    class FunctionDiscoveryVectorStore(..., FunctionDiscoveryLexicalMixin):
        ...

    tokens = store._expand_with_synonyms(store._tokenize_meaningful("browse the news site"))
    ranked = store._rank_by_keywords(tokens, limit=60)  # [(doc_id, score), ...]

Notes:
    - The mixin ranks the store's ``_search_entries()`` (its own entries and,
      for a tenant store, the platform blob's) and caches the index on
      ``_keyword_index_cache``; the cache is rebuilt when the entry count,
      index version, blob version or content hashes change.
    - Term frequency is set-based, so ``_BM25_K1`` only shapes the length
      normalisation curve.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Dict, Iterable, List, Optional, Tuple
import re

import structlog

from .fd_keyword_index import _KeywordIndex

logger = structlog.get_logger(__name__)


class FunctionDiscoveryLexicalMixin:
    """Keyword-half tokenizing and ranking for FunctionDiscoveryVectorStore."""

    if TYPE_CHECKING:
        # The host store's state (FunctionDiscoveryVectorStore).
        _id_to_entry: Dict[str, Dict[str, Any]]
        _index_version: Optional[int]
        _keyword_index_cache: Optional["_KeywordIndex"]

        def _search_entries(self) -> Dict[str, Dict[str, Any]]: ...

    _COMMON_QUERY_WORDS = {
        "the", "a", "an", "and", "or", "in", "on", "at", "to", "for", "of", "with",
        "by", "from", "is", "are", "was", "were", "be", "this", "that", "it", "as",
    }

    # BM25 parameters for the keyword half. Term frequency is set-based (0/1) per
    # document, so k1 only shapes the length-normalization curve.
    _BM25_K1 = 1.2
    _BM25_B = 0.75

    # Credit for a prefix/stem match relative to an exact token match.
    _PREFIX_MATCH_WEIGHT = 0.35

    # Generic synonym clusters for lightweight expansion in relevance boosting.
    _SYNONYM_CLUSTERS = [
        {"browse", "browser", "visit", "open", "navigate"},
        {"read", "get", "fetch", "retrieve", "lookup"},
        {"search", "find", "discover", "lookup"},
        {"news", "headline", "headlines", "article", "articles"},
        {"url", "website", "web", "webpage", "site"},
    ]

    @classmethod
    def _normalize_token(cls, token: str) -> str:
        token = (token or "").strip().lower()
        if not token:
            return ""
        # Lightweight stemming keeps matching broad without heavy dependencies.
        if len(token) > 5 and token.endswith("ing"):
            token = token[:-3]
        elif len(token) > 4 and token.endswith("ed"):
            token = token[:-2]
        elif len(token) > 4 and token.endswith("es"):
            token = token[:-2]
        elif len(token) > 3 and token.endswith("s"):
            token = token[:-1]
        return token

    @classmethod
    def _tokenize_meaningful(cls, text: str) -> List[str]:
        normalized = (text or "").replace("_", " ").replace("--", " ").lower()
        raw_tokens = re.split(r"[^a-z0-9]+", normalized)
        tokens: List[str] = []
        for token in raw_tokens:
            norm = cls._normalize_token(token)
            if not norm or norm in cls._COMMON_QUERY_WORDS or len(norm) <= 1:
                continue
            tokens.append(norm)
        return tokens

    @classmethod
    def _entry_searchable_text(cls, entry: Dict[str, Any]) -> str:
        """
        Text the keyword half matches against for one indexed entry.

        Mirrors the embedded document (name + description + keywords) so both
        halves of hybrid search see the same signal.
        """
        keywords = entry.get("keywords") or []
        return " ".join(
            [
                str(entry.get("tool_name") or ""),
                str(entry.get("workflow_function_name") or ""),
                str(entry.get("command_type") or ""),
                str(entry.get("skill_name") or ""),
                str(entry.get("description") or ""),
                " ".join(str(k) for k in keywords),
            ]
        ).lower()

    def _get_keyword_index(self) -> "_KeywordIndex":
        """Return the cached tokenized corpus + IDF table, rebuilding when entries change."""
        entries = self._search_entries()
        fingerprint = (
            len(entries),
            self._index_version,
            getattr(self, "_catalog_blob_version", ""),
            hash(tuple(sorted((entries.get(k) or {}).get("content_hash") or k for k in entries))),
        )
        cached: Optional[_KeywordIndex] = getattr(self, "_keyword_index_cache", None)
        if cached is not None and cached.fingerprint == fingerprint:
            return cached

        doc_tokens: Dict[str, set] = {}
        df: Dict[str, int] = {}
        for doc_id, entry in entries.items():
            tokens = set(self._tokenize_meaningful(self._entry_searchable_text(entry)))
            if not tokens:
                continue
            doc_tokens[doc_id] = tokens
            for token in tokens:
                df[token] = df.get(token, 0) + 1

        index = _KeywordIndex(
            doc_tokens,
            df,
            fingerprint,
            k1=self._BM25_K1,
            b=self._BM25_B,
            normalize=self._normalize_token,
        )
        self._keyword_index_cache = index
        logger.debug(
            "function_discovery_keyword_index_built",
            doc_count=index.n_docs,
            vocab_size=len(df),
            avg_doc_len=round(index.avgdl, 2),
        )
        return index

    def _rank_by_keywords(
        self,
        expanded_query_tokens: Iterable[str],
        *,
        limit: Optional[int] = None,
        extra_entries: Optional[Dict[str, Dict[str, Any]]] = None,
    ) -> List[Tuple[str, float]]:
        """
        BM25-style keyword ranking over the entry manifest.

        Scores each indexed document by the IDF of the query tokens it contains,
        normalized for document length. Term frequency is set-based, so a token
        counts once per document and only its IDF and the document length matter.
        Without IDF, generic tokens (get / content / web) scored the same as
        discriminative ones and every sibling in a large MCP family tied.

        Args:
            expanded_query_tokens: Normalized query tokens, synonym-expanded.
            limit: Truncate to this many results; None returns all matches.
            extra_entries: Entries outside the catalog (a search's side pool) scored the same way, with the
                catalog's IDF table and length norm, and ranked in the same list before the limit.

        Returns:
            (doc_id, score) pairs sorted by descending score.
        """
        keyword_index = self._get_keyword_index()
        tokens = set(expanded_query_tokens)
        if not tokens:
            return []

        candidates: Iterable[Tuple[str, set]] = keyword_index.doc_tokens.items()
        if extra_entries:
            extra = {doc_id: set(self._tokenize_meaningful(self._entry_searchable_text(entry)))
                     for doc_id, entry in extra_entries.items()}
            candidates = [*keyword_index.doc_tokens.items(), *((d, t) for d, t in extra.items() if t)]

        scored: List[Tuple[str, float]] = []
        for doc_id, doc_tokens in candidates:
            norm = keyword_index.length_norm(len(doc_tokens))
            score = 0.0
            for token in tokens:
                if token in doc_tokens:
                    score += keyword_index.idf(token) * norm
                elif len(token) >= 4 and any(
                    dt.startswith(token) or token.startswith(dt) for dt in doc_tokens
                ):
                    score += keyword_index.idf(token) * norm * self._PREFIX_MATCH_WEIGHT
            if score > 0:
                scored.append((doc_id, score))

        scored.sort(key=lambda pair: pair[1], reverse=True)
        return scored if limit is None else scored[:limit]

    @classmethod
    def _expand_with_synonyms(cls, tokens: List[str]) -> List[str]:
        expanded: set[str] = set(tokens)
        token_set = set(tokens)
        for cluster in cls._SYNONYM_CLUSTERS:
            normalized_cluster = {cls._normalize_token(term) for term in cluster}
            if token_set.intersection(normalized_cluster):
                expanded.update(normalized_cluster)
        return list(expanded)
