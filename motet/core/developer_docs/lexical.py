"""
Motet - Developer Docs Word Ranking

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-10

Description:
    The word half of the docs search: it ranks pages by the words a question
    shares with them. A page does not have to hold every word. Words are
    compared by their stems ("spending" finds "spend"), a rare word counts for
    more than a common one, and a word in a page's title or headings counts
    for more than one in its body. A question that is an exact term (a setting
    name, a command, a tool name) puts the pages that hold the term as written
    first.

Dependencies:
    - motet.core.developer_docs.sections: the corpus cut into sections

Usage:
    from motet.core.developer_docs.lexical import rank_pages, query_terms

    for page in rank_pages("how do I set a spending limit", limit=10):
        print(page.doc_id, page.score, page.heading)

Notes:
    - Each of the question's words adds its rarity times: its BM25 count in
      the page's body, ``_TITLE_WEIGHT`` when the title holds it and
      ``_HEADING_WEIGHT`` when a heading does. The sum is scaled by the share
      of the question's words the page holds.
    - The weights were set against the question set in
      ``tests/unit/core/developer_docs/docs_questions.json``;
      ``test_search_quality.py`` beside it holds the ranking to a floor.
    - The index is built once per corpus (``corpus_sections().digest``) and
      held in memory.
    - The small words of a question are not counted, unless it has no others.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass
from typing import Dict, FrozenSet, List, Optional, Sequence, Set, Tuple

from .sections import DocSection, corpus_sections

_TOKEN_RE = re.compile(r"[a-z0-9]+")
# The small words of a question. They sit in every page, so counting them would rank pages by length.
STOP_WORDS = frozenset(
    "a an and are as at be by can could do does for from how i in into is it its me my of on or "
    "our should so that the their there these this to was we what when where which who why will "
    "with would you your".split()
)
# What a word in the page's title or in one of its headings adds, beside its count in the body (at most ~2.4).
_TITLE_WEIGHT = 5.0
_HEADING_WEIGHT = 1.5
_K1 = 1.4
_B = 0.75
# A term written as code: a setting, a dotted tool name, a snake_case name, a command of several words.
_EXACT_TERM_RE = re.compile(r"[A-Za-z0-9]+(?:[._-][A-Za-z0-9]+)+")
_EXACT_BONUS = 12.0


def stem(word: str) -> str:
    """A word's stem: plural and verb endings removed, so "spending", "spends" and "spend" compare equal."""
    if len(word) <= 3 or word.isdigit():
        return word
    for suffix, keep in (("ies", "y"), ("sses", "ss"), ("ing", ""), ("ed", ""), ("es", ""), ("s", "")):
        if not word.endswith(suffix) or len(word) - len(suffix) < 3:
            continue
        if suffix == "s" and word.endswith(("ss", "us", "is")):
            break
        word = word[: -len(suffix)] + keep
        if suffix in ("ing", "ed") and len(word) > 3 and word[-1] == word[-2] and word[-1] not in "lsz":
            word = word[:-1]
        break
    if word.endswith("e") and len(word) > 4:
        word = word[:-1]
    return word


def words(text: str) -> List[str]:
    """The stems of every word in ``text``."""
    return [stem(word) for word in _TOKEN_RE.findall((text or "").lower())]


def query_terms(query: str) -> List[str]:
    """The stems a question is searched by: its small words dropped, unless it has no others."""
    raw = _TOKEN_RE.findall((query or "").lower())
    kept = [word for word in raw if word not in STOP_WORDS] or raw
    seen: Dict[str, None] = {}
    for word in kept:
        seen.setdefault(stem(word), None)
    return list(seen)


def exact_terms(query: str) -> List[str]:
    """The terms of ``query`` written as code (``monthly_limit``, ``core.spawn_agents``), lowercased."""
    return [term.lower() for term in _EXACT_TERM_RE.findall(query or "")]


@dataclass(frozen=True)
class RankedPage:
    """One page the word ranking found: its score, and the section whose words match best."""

    doc_id: str
    title: str
    score: float
    heading: Optional[str]
    section_index: int
    # The share of the question's words the page holds (1.0 when it holds an exact term as written).
    coverage: float


