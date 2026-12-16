"""
Motet - In-Memory Store

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-05

Description:
    In-memory memory store implementation for the Motet distributed framework.
    Provides fast, local memory storage with TTL support and comprehensive
    memory management for development and testing, with the same reads as
    ``RedisStore`` (conversation, its turns by sequence and by page, principal,
    facts).

Dependencies:
    - typing: Type hints and annotations
    - Memory types and item definitions
    - Base store implementation

Usage:
    from motet.core.memory.inmemory import InMemoryStore

    # Create store
    store = InMemoryStore(ttl_seconds=3600)

    # Store memory
    store.upsert(memory_item)

    # Retrieve memory
    item = store.get("item_id")

    # A principal's facts, newest first
    facts = store.principal_facts("user-1", limit=50)

Notes:
    - Provides fast, local memory storage
    - Includes TTL support and automatic expiration
    - Includes comprehensive memory management
    - Supports distributed memory coordination
    - Integrates with base store implementation
    - Includes comprehensive observability and logging
    - ``principal_facts``, ``project_facts``, ``pinned_facts``,
      ``instruction_facts`` and ``facts`` read fact rows (rows with a fact record) like ``RedisStore``'s fact
      indexes
"""

from __future__ import annotations

from typing import Dict, List, Optional, Sequence, Tuple

from ..types import MemoryItem
from .base import BaseStore
from .constants import INSTRUCTIONS_READ, PINNED_FACTS_READ
from .facts import INSTRUCTION_INDEX, PINNED_INDEX, OwnerIndex


