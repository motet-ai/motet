"""
Motet - Fact recall fusion: keyword and entity signals over decrypted facts

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-21

Description:
    Long-term recall (``MemoryManager.hybrid_retrieve``) fuses cosine
    similarity with signals computed over the decrypted candidate facts;
    nothing here reads an index, and no fact text, subject or entity is
    ever stored in clear for it.

    - Keyword coverage: the question's words (crudely stemmed) found in
      the fact's text, subject and entities. Question words ("what", "do")
      stay in the denominator, so a one-word match is weak evidence.
    - Entity overlap: names and numbers in the question (``Maya``,
      ``Subaru``, ``10k``) that are among the fact's entities or in its
      text.

    ``admit`` decides whether a candidate is recalled; ``fused`` ranks the
    admitted ones.

Dependencies:
    - re: tokenizing

Usage:
    from motet.core.memory.fusion import QuerySignals, admit, fused

    query = QuerySignals.of("When is Maya's birthday?")
    signals = query.against(text="Your sister Maya's birthday is on 2 May", subject="sister's birthday",
                            entities=["maya"])
    admit(similarity=0.28, signals=signals)   # True: the question names Maya
    fused(similarity=0.28, signals=signals)

Notes:
    - A candidate is admitted at cosine >= the text model's recall floor
      (``floors().recall_min_similarity``), at
      keyword coverage >= ``RECALL_MIN_KEYWORD_RELEVANCE`` (0.5), or with
      an entity of the question.
    - An indirect question that shares no word or name with the fact that
      answers it ("What should I cook tonight?" against "You are
      vegetarian") is recalled only when its cosine clears 0.30.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import FrozenSet, Iterable, Optional, Set

from .constants import RECALL_MIN_KEYWORD_RELEVANCE

#: Weights of the fused ranking score.
W_SIMILARITY, W_KEYWORD, W_ENTITY = 0.65, 0.25, 0.10

_WORD = re.compile(r"[a-z0-9']+")
# The same short list as the head-biased keyword relevance: question words stay in the
# denominator, so a one-word match ("work" in "What do I do for work?") is weak evidence.
_STOP = frozenset(
    {"the", "and", "for", "with", "from", "that", "this", "into", "about", "a", "an", "of", "to", "in", "on", "or"}
)
_NOT_NAMES = frozenset({"i", "i'm", "i've", "i'd", "i'll", "what", "when", "where", "which", "who", "why", "how",
                        "do", "does", "did", "is", "are", "can", "could", "should", "would", "will", "my", "me"})
_ENTITY = re.compile(r"\b([A-Z][a-zA-Z'-]+(?:\s+[A-Z][a-zA-Z'-]+)*|\d+[a-zA-Z]*)\b")


def _stem(word: str) -> str:
    for suffix in ("ing", "ies", "es", "s"):
        if len(word) > len(suffix) + 2 and word.endswith(suffix):
            return word[: -len(suffix)] + ("y" if suffix == "ies" else "")
    return word


def content_terms(text: str) -> Set[str]:
    """The text's content words, crudely stemmed."""
    return {_stem(w) for w in _WORD.findall((text or "").lower()) if len(w) > 1 and w not in _STOP}


def question_entities(question: str) -> Set[str]:
    """Names and numbers in a question: capitalized words not at its start, and tokens with digits."""
    found: Set[str] = set()
    for match in _ENTITY.finditer(question or ""):
        words = match.group(1).split()
        if match.start() == 0 and not words[0][0].isdigit():
            words = words[1:]  # the sentence's first word is capitalized anyway
        while words and words[0].lower() in _NOT_NAMES | _STOP:
            words = words[1:]
        if words:
            found.add(" ".join(words).lower())
    return found


@dataclass(frozen=True)
class Signals:
    """What a fact shares with the question."""

    keyword: float = 0.0
    entity: float = 0.0


@dataclass(frozen=True)
class QuerySignals:
    """The question's words and names, computed once per recall."""

    terms: FrozenSet[str] = field(default_factory=frozenset)
    entities: FrozenSet[str] = field(default_factory=frozenset)

    @classmethod
    def of(cls, question: str) -> "QuerySignals":
        return cls(terms=frozenset(content_terms(question)), entities=frozenset(question_entities(question)))

    def against(self, *, text: str, subject: Optional[str] = None, entities: Iterable[str] = ()) -> Signals:
        """The signals of one decrypted fact."""
        fact_entities = {str(e).lower() for e in entities or () if e}
        haystack = " ".join([text or "", subject or "", " ".join(fact_entities)])
        keyword = len(self.terms & content_terms(haystack)) / len(self.terms) if self.terms else 0.0
        lowered = haystack.lower()
        entity = (sum(1 for e in self.entities if e in fact_entities or e in lowered) / len(self.entities)
                  if self.entities else 0.0)
        return Signals(keyword=keyword, entity=entity)


def admit(*, similarity: Optional[float], signals: Signals,
          min_similarity: Optional[float] = None,
          min_keyword: float = RECALL_MIN_KEYWORD_RELEVANCE) -> bool:
    """Whether a candidate fact is recalled for the question (the cosine floor is the text model's unless given)."""
    if min_similarity is None:
        from .floors import floors

        min_similarity = floors().recall_min_similarity
    sim = similarity if similarity is not None else -1.0
    return sim >= min_similarity or signals.keyword >= min_keyword or signals.entity > 0.0


def fused(*, similarity: Optional[float], signals: Signals) -> float:
    """The ranking score of an admitted fact, 0 to 1."""
    sim = max(similarity or 0.0, 0.0)
    return round(W_SIMILARITY * sim + W_KEYWORD * signals.keyword + W_ENTITY * signals.entity, 4)


__all__ = ["QuerySignals", "Signals", "admit", "content_terms", "fused", "question_entities"]
