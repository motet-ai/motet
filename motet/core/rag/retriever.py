"""
Motet - Artifact RAG Retriever

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-24

Description:
    Query-time artifact retrieval for the agent's file search: it embeds
    the question, searches the tenant's chunk index in the asker's scope,
    fuses vector and keyword ranks in application code, and selects the
    chunks that fit ``top_k`` and the token budget (the search tool turns
    them into passages).

Dependencies:
    - ArtifactChunkRepository for Valkey Search access
    - ArtifactRagSelection and ArtifactRetrievalScope for structured results

Usage:
    retriever = ArtifactRagRetriever(repository=repository, embedding_fn=embedding_service.embed)
    selection = retriever.retrieve(query_text="What does the PDF say?", tenant_id="tenant", ...)

Notes:
    - Token budgeting uses a lightweight character approximation to avoid
      adding tokenizer dependencies to the worker image.
    - Hybrid retrieval runs in application code over the opened text of the
      candidates: the index holds vectors and filter fields, never text, so
      the lexical half is the term index's candidates scored here.
    - Outside conversation scope the current conversation's chunks within
      ``CONVERSATION_CLOSE_FRACTION`` of the best fused score come first
      (hybrid retrieval only); a clearly better passage elsewhere keeps its place.
    - A chunk whose text (``content_hash``) is already selected is skipped:
      several copies of one file, or a paragraph repeated in it, give one
      passage, the best-ranked copy.
"""

from __future__ import annotations

import re
from collections import Counter
from typing import Any, Optional

from .repository import ArtifactChunkRepository
from .types import ArtifactChunkSearchResult, ArtifactRagSelection, ArtifactRetrievalScope

# How many lexical candidates the term index names per result wanted (opened and scored before fusion).
LEXICAL_CANDIDATES_PER_RESULT = 4
# Reciprocal-rank fusion's constant: how much a rank-1 hit outweighs rank 2 (60 is the usual choice).
RRF_K = 60.0
# Outside conversation scope, a chunk of the current conversation's files whose fused score is within this
# fraction of the best comes first: the conversation's files lead among close matches, never over a clearly
# better passage elsewhere. Relative, because reciprocal-rank scores of the first few ranks differ by about 0.001.
CONVERSATION_CLOSE_FRACTION = 0.9

_TOKEN_RE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]*")
_HEADING_PREFIX_RE = re.compile(r"^\s*(?:#{1,6}\s+|(?:section|article|chapter|part)\s+[\w.-]+[:.)]?\s+|\d+(?:\.\d+)*[:.)]?\s+)", re.IGNORECASE)
_STOPWORDS = {
    "a",
    "about",
    "above",
    "after",
    "again",
    "against",
    "all",
    "also",
    "am",
    "an",
    "and",
    "any",
    "are",
    "around",
    "as",
    "ask",
    "at",
    "be",
    "because",
    "been",
    "before",
    "being",
    "below",
    "between",
    "both",
    "but",
    "by",
    "can",
    "could",
    "did",
    "do",
    "does",
    "doing",
    "down",
    "during",
    "each",
    "few",
    "for",
    "from",
    "further",
    "get",
    "give",
    "had",
    "has",
    "have",
    "having",
    "he",
    "her",
    "here",
    "hers",
    "him",
    "his",
    "how",
    "i",
    "if",
    "in",
    "into",
    "is",
    "it",
    "its",
    "me",
    "more",
    "most",
    "my",
    "no",
    "nor",
    "not",
    "of",
    "off",
    "on",
    "once",
    "only",
    "or",
    "other",
    "our",
    "ours",
    "out",
    "over",
    "own",
    "please",
    "show",
    "should",
    "so",
    "some",
    "such",
    "that",
    "the",
    "their",
    "theirs",
    "them",
    "then",
    "there",
    "these",
    "they",
    "this",
    "those",
    "through",
    "to",
    "under",
    "until",
    "up",
    "us",
    "use",
    "was",
    "we",
    "were",
    "what",
    "when",
    "where",
    "which",
    "while",
    "who",
    "whom",
    "why",
    "will",
    "with",
    "would",
    "you",
    "your",
    "yours",
}


