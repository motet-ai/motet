"""
Motet - Artifact RAG evaluation scoring

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-20

Description:
    Scores one question's retrieval and summarises a run. A question passes
    when one of its expected chunks is in the first ``TOP_K`` chunks the
    production path (hybrid: vector candidates plus the bounded lexical scan)
    returned, and nothing from a forbidden or out-of-scope document was
    returned by either path. The same question is also run vector-only, so
    the report shows what the lexical half adds or costs; that path is
    reported, not gated.

Dependencies:
    - tests.evaluation.common: percentile

Usage:
    result = score_query(query, expected_keys, ranked_hybrid, ranked_vector, ...)
    metrics = summarize(results)

Notes:
    - A chunk key is ``(document id, chunk index)``; the run derives it from
      the repository's chunk key.
    - ``recall_at_k`` is the share of questions with an expected chunk in the
      first k; ``mrr`` is the mean reciprocal rank of the first expected chunk
      (0 when none is returned). Isolation questions are counted only in
      ``isolation_violations``.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from tests.evaluation.common import percentile

ChunkKey = Tuple[str, int]

# The production path's top_k (Config.artifact_rag_top_k).
TOP_K = 5


@dataclass
class QueryResult:
    id: str
    category: str
    ask: str
    scope: str
    expected: List[ChunkKey]
    forbidden_docs: List[str]
    ranked_hybrid: List[ChunkKey] = field(default_factory=list)
    ranked_vector: List[ChunkKey] = field(default_factory=list)
    hit_rank_hybrid: Optional[int] = None
    hit_rank_vector: Optional[int] = None
    forbidden_returned: List[ChunkKey] = field(default_factory=list)
    out_of_scope_returned: List[ChunkKey] = field(default_factory=list)
    latency_ms: Optional[float] = None
    error: Optional[str] = None

    @property
    def isolation(self) -> bool:
        return self.category == "isolation"

    @property
    def passed(self) -> bool:
        if self.error or self.forbidden_returned or self.out_of_scope_returned:
            return False
        if self.isolation:
            return True
        return self.hit_rank_hybrid is not None and self.hit_rank_hybrid <= TOP_K

    def failures(self) -> List[str]:
        out = []
        if self.error:
            out.append(f"error: {self.error}")
        if self.forbidden_returned:
            out.append("forbidden document returned: " + ", ".join(f"{d}#{i}" for d, i in self.forbidden_returned))
        if self.out_of_scope_returned:
            out.append("out-of-scope chunk returned: " + ", ".join(f"{d}#{i}" for d, i in self.out_of_scope_returned))
        if not self.isolation and not self.error and (self.hit_rank_hybrid is None or self.hit_rank_hybrid > TOP_K):
            got = ", ".join(f"{d}#{i}" for d, i in self.ranked_hybrid[:TOP_K]) or "nothing"
            out.append(f"no expected chunk in the top {TOP_K}; got {got}")
        return out

    def to_case(self) -> Dict[str, Any]:
        data = asdict(self)
        data["passed"] = self.passed
        data["failures"] = self.failures()
        for name in ("expected", "ranked_hybrid", "ranked_vector", "forbidden_returned", "out_of_scope_returned"):
            data[name] = [f"{d}#{i}" for d, i in getattr(self, name)]
        return data


def first_hit(ranked: Sequence[ChunkKey], expected: Set[ChunkKey]) -> Optional[int]:
    """The 1-based rank of the first expected chunk in ``ranked``; None when absent."""
    for rank, key in enumerate(ranked, start=1):
        if key in expected:
            return rank
    return None


def score_query(
    *,
    query_id: str,
    category: str,
    ask: str,
    scope: str,
    expected: Sequence[ChunkKey],
    forbidden_docs: Sequence[str],
    in_scope_docs: Set[str],
    ranked_hybrid: Sequence[ChunkKey],
    ranked_vector: Sequence[ChunkKey],
    latency_ms: Optional[float] = None,
    error: Optional[str] = None,
) -> QueryResult:
    """Score one question from the chunk keys each path returned, in rank order."""
    expected_set = set(expected)
    forbidden = set(forbidden_docs)
    returned = list(ranked_hybrid) + [k for k in ranked_vector if k not in ranked_hybrid]
    return QueryResult(
        id=query_id, category=category, ask=ask, scope=scope,
        expected=sorted(expected_set), forbidden_docs=sorted(forbidden),
        ranked_hybrid=list(ranked_hybrid), ranked_vector=list(ranked_vector),
        hit_rank_hybrid=first_hit(ranked_hybrid, expected_set),
        hit_rank_vector=first_hit(ranked_vector, expected_set),
        forbidden_returned=sorted(k for k in returned if k[0] in forbidden),
        out_of_scope_returned=sorted(k for k in returned if k[0] not in in_scope_docs and k[0] not in forbidden),
        latency_ms=latency_ms, error=error,
    )


def _ratio(num: float, den: float) -> Optional[float]:
    return round(num / den, 4) if den else None


def _recall(results: Sequence[QueryResult], attr: str, k: int) -> Optional[float]:
    asked = [r for r in results if not r.isolation and not r.error]
    return _ratio(sum(1 for r in asked if getattr(r, attr) is not None and getattr(r, attr) <= k), len(asked))


def _mrr(results: Sequence[QueryResult], attr: str) -> Optional[float]:
    asked = [r for r in results if not r.isolation and not r.error]
    return _ratio(sum(1.0 / getattr(r, attr) for r in asked if getattr(r, attr)), len(asked))


def summarize(results: Sequence[QueryResult]) -> Dict[str, Any]:
    """Headline metrics over every question."""
    latencies = [r.latency_ms for r in results if r.latency_ms is not None]

    def _ms(pct: float) -> Optional[float]:
        value = percentile(latencies, pct)
        return round(value, 1) if value is not None else None

    return {
        "queries": len(results),
        "passed": sum(1 for r in results if r.passed),
        "recall_at_1": _recall(results, "hit_rank_hybrid", 1),
        "recall_at_5": _recall(results, "hit_rank_hybrid", TOP_K),
        "mrr": _mrr(results, "hit_rank_hybrid"),
        "vector_only_recall_at_1": _recall(results, "hit_rank_vector", 1),
        "vector_only_recall_at_5": _recall(results, "hit_rank_vector", TOP_K),
        "vector_only_mrr": _mrr(results, "hit_rank_vector"),
        "isolation_violations": sum(len(r.forbidden_returned) + len(r.out_of_scope_returned) for r in results),
        "errors": sum(1 for r in results if r.error),
        "retrieve_p50_ms": _ms(50),
        "retrieve_p95_ms": _ms(95),
    }


def by_category(results: Sequence[QueryResult]) -> Dict[str, Dict[str, Any]]:
    """Pass counts and recall per category, hybrid and vector-only."""
    out: Dict[str, Dict[str, Any]] = {}
    for category in sorted({r.category for r in results}):
        rows = [r for r in results if r.category == category]
        out[category] = {
            "queries": len(rows),
            "passed": sum(1 for r in rows if r.passed),
            "recall_at_5": _recall(rows, "hit_rank_hybrid", TOP_K),
            "mrr": _mrr(rows, "hit_rank_hybrid"),
            "vector_only_recall_at_5": _recall(rows, "hit_rank_vector", TOP_K),
            "vector_only_mrr": _mrr(rows, "hit_rank_vector"),
        }
    return out


__all__ = ["ChunkKey", "QueryResult", "TOP_K", "by_category", "first_hit", "score_query", "summarize"]
