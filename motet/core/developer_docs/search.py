"""
Motet - Developer Docs Search

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-10

Description:
    Search over the documentation, in two halves.

    By meaning: the question is embedded and compared with one vector per
    section of the documentation, so "how do I invite a teammate" finds the
    page on adding people though the two share no words. This half ranks.

    By words: pages are ranked by the words they share with the question
    (``motet.core.developer_docs.lexical``). A term written as code
    (``monthly_limit``, ``core.spawn_agents``) lifts the pages that hold it
    as written, since a name is found by its letters, not its meaning; the
    word ranking also breaks near ties.

    ``search_on_worker`` is what an agent's tools use (``core.docs_read``'s
    ``query`` and ``core.help``): it takes the embedding service and the docs
    index from the worker it runs on. ``search_docs`` without an index ranks
    by words alone; ``GET /api/v1/developer-docs/search`` does that.

Dependencies:
    - motet.core.developer_docs.lexical: the word ranking
    - motet.core.developer_docs.vector_index: the section vectors a seat holds
    - motet.core.developer_docs.sections: the sections a snippet is cut from
    - motet.core.developer_docs.taxonomy: section labels on hits

Usage:
    from motet.core.developer_docs.search import search_docs, search_on_worker

    for hit in search_docs("worker targeting"):          # by words
        print(hit.id, hit.heading, hit.snippet)

    found = search_on_worker("how do I invite a teammate", limit=5)
    print(found.ranked_by, [hit.id for hit in found.hits])   # "meaning" or "words"

Notes:
    - The search falls back to words alone, and says so in ``ranked_by``,
      when the worker holds no docs index yet, when the embedding service
      does not answer, or when no section is near the question
      (``_MIN_SIMILARITY``).
    - By words alone, a page is a hit when it holds at least half of the
      question's words; the small words of a question are not counted.
      When the index was searched and no section is near the question, a
      page is a hit only when it holds every one of them, so a question the
      documentation does not cover finds nothing.
    - A hit's ``score`` is 0 to 100: the cosine similarity of its best
      section in hundredths when ranked by meaning, its share of the best
      page's word score when ranked by words.
    - A hit's snippet is plain text cut from the section it names.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import structlog

from .lexical import STOP_WORDS, RankedPage, exact_terms, query_terms, rank_pages, stem, words
from .sections import DocSection, corpus_sections
from .taxonomy import OTHER_SECTION, NAV_SECTIONS, nav_section_id

logger = structlog.get_logger(__name__)

_TOKEN_RE = re.compile(r"[a-z0-9]+")
_MIN_QUERY_CHARS = 2
_MAX_RESULTS = 20
_SNIPPET_RADIUS = 80
# Pages each half offers the combination.
_CANDIDATES = 20
# Sections read from the index to find each page's best one.
_NEAREST_SECTIONS = 80
# By words alone, the share of the question's words a page must hold to be a hit.
_MIN_COVERAGE = 0.5
# Below this cosine similarity no section is about the question (measured: questions the documentation answers
# score 0.76 and up, questions about something else 0.61 to 0.66).
_MIN_SIMILARITY = 0.70
# What the word ranking's best page adds to its similarity: a nudge between near ties.
_WORD_SHARE = 0.03
# The same for a question that holds a term written as code: enough to put the pages that hold it first.
_EXACT_LIFT = 0.20
# Where a page only the word ranking found starts: this far below the least similar page kept.
_WORD_ONLY_GAP = 0.02

EmbedQuery = Callable[[str], Sequence[float]]


@dataclass(frozen=True)
class SearchHit:
    """One page the search found, with the section to read and a snippet of it."""

    id: str
    title: str
    section: str
    section_title: str
    snippet: str
    heading: Optional[str]
    score: int


@dataclass(frozen=True)
class DocsSearch:
    """A search's hits and how they were ranked: ``meaning`` (with the word ranking's lift) or ``words``."""

    hits: List[SearchHit]
    ranked_by: str


def _section_title(section_id: str) -> str:
    for section in NAV_SECTIONS:
        if section.id == section_id:
            return section.title
    if section_id == OTHER_SECTION.id:
        return OTHER_SECTION.title
    return section_id


def _snippet(text: str, query: str) -> str:
    """A window of ``text`` around the first of the question's words it holds, else its start."""
    lowered = text.lower()
    raw = _TOKEN_RE.findall((query or "").lower())
    wanted = [word for word in raw if word not in STOP_WORDS] or raw
    index = -1
    # A term written as code is what the reader looks for; else the first of the question's words.
    for needles in (exact_terms(query), wanted + [stem(word) for word in wanted]):
        for needle in needles:
            found = lowered.find(needle)
            if found >= 0 and (index < 0 or found < index):
                index = found
        if index >= 0:
            break
    if index < 0:
        index = 0
    start = max(0, index - _SNIPPET_RADIUS)
    end = min(len(text), max(index + _SNIPPET_RADIUS, start + 2 * _SNIPPET_RADIUS))
    excerpt = text[start:end].strip()
    if start > 0:
        excerpt = f"…{excerpt}"
    if end < len(text):
        excerpt = f"{excerpt}…"
    return excerpt


def _sections_by_page() -> Dict[str, List[DocSection]]:
    pages: Dict[str, List[DocSection]] = {}
    for section in corpus_sections().sections:
        pages.setdefault(section.doc_id, []).append(section)
    return pages