@dataclass
class _Page:
    doc_id: str
    title: str
    title_words: FrozenSet[str]
    heading_words: Set[str]
    body: Counter
    length: int
    text: str
    sections: List[Tuple[int, Optional[str], FrozenSet[str], str]]


class _Index:
    def __init__(self, sections: Sequence[DocSection]) -> None:
        pages: Dict[str, _Page] = {}
        for index, section in enumerate(sections):
            page = pages.get(section.doc_id)
            if page is None:
                page = pages[section.doc_id] = _Page(section.doc_id, section.title, frozenset(words(section.title)),
                                                     set(), Counter(), 0, "", [])
            body = words(section.text)
            heading = words(section.heading or "")
            page.body.update(body)
            page.heading_words.update(heading)
            lowered = section.text.lower()
            page.text += f"\n{lowered}"
            page.sections.append((index, section.heading, frozenset(body) | frozenset(heading), lowered))
        for page in pages.values():
            page.length = sum(page.body.values())
        self.pages = list(pages.values())
        self.average_length = (sum(page.length for page in self.pages) / len(self.pages)) if self.pages else 1.0
        frequency: Counter = Counter()
        for page in self.pages:
            frequency.update(set(page.body) | page.title_words | page.heading_words)
        total = len(self.pages)
        self.idf = {word: math.log(1.0 + (total - count + 0.5) / (count + 0.5)) for word, count in frequency.items()}

    def rank(self, query: str, limit: int) -> List[RankedPage]:
        terms = query_terms(query)
        exact = exact_terms(query)
        if not terms and not exact:
            return []
        ranked: List[RankedPage] = []
        for page in self.pages:
            score = 0.0
            matched = 0
            norm = _K1 * (1.0 - _B + _B * page.length / self.average_length)
            for term in terms:
                count = page.body.get(term, 0)
                in_title = term in page.title_words
                in_heading = term in page.heading_words
                if not (count or in_title or in_heading):
                    continue
                matched += 1
                body = count * (_K1 + 1.0) / (count + norm) if count else 0.0
                score += self.idf.get(term, 0.0) * (
                    body + (_TITLE_WEIGHT if in_title else 0.0) + (_HEADING_WEIGHT if in_heading else 0.0))
            index, heading = self._best_section(page, terms, exact)
            coverage = matched / len(terms) if terms else 0.0
            # A page that holds more of the question's words outranks one that repeats a few of them.
            score *= 0.5 + 0.5 * coverage
            for term in exact:
                found = page.text.count(term)
                if found:
                    score += _EXACT_BONUS * (1.0 + math.log(found))
                    coverage = 1.0
            if score <= 0.0:
                continue
            ranked.append(RankedPage(page.doc_id, page.title, score, heading, index, coverage))
        ranked.sort(key=lambda page: (-page.score, page.title.lower()))
        return ranked[:limit]

    def _best_section(self, page: _Page, terms: Sequence[str], exact: Sequence[str]) -> Tuple[int, Optional[str]]:
        """The section that holds the most of the question's words, weighed by how rare each is.

        A section that holds a term written as code comes before any that does not. The page's lead
        holds its title, so on a tie a section with a heading is the one to read.
        """
        best: Tuple[float, int, Optional[str]] = (-1.0, page.sections[0][0], page.sections[0][1])
        for index, heading, held, text in page.sections:
            score = sum(self.idf.get(term, 0.0) for term in terms if term in held)
            score += sum(_EXACT_BONUS for term in exact if term in text)
            if score > best[0] or (score == best[0] and best[2] is None and heading is not None):
                best = (score, index, heading)
        return best[1], best[2]


_cache: Optional[Tuple[str, _Index]] = None


def _index() -> _Index:
    global _cache
    corpus = corpus_sections()
    if _cache is None or _cache[0] != corpus.digest:
        _cache = (corpus.digest, _Index(corpus.sections))
    return _cache[1]


def rank_pages(query: str, *, limit: int = 20) -> List[RankedPage]:
    """The pages that share words with ``query``, best first."""
    return _index().rank(query, max(1, int(limit)))


__all__ = ["RankedPage", "STOP_WORDS", "exact_terms", "query_terms", "rank_pages", "stem", "words"]