class InMemoryStore(BaseStore):
    def __init__(self, ttl_seconds: int | None = None) -> None:
        super().__init__(ttl_seconds=ttl_seconds)
        self._store: Dict[str, MemoryItem] = {}

    def upsert(self, item: MemoryItem) -> None:
        self._store[item.id] = item

    def get(self, item_id: str) -> Optional[MemoryItem]:
        item = self._store.get(item_id)
        if item and self._ttl_seconds:
            from datetime import datetime, timezone
            if (datetime.now(timezone.utc) - item.created_at).total_seconds() > self._ttl_seconds:
                self._store.pop(item_id, None)
                return None
        return item

    def delete(self, item_id: str) -> bool:
        """Remove one item by id. Returns True if the item existed."""
        return self._store.pop(item_id, None) is not None

    def all(self) -> List[MemoryItem]:
        return list(self._store.values())

    def by_conversation(
        self,
        conversation_id: str,
        limit: int = 250,
        types: Optional[List[str]] = None,
    ) -> List[MemoryItem]:
        """Return conversation-scoped items (scan). Prefer RedisStore in workers."""
        cid = (conversation_id or "").strip()
        if not cid:
            return []
        type_filter = {str(t) for t in types} if types else None
        items = [
            item
            for item in self._store.values()
            if getattr(item, "conversation_id", None) == cid
            and (type_filter is None or getattr(item, "type", None) in type_filter)
        ]
        items.sort(key=lambda item: getattr(item, "created_at", None) or 0, reverse=True)
        return items[:limit]

    def turns_between(self, conversation_id: str, first: int, last: int) -> List[MemoryItem]:
        """The conversation's transcript rows with ``metadata.sequence`` from ``first`` to ``last`` (scan), oldest first."""
        rows = []
        for item in self.by_conversation(conversation_id, limit=1_000_000, types=["conversation_transcript"]):
            try:
                sequence = int((item.metadata or {})["sequence"])
            except (KeyError, TypeError, ValueError):
                continue
            if first <= sequence <= last:
                rows.append((sequence, item))
        return [item for _sequence, item in sorted(rows, key=lambda pair: pair[0])]

    def turns_page(self, conversation_id: str, before: Optional[int], count: int) -> Tuple[List[MemoryItem], bool]:
        """The newest ``count`` transcript rows with a sequence below ``before`` (scan), oldest first, and whether older remain."""
        rows = self.turns_between(conversation_id, 0, (before - 1) if before is not None else 2**62)
        if count <= 0:
            return [], False
        return rows[-count:], len(rows) > count

    def by_principal(self, principal_id: str, limit: int = 100, types: Optional[List[str]] = None) -> List[MemoryItem]:
        """A principal's newest items (scan), optionally of some types. Prefer RedisStore in workers."""
        type_filter = {str(t) for t in types} if types else None
        items = [item for item in self._store.values() if item.principal_id == principal_id
                 and (type_filter is None or item.type in type_filter)]
        items.sort(key=lambda item: getattr(item, "created_at", None) or 0, reverse=True)
        return items[:limit]

    def conversation_index_count(self, conversation_id: str) -> int:
        """Count items for a conversation without a Redis index."""
        return len(self.by_conversation(conversation_id, limit=10_000))

    def term_candidates(self, question: str, *, surface: str, limit: int) -> List[Tuple[str, float]]:
        """No sealed term index here: rows are not sealed, so there is nothing a keyed index would protect."""
        return []

    def prune_term_postings(self, doc_ids: Sequence[str], *, surface: str) -> int:
        return 0

    def get_many(self, item_ids: List[str]) -> List[MemoryItem]:
        """Items for ``item_ids`` that exist, in the given order."""
        return [item for item in (self.get(mid) for mid in item_ids) if item is not None]

    def _newest(self, items: List[MemoryItem], limit: Optional[int]) -> List[MemoryItem]:
        items.sort(key=lambda m: m.created_at, reverse=True)
        return items if limit is None else items[: max(int(limit), 0)]

    def principal_facts(self, principal_id: str, limit: int = 500) -> List[MemoryItem]:
        """The principal's newest fact rows, newest first."""
        return self._newest(
            [m for m in self._store.values() if m.fact is not None and m.principal_id == principal_id], limit
        )

    def project_facts(self, limit: int = 500) -> List[MemoryItem]:
        """The project's newest project (global-scope) facts, newest first."""
        return self._newest(
            [m for m in self._store.values() if m.fact is not None and m.scope_type == "global"], limit
        )

    def pinned_facts(self, principal_id: str, limit: int = PINNED_FACTS_READ) -> List[MemoryItem]:
        """The principal's current trusted pinned facts, then the project's, newest first each."""
        return self._owner_facts(PINNED_INDEX, principal_id, limit)

    def instruction_facts(self, principal_id: str, limit: int = INSTRUCTIONS_READ) -> List[MemoryItem]:
        """The principal's current trusted instructions, then the project's, newest first each."""
        return self._owner_facts(INSTRUCTION_INDEX, principal_id, limit)

    def _owner_facts(self, owner: OwnerIndex, principal_id: str, limit: int) -> List[MemoryItem]:
        facts = [m for m in self._store.values() if m.fact is not None and owner.belongs(m.fact)]
        own = self._newest([m for m in facts if m.scope_type == "principal" and m.principal_id == principal_id],
                           limit)
        return own + self._newest([m for m in facts if m.scope_type == "global"], limit)

    def fact_ids(self) -> List[str]:
        """Ids of every fact row, newest first."""
        return [m.id for m in self.facts()]

    def facts(self, limit: Optional[int] = None) -> List[MemoryItem]:
        """Every fact row, newest first."""
        return self._newest([m for m in self._store.values() if m.fact is not None], limit)

    def recent(self, limit: int = 5) -> List[MemoryItem]:
        items = list(self._store.values())
        if self._ttl_seconds:
            from datetime import datetime, timezone
            now = datetime.now(timezone.utc)
            items = [m for m in items if (now - m.created_at).total_seconds() <= self._ttl_seconds]
        items.sort(key=lambda m: m.created_at, reverse=True)
        return items[:limit]

    def clear_all(self) -> int:
        n = len(self._store)
        self._store.clear()
        return n

__all__ = ["InMemoryStore"]