def _hit(doc_id: str, heading: Optional[str], score: float, query: str,
         pages: Dict[str, List[DocSection]]) -> Optional[SearchHit]:
    sections = pages.get(doc_id)
    if not sections:
        return None
    section = next((candidate for candidate in sections if candidate.heading == heading), sections[0])
    nav = nav_section_id(doc_id)
    # A deeper heading inside the section that holds every word of the question is the place to start.
    terms = query_terms(query)
    start_at = next((name for name in section.subheadings if terms and set(terms) <= set(words(name))),
                    section.heading)
    return SearchHit(
        id=doc_id,
        title=section.title,
        section=nav,
        section_title=_section_title(nav),
        snippet=_snippet(section.text, query),
        heading=start_at,
        score=max(0, min(100, int(round(score)))),
    )


def _by_words(query: str, ranked: Sequence[RankedPage], limit: int,
              pages: Dict[str, List[DocSection]], min_coverage: float = _MIN_COVERAGE) -> List[SearchHit]:
    kept = [page for page in ranked if page.coverage >= min_coverage]
    if not kept:
        return []
    top = kept[0].score or 1.0
    hits = [_hit(page.doc_id, page.heading, 100.0 * page.score / top, query, pages) for page in kept[:limit]]
    return [hit for hit in hits if hit is not None]


def _by_meaning(query: str, ranked: Sequence[RankedPage], vector: Sequence[float], index: Any, limit: int,
                pages: Dict[str, List[DocSection]]) -> List[SearchHit]:
    best: Dict[str, Tuple[float, Optional[str]]] = {}
    for doc_id, heading, similarity in index.nearest(vector, _NEAREST_SECTIONS):
        if similarity >= _MIN_SIMILARITY and doc_id not in best and doc_id in pages:
            best[doc_id] = (similarity, heading)
        if len(best) >= _CANDIDATES:
            break
    if not best:
        return []
    # A page only the word ranking found starts below every page kept; below the floor when fewer were near.
    least = min(similarity for similarity, _ in best.values()) if len(best) >= _CANDIDATES else _MIN_SIMILARITY
    floor = least - _WORD_ONLY_GAP
    share = _WORD_SHARE + (_EXACT_LIFT if exact_terms(query) else 0.0)
    top = ranked[0].score if ranked and ranked[0].score > 0 else 1.0
    combined: Dict[str, Tuple[float, Optional[str]]] = dict(best)
    named = bool(exact_terms(query))
    for page in ranked[:_CANDIDATES]:
        similarity, heading = combined.get(page.doc_id, (floor, page.heading))
        # A term written as code is read where it is written, not where the page is nearest the question.
        combined[page.doc_id] = (similarity + share * page.score / top, page.heading if named else heading)
    order = sorted(combined.items(), key=lambda item: (-item[1][0], item[0]))
    hits = [_hit(doc_id, heading, 100.0 * score, query, pages) for doc_id, (score, heading) in order[:limit]]
    return [hit for hit in hits if hit is not None]


def search(query: str, *, limit: int = _MAX_RESULTS, embed_query: Optional[EmbedQuery] = None,
           index: Optional[Any] = None) -> DocsSearch:
    """Search the documentation: by meaning when ``embed_query`` and ``index`` are given, else by words."""
    if len((query or "").strip()) < _MIN_QUERY_CHARS:
        return DocsSearch([], "words")
    count = max(1, min(int(limit), _MAX_RESULTS))
    pages = _sections_by_page()
    ranked = rank_pages(query, limit=max(_CANDIDATES, count))
    min_coverage = _MIN_COVERAGE
    if embed_query is not None and index is not None:
        try:
            hits = _by_meaning(query, ranked, embed_query(query), index, count, pages)
            # No section is near the question: only a page that holds every one of its words is an answer.
            min_coverage = 1.0
        except Exception as exc:
            # The embedding service is another process: when it does not answer, the search still answers by words.
            logger.warning("docs_search_meaning_failed", error=str(exc), error_type=type(exc).__name__,
                           index_version=getattr(index, "version", ""))
            hits = []
        if hits:
            return DocsSearch(hits, "meaning")
    return DocsSearch(_by_words(query, ranked, count, pages, min_coverage), "words")


def search_docs(query: str, *, limit: int = _MAX_RESULTS, embed_query: Optional[EmbedQuery] = None,
                index: Optional[Any] = None) -> List[SearchHit]:
    """The hits of ``search``, best first."""
    return search(query, limit=limit, embed_query=embed_query, index=index).hits


def search_on_worker(query: str, *, limit: int = _MAX_RESULTS,
                     embed_query: Optional[EmbedQuery] = None) -> DocsSearch:
    """Search with what this worker holds: its embedding service and its tenant's docs index.

    ``embed_query`` replaces the worker's own (a caller that already
    embedded the question passes its cached call). Without an embedding
    service or an index the search ranks by words.
    """
    index = None
    try:
        if embed_query is None:
            from motet.core.workers.tasks import get_usable_cached_worker_context

            service = (get_usable_cached_worker_context() or {}).get("embedding_service")
            embed_query = service.embed_query if service is not None else None
        if embed_query is not None:
            from .vector_index import tenant_index

            index = tenant_index()
    except Exception as exc:
        logger.warning("docs_search_index_unavailable", error=str(exc), error_type=type(exc).__name__)
        index = None
    return search(query, limit=limit, embed_query=embed_query, index=index)


__all__ = ["DocsSearch", "SearchHit", "search", "search_docs", "search_on_worker"]