class ArtifactRagRetriever:
    """Query-time artifact chunk retrieval and formatting."""

    def __init__(
        self,
        *,
        repository: ArtifactChunkRepository,
        embedding_fn: Any,
    ) -> None:
        self._repository = repository
        self._embedding_fn = embedding_fn

    @staticmethod
    def _approx_tokens(text: str) -> int:
        return max(1, (len(text or "") + 3) // 4)

    @staticmethod
    def _terms(text: str) -> list[str]:
        return [
            term
            for term in _TOKEN_RE.findall((text or "").lower())
            if len(term) > 1 and term not in _STOPWORDS
        ]

    @classmethod
    def _meaningful_query_terms(cls, query_text: str) -> list[str]:
        """Return de-duplicated query terms that should influence lexical rank."""

        return list(dict.fromkeys(cls._terms(query_text)))

    @classmethod
    def _query_phrases(cls, query_text: str) -> list[str]:
        """Return contiguous meaningful phrases worth exact-match reranking."""

        terms = cls._meaningful_query_terms(query_text)
        if len(terms) < 2:
            return []
        phrases = [" ".join(terms)]
        phrases.extend(f"{left} {right}" for left, right in zip(terms, terms[1:]))
        return list(dict.fromkeys(phrases))

    @staticmethod
    def _candidate_headings(text: str) -> list[str]:
        """Extract likely section headings without relying on source-specific metadata."""

        headings: list[str] = []
        for raw_line in (text or "").splitlines()[:12]:
            line = raw_line.strip()
            if not line or len(line) > 140:
                continue
            words = _TOKEN_RE.findall(line)
            uppercase_letters = sum(1 for char in line if char.isupper())
            letters = sum(1 for char in line if char.isalpha())
            has_heading_prefix = bool(_HEADING_PREFIX_RE.match(line))
            is_all_caps_heading = letters > 0 and uppercase_letters / letters >= 0.65
            is_short_title = (
                len(words) <= 10
                and len(line) <= 90
                and not line.endswith((".", "?", "!"))
                and bool(words)
            )
            if has_heading_prefix or is_all_caps_heading or is_short_title:
                headings.append(line)
        return headings

    @classmethod
    def lexical_score(cls, query_text: str, chunk: ArtifactChunkSearchResult) -> float:
        """Return a lightweight keyword/phrase score for one chunk."""

        query_terms = cls._meaningful_query_terms(query_text)
        if not query_terms:
            return 0.0
        query_counts = Counter(query_terms)
        haystack = f"{chunk.filename or ''}\n{chunk.content_text or ''}".lower()
        doc_terms = Counter(cls._terms(haystack))
        matched = sum(min(count, doc_terms.get(term, 0)) for term, count in query_counts.items())
        term_score = matched / max(1, sum(query_counts.values()))

        query_phrase = " ".join(query_terms)
        phrase_score = 0.0
        if query_phrase and query_phrase in haystack:
            phrase_score = 0.35
        else:
            bigrams = [phrase for phrase in cls._query_phrases(query_text) if phrase != query_phrase]
            if bigrams:
                phrase_score = 0.2 * (sum(1 for phrase in bigrams if phrase in haystack) / len(bigrams))

        filename_score = 0.1 if chunk.filename and any(term in chunk.filename.lower() for term in query_terms) else 0.0
        return min(1.0, term_score + phrase_score + filename_score)

    @classmethod
    def rerank_boost(cls, query_text: str, chunk: ArtifactChunkSearchResult) -> float:
        """Return generic deterministic boosts for likely section-title and exact phrase matches."""

        query_terms = cls._meaningful_query_terms(query_text)
        if not query_terms:
            return 0.0

        query_term_set = set(query_terms)
        boosts = 0.0
        haystack = f"{chunk.filename or ''}\n{chunk.content_text or ''}".lower()

        exact_phrase_hits = sum(1 for phrase in cls._query_phrases(query_text) if phrase in haystack)
        if exact_phrase_hits:
            boosts += min(0.12, 0.06 * exact_phrase_hits)

        best_heading_score = 0.0
        for heading in cls._candidate_headings(chunk.content_text):
            heading_terms = cls._meaningful_query_terms(heading)
            if not heading_terms:
                continue
            overlap = len(query_term_set.intersection(heading_terms)) / len(query_term_set)
            density = len(query_term_set.intersection(heading_terms)) / max(1, len(set(heading_terms)))
            best_heading_score = max(best_heading_score, overlap * density)

        if best_heading_score > 0.0:
            boosts += min(0.18, 0.18 * best_heading_score)

        return min(0.3, boosts)

    @staticmethod
    def _candidate_key(chunk: ArtifactChunkSearchResult) -> tuple[str, str, int]:
        return (chunk.source_artifact_id, chunk.prep_strategy_id, int(chunk.chunk_index))

    def _hybrid_candidates(
        self,
        *,
        query_text: str,
        vector_results: list[ArtifactChunkSearchResult],
        lexical_results: list[ArtifactChunkSearchResult],
        vector_weight: float,
        lexical_weight: float,
    ) -> list[ArtifactChunkSearchResult]:
        """Merge vector and lexical candidates by reciprocal rank, the lexical side discounted by term coverage."""

        candidates: dict[tuple[str, str, int], ArtifactChunkSearchResult] = {}
        vector_ranks: dict[tuple[str, str, int], int] = {}
        lexical_ranks: dict[tuple[str, str, int], int] = {}

        for rank, chunk in enumerate(vector_results, start=1):
            key = self._candidate_key(chunk)
            candidates[key] = chunk.model_copy()
            vector_ranks[key] = rank

        scored_lexical: list[ArtifactChunkSearchResult] = []
        for chunk in lexical_results:
            chunk_copy = chunk.model_copy()
            chunk_copy.lexical_score = self.lexical_score(query_text, chunk_copy)
            if chunk_copy.lexical_score > 0.0:
                scored_lexical.append(chunk_copy)
        scored_lexical.sort(key=lambda item: (item.lexical_score, item.similarity), reverse=True)

        for rank, chunk in enumerate(scored_lexical, start=1):
            key = self._candidate_key(chunk)
            existing = candidates.get(key)
            if existing is None:
                candidates[key] = chunk
            else:
                existing.lexical_score = max(existing.lexical_score, chunk.lexical_score)
            lexical_ranks[key] = rank

        total_weight = max(0.0001, vector_weight + lexical_weight)
        normalized_vector_weight = max(0.0, vector_weight) / total_weight
        normalized_lexical_weight = max(0.0, lexical_weight) / total_weight
        # Reciprocal-rank fusion: a candidate's score is its rank in each list, never a raw cosine, so where an
        # embedding model's cosines sit on the scale cannot bury the chunk only the term index found. The
        # lexical contribution is discounted by the chunk's coverage of the question's terms (1.0: every term
        # is there and it competes with the best vector hit; 0.3: a chunk that shares a few words barely
        # counts), and the phrase and heading boosts decide ties. Equal weights by default; the two weights
        # scale the lists (``artifact_rag_vector_weight`` / ``_lexical_weight``).
        fused: list[ArtifactChunkSearchResult] = []
        for key, chunk in candidates.items():
            chunk.lexical_score = max(chunk.lexical_score, self.lexical_score(query_text, chunk))
            boost = self.rerank_boost(query_text, chunk)
            score = 0.0
            if key in vector_ranks:
                score += 2.0 * normalized_vector_weight / (RRF_K + vector_ranks[key])
            if key in lexical_ranks:
                coverage = max(0.0, min(1.0, chunk.lexical_score))
                score += 2.0 * normalized_lexical_weight * coverage / (RRF_K + lexical_ranks[key])
            chunk.hybrid_score = score + boost
            fused.append(chunk)
        # At equal rank evidence the chunk that holds the question's words comes first.
        fused.sort(key=lambda item: (item.hybrid_score, item.lexical_score, item.similarity), reverse=True)
        return fused

    @staticmethod
    def _conversation_first(results: list[ArtifactChunkSearchResult],
                            conversation_id: str) -> list[ArtifactChunkSearchResult]:
        """The current conversation's close matches (``CONVERSATION_CLOSE_FRACTION`` of the best) first."""
        if not results:
            return results
        floor = CONVERSATION_CLOSE_FRACTION * max(chunk.hybrid_score for chunk in results)
        close = [c for c in results if c.conversation_id == conversation_id and c.hybrid_score >= floor]
        return close + [c for c in results if not any(c is k for k in close)]

    def retrieve(
        self,
        *,
        query_text: str,
        tenant_id: str,
        project_id: str,
        principal_id: Optional[str],
        role: str,
        conversation_id: Optional[str],
        scope: ArtifactRetrievalScope = ArtifactRetrievalScope.CONVERSATION,
        artifact_ids: Optional[list[str]] = None,
        artifact_tags: Optional[list[str]] = None,
        top_k: int = 5,
        similarity_threshold: Optional[float] = None,
        token_budget: int = 4000,
        hybrid_enabled: bool = True,
        vector_weight: float = 0.5,
        lexical_weight: float = 0.5,
        candidate_multiplier: int = 4,
    ) -> ArtifactRagSelection:
        """The chunks that answer a question best, within ``top_k`` and the token budget."""

        query = (query_text or "").strip()
        if not query:
            return ArtifactRagSelection(chunks=[], token_budget=token_budget)

        raw_embedding = self._embedding_fn(query)
        query_embedding = raw_embedding.tolist() if hasattr(raw_embedding, "tolist") else list(raw_embedding)
        final_top_k = max(1, int(top_k or 5))
        vector_top_k = final_top_k
        if hybrid_enabled:
            vector_top_k = max(final_top_k, final_top_k * max(1, int(candidate_multiplier or 4)))
        results = self._repository.search(
            query_embedding=query_embedding,
            tenant_id=tenant_id,
            project_id=project_id,
            principal_id=principal_id,
            role=role,
            conversation_id=conversation_id,
            scope=scope,
            artifact_ids=artifact_ids,
            artifact_tags=artifact_tags,
            top_k=vector_top_k,
        )
        if hybrid_enabled:
            # The sealed term index names the lexical candidates over the whole project (BM25 before decrypt).
            lexical_candidates = self._repository.lexical_candidates(
                query_text=query,
                tenant_id=tenant_id,
                project_id=project_id,
                principal_id=principal_id,
                role=role,
                conversation_id=conversation_id,
                scope=scope,
                artifact_ids=artifact_ids,
                artifact_tags=artifact_tags,
                limit=final_top_k * LEXICAL_CANDIDATES_PER_RESULT,
            )
            results = self._hybrid_candidates(
                query_text=query,
                vector_results=results,
                lexical_results=lexical_candidates,
                vector_weight=vector_weight,
                lexical_weight=lexical_weight,
            )
            if scope is not ArtifactRetrievalScope.CONVERSATION and conversation_id:
                results = self._conversation_first(results, str(conversation_id))
        else:
            for result in results:
                result.hybrid_score = result.similarity

        threshold = similarity_threshold if similarity_threshold is not None else 0.0
        selected: list[ArtifactChunkSearchResult] = []
        used_tokens = 0
        max_tokens = max(1, int(token_budget or 4000))
        seen_text: set[str] = set()
        for result in results:
            if result.similarity < threshold:
                continue
            # The same text from another copy of a file (or repeated in one) is said once: the best-ranked copy,
            # this conversation's first when there is one.
            text_key = result.content_hash or result.content_text
            if text_key in seen_text:
                continue
            seen_text.add(text_key)
            chunk_tokens = self._approx_tokens(result.content_text)
            if used_tokens + chunk_tokens > max_tokens and selected:
                break
            selected.append(result)
            used_tokens += chunk_tokens
            if len(selected) >= final_top_k:
                break
        return ArtifactRagSelection(chunks=selected, token_budget=max_tokens)
