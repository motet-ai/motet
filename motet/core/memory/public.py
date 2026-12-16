"""
Motet - Memory's public shapes: what motet.memory returns

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-05

Description:
    The one mapping from the memory manager's rows and results to the SDK's
    public memory models (``motet_sdk.models``): ``Fact``, ``FactRef``,
    ``StoreResult`` and ``ForgetResult`` for ``motet.memory``, and
    ``ConversationSearchResult`` for ``motet.conversations.search``. The
    runtime helpers map through it on both of their paths, the command and
    the manager directly, so a bundle, the agent's tools and the bundle
    process upcalls see one shape that carries no tenant, project or
    principal ids, scope, tags, metadata, evidence, sensitivity, writer,
    row ids, candidate counts or timings.

Dependencies:
    - motet_sdk.models: the public models (Apache SDK; the runtime depends on it)
    - motet.core.types: MemoryItem, the internal row
    - motet.core.memory.facts: ``fact_state`` (current, held, superseded)

Usage:
    from motet.core.memory.public import public_facts, public_store_result, public_forget_result

    facts = public_facts(manager.hybrid_retrieve(query="where do I live?", motet_context=motet), ranked=True)
    stored = public_store_result(manager.store_memory(...))
    gone = public_forget_result(manager.forget(subject="home city", motet_context=motet))
    found = public_conversation_search(manager.search_conversations("the boat?", motet_context=motet))

Notes:
    - Inputs are the manager's own shapes or their JSON form (what the
      ``core.memory_*`` commands return): ``MemoryItem`` or its
      ``model_dump(mode="json")``; a store result with ``id`` (manager) or
      ``memory_id`` (command), ``status``, ``superseded`` and
      ``duplicate_of``; a forget result with ``forgotten``, ``cascaded``
      and ``candidates`` rows.
    - ``relevance`` is the recall's fused score (``metadata.hybrid_score``)
      or a forget candidate's match score (``metadata.forget_score``),
      clamped to 0..1; None for a browse (recall without a query).
    - ``owner`` is ``organization`` for a project fact (global scope),
      ``you`` otherwise. ``bundle`` is the record's ``bundle_id`` (a
      bundle-written project fact; the memories API calls it
      ``bundle_id``). A fact held for an admin's review
      (``pending_review``) or for a conflict is ``status`` ``held``.
    - A conversation match's ``relevance`` is the search's fused score
      clamped to 0..1; the exchange or summary row id, the raw similarity,
      how it was found (``via``) and the search's counts stay internal.
"""

from __future__ import annotations

from typing import Any, Iterable, List, Mapping, Optional, Union

from motet_sdk.models import (
    ConversationMatch,
    ConversationPassage,
    ConversationSearchResult,
    DateRange,
    Fact,
    FactRef,
    ForgetResult,
    OlderSearch,
    StoreResult,
)

from motet.core.memory.facts import fact_state
from motet.core.types import MemoryItem

Row = Union[MemoryItem, Mapping[str, Any]]


def _item(row: Row) -> MemoryItem:
    return row if isinstance(row, MemoryItem) else MemoryItem.model_validate(row)


def _score(value: Any) -> Optional[float]:
    if value is None:
        return None
    return round(min(max(float(value), 0.0), 1.0), 3)


def public_fact(row: Row, *, relevance: Optional[float] = None) -> Fact:
    """``row`` (a fact row) as the SDK's ``Fact``. Raises ``ValueError`` for a row without a fact record."""
    item = _item(row)
    record = item.fact
    if record is None:
        raise ValueError(f"memory {item.id} is not a fact")
    return Fact(
        id=item.id,
        text=item.content,
        kind=record.kind.value,
        subject=record.subject,
        source=record.source.value,
        owner="organization" if item.scope_type == "global" else "you",
        bundle=record.bundle_id,
        status=fact_state(record),
        conflicts_with=list(record.conflicts_with),
        valid_from=record.valid_from,
        valid_to=record.valid_to,
        superseded_by=record.superseded_by,
        relevance=_score(relevance),
    )


def public_facts(rows: Iterable[Row], *, ranked: bool, score_key: str = "hybrid_score") -> List[Fact]:
    """Fact rows as ``Fact``, in the order given (best first).

    ``ranked`` (a recall with a query, a forget's candidates) carries each
    row's ``metadata[score_key]`` as ``relevance``. Rows without a fact
    record are left out.
    """
    out: List[Fact] = []
    for row in rows or []:
        item = _item(row)
        if item.fact is None:
            continue
        score = (item.metadata or {}).get(score_key) if ranked else None
        out.append(public_fact(item, relevance=score))
    return out


def _refs(rows: Any) -> List[FactRef]:
    return [FactRef(id=str(r["id"]), text=str(r.get("content") or "")) for r in rows or []]


def public_store_result(result: Mapping[str, Any]) -> StoreResult:
    """A fact write's result (the manager's ``store_memory`` or ``core.memory_store``) as ``StoreResult``."""
    fact_id = result.get("id") if "id" in result else result.get("memory_id")
    if not fact_id:
        raise ValueError("memory store result has no id")
    duplicate_of = result.get("duplicate_of")
    return StoreResult(
        id=str(fact_id),
        stored=duplicate_of is None,
        status=result["status"],
        superseded=_refs(result.get("superseded")),
        duplicate_of=duplicate_of,
    )


def public_forget_result(result: Mapping[str, Any]) -> ForgetResult:
    """A forget's result (the manager's ``forget`` or ``core.memory_forget``) as ``ForgetResult``."""
    return ForgetResult(
        forgotten=_refs(result.get("forgotten")),
        cascaded=_refs(result.get("cascaded")),
        candidates=public_facts(result.get("candidates") or [], ranked=True, score_key="forget_score"),
    )


def public_conversation_search(result: Mapping[str, Any]) -> ConversationSearchResult:
    """A conversation search's result (the manager's or ``core.conversation_search``'s) as ``ConversationSearchResult``."""
    window = result.get("date_range")
    return ConversationSearchResult(
        results=[
            ConversationMatch(
                conversation_id=str(match["conversation_id"]),
                title=match.get("title") or None,
                at=match["at"],
                date=match["date"],
                passages=[ConversationPassage(speaker=p["speaker"], text=p["text"]) for p in match.get("passages") or []],
                relevance=_score(match.get("score")) or 0.0,
            )
            for match in result.get("results") or []
        ],
        date_range=DateRange(phrase=window.get("phrase"), start=window.get("start"), end=window.get("end"))
        if window else None,
        older=OlderSearch(available=bool(older.get("available")), searched=bool(older.get("searched")),
                          refused=older.get("refused")) if (older := result.get("older")) else None,
    )


__all__ = ["public_conversation_search", "public_fact", "public_facts", "public_forget_result",
           "public_store_result"]
