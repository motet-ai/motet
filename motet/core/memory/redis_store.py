"""
Motet - Redis Store

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-05

Description:
    Redis-based memory store implementation for the Motet distributed framework.
    Provides distributed memory storage with Redis backend and comprehensive
    memory management: sealed rows, their indexes (scope, principal,
    conversation, facts) and the tenant's change log.

    Every write and delete is one transaction: the item's sealed hash, its
    index entries, and the change appended to the tenant's change log
    (``motet.core.records.change_log``), from which the platform rebuilds
    Valkey after a loss. A row's change carries its conversation, and a
    transcript row's its sequence. ``clear_conversation`` deletes a conversation's items
    through its index. A transcript row is also in its conversation's turns
    index (``conversation:<id>:turns``, scored by ``metadata.sequence``),
    which ``by_conversation`` reads when asked for transcript rows alone, so
    its limit counts turns however many other rows the conversation has,
    ``turns_between`` reads by sequence range and ``turns_page`` reads a
    page of turns below a sequence, newest first (a shelved conversation's
    from Postgres, through the platform). ``shelved_exchanges`` and
    ``older_exchanges`` (the detailed search) score shelved conversations'
    exchanges on the platform and open the rows it returns.
    Every fact row (one
    with a fact record) is also in ``idx:facts``, and a project
    (global-scope) fact in ``idx:project_facts``: ``principal_facts``,
    ``project_facts`` and ``facts`` read them. A current pinned fact from a
    trusted source is also in its owner's pinned index
    (``principal:<id>:pinned:idx``, or ``idx:project_pinned_facts`` for a
    project fact), which ``pinned_facts`` reads; a current instruction from
    a trusted source is in its owner's instruction index
    (``principal:<id>:instructions:idx``, or ``idx:project_instructions``),
    which ``instruction_facts`` reads. A write that unpins, supersedes or
    holds a fact removes it from either.

    Hash and index Redis I/O uses the portal-aware client facade. Rows
    are read in pipelines of ``ROW_READ_BATCH`` (a conversation's history
    of 100 turns is one round trip, not 100). Envelope
    encrypt/decrypt CPU runs via ``run_blocking_io`` (one hop per write or
    single get; list/clear decrypt a fetched batch in one hop).

Dependencies:
    - typing: Type hints and annotations
    - Memory types and item definitions
    - Base store implementation
    - motet.core.distributed.redis_manager: PortalRedisClient facade
    - motet.core.security.encrypted_payload_store: envelope hash put/get
    - motet.core.utils.async_helpers: run_blocking_io for envelope CPU

Usage:
    from motet.core.memory.redis_store import RedisStore

    # Create store
    store = RedisStore(redis_client, tenant_id="acme")

    # Store memory
    store.upsert(memory_item)

    # Retrieve memory
    item = store.get("item_id")

    # A principal's facts, newest first
    facts = store.principal_facts("user-1", limit=50)

    # The facts every turn injects as pinned (the principal's, then the project's)
    pinned = store.pinned_facts("user-1")

    # The standing instructions every turn gets (the principal's, then the project's)
    instructions = store.instruction_facts("user-1")

Notes:
    - Provides distributed memory storage with Redis backend
    - Includes memory indexing and timestamp management
    - A row's tags are sealed in the row; there is no tag index
    - Includes comprehensive memory management
    - Supports distributed memory coordination
    - Integrates with Redis client and base store
    - Includes comprehensive observability and logging
    - Injected sync clients are wrapped in ``PortalRedisClient``
      (``memory_store``, binary). A client that is already the facade is
      reused so scoped views share one wrapper.
    - ``get`` answers None for an absent item or one in another scope. A row
      that is there but does not open (decrypt failure, a payload that is
      not a memory item, a row without its ``tenant_id`` or ``project_id``
      field) raises ``RecordUnreadable`` from ``get`` and from
      every list read; it is never skipped. ``delete`` still removes it.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from motet.core.distributed.tenant_keys import normalize_tenant_id
from typing import Any, Dict, List, Optional, Sequence, Tuple, TYPE_CHECKING

import structlog

from ..types import MemoryItem
from .base import BaseStore
from .constants import (
    EXCHANGE_TYPE,
    FACT_ROW_TYPE,
    FACTS_INDEX,
    INSTRUCTIONS_READ,
    PINNED_FACTS_READ,
    PROJECT_FACTS_INDEX,
)
from .facts import INSTRUCTION_INDEX, OWNER_INDEXES, PINNED_INDEX, OwnerIndex
from ..distributed.redis_manager import PortalRedisClient, get_portal_redis_client
from ..distributed.tenant_keys import decode_redis_id, tenant_key
from ..security.encrypted_payload_store import IsolationContext, SyncEncryptedPayloadStore
from ..security.encryption_contexts import EncryptionContext
from ..security.record_errors import RecordUnreadable, unreadable_record
from ..utils.redis_decode import normalize_redis_str_mapping
from ..records import change_log
from motet.core.retrieval.term_index import SURFACE_EXCHANGE, SURFACE_FACT, TermIndex
from ..utils.async_helpers import run_blocking_io

logger = structlog.get_logger(__name__)

# Rows a single pipeline reads (a conversation's history, a person's facts): one round trip each batch.
ROW_READ_BATCH = 200

# A turn's reads of its conversation, while ``conversation_reads_once`` is open: by conversation index key, the
# limit read, the ids newest first and the items read. A later read of no more entries is served from it.
_conversation_reads: "ContextVar[Optional[Dict[str, Tuple[int, List[str], Dict[str, MemoryItem]]]]]" = ContextVar(
    "motet_conversation_reads", default=None)


def _forget_conversation_reads() -> None:
    held_reads = _conversation_reads.get()
    if held_reads:
        held_reads.clear()


@contextmanager
def conversation_reads_once() -> Any:
    """Within the block, read each conversation's newest entries from Valkey once and serve later reads from it.

    A read of up to as many entries as a held read is served from it (the same
    entries, the same types filter); a larger read goes to Valkey and is held
    instead. Any write or delete of a memory row through a store forgets what
    is held for that conversation (a delete forgets everything held). Writes by
    another process are not seen until the block ends.
    """
    token = _conversation_reads.set({})
    try:
        yield
    finally:
        _conversation_reads.reset(token)

# A transcript row carries its conversation and sequence into the change log.
TRANSCRIPT_TYPE = "conversation_transcript"


def _transcript_sequence(item: MemoryItem) -> Optional[int]:
    """A transcript row's ``metadata.sequence``; None for any other row or one without a valid sequence."""
    if item.type != TRANSCRIPT_TYPE:
        return None
    try:
        return int((item.metadata or {})["sequence"])
    except (KeyError, TypeError, ValueError):
        return None

if TYPE_CHECKING:  # pragma: no cover
    pass


def _portal_memory_client(redis_client: Any) -> Any:
    """Wrap an injected sync client in the portal facade; reuse if already wrapped."""
    if isinstance(redis_client, PortalRedisClient):
        return redis_client
    return get_portal_redis_client(
        "memory_store",
        binary=True,
        sync_client=redis_client,
    )


class RedisStore(BaseStore):
    """
    Redis-backed memory store with multi-motet/multi-tenant isolation (ADR-0027).
    
    Uses hierarchical Redis keys:
    - {tenant_id}:mem:{project_id}:{memory_id}
    - {tenant_id}:mem:{project_id}:idx:{scope}
    - {tenant_id}:mem:{project_id}:principal:{principal_id}:idx
    - {tenant_id}:mem:{project_id}:conversation:{conversation_id}:idx
    - {tenant_id}:mem:{project_id}:conversation:{conversation_id}:turns (transcript rows, by sequence)
    
    The conversation_id index enables O(k) retrieval of conversation memories
    instead of O(n) where k = items in conversation and n = total memories.
    """
    def __init__(
        self, 
        redis_client,
        project_id: Optional[str] = None,
        tenant_id: Optional[str] = None,
        encryption_service=None,
    ) -> None:
        super().__init__(ttl_seconds=None)
        self._r = _portal_memory_client(redis_client)
        self._project_id = project_id or "default"
        tid = normalize_tenant_id(tenant_id)
        if not tid:
            raise ValueError("tenant_id is required for RedisStore")
        self._tenant_id = tid
        # Keys are ``{tenant}:mem:{motet}:…``.
        self._logical_prefix = f"mem:{self._project_id}:"
        self._prefix = tenant_key(self._tenant_id, self._logical_prefix.rstrip(":")) + ":"
        try:
            if encryption_service is not None:
                self._encryption_service = encryption_service
            else:
                from ..security.encryption_service import get_encryption_service

                self._encryption_service = get_encryption_service()
        except Exception as exc:
            logger.warning("memory_encryption_service_unavailable", error=str(exc))
            self._encryption_service = None

        # Centralize encrypted hash storage (ADR-0056): store `_envelope` + isolation fields.
        self._encrypted_store: Optional[SyncEncryptedPayloadStore] = None
        self._term_indexes: Dict[str, TermIndex] = {}

    def _key(self, item_id: str) -> str:
        """Generate hierarchical Redis key with project/tenant isolation"""
        return f"{self._prefix}{item_id}"

    def _logical(self, name: str) -> str:
        """A key of this store without the tenant prefix (as the change log names it)."""
        return f"{self._logical_prefix}{name}"

    #: Stored types the sealed term index covers, and the surface each indexes under.
    #: Row types with a sealed term index, by surface: transcript records and facts (a fact's postings follow
    #: every rewrite, so a superseded fact keeps them and recall's state filter decides).
    TERM_SURFACES: Dict[str, str] = {EXCHANGE_TYPE: SURFACE_EXCHANGE, FACT_ROW_TYPE: SURFACE_FACT}

    def term_index(self, surface: str) -> TermIndex:
        """The project's sealed term index for ``surface`` (its key derived once per store)."""
        found = self._term_indexes.get(surface)
        if found is None:
            found = TermIndex.for_tenant(self._tenant_id, project_id=self._project_id, surface=surface,
                                         encryption_service=self._encryption_service)
            self._term_indexes[surface] = found
        return found

    def term_candidates(self, question: str, *, surface: str, limit: int) -> List[Tuple[str, float]]:
        """Row ids the surface's term index names for ``question``, best BM25 first."""
        return self.term_index(surface).candidates(self._r, question, limit=limit)

    def prune_term_postings(self, doc_ids: Sequence[str], *, surface: str) -> int:
        """Remove the postings of rows that are gone (a row deleted while unreadable keeps none to name them by)."""
        if not doc_ids:
            return 0
        index = self.term_index(surface)
        pipe = self._r.pipeline()
        removed = sum(index.queue_remove(pipe, doc_id, self._r) for doc_id in doc_ids)
        pipe.execute()
        return removed

    def _term_entries(self, item: MemoryItem) -> List[Tuple[str, str, float]]:
        """The term postings of a row the index covers (none for any other type)."""
        surface = self.TERM_SURFACES.get(item.type or "")
        if not surface:
            return []
        return self.term_index(surface).entries(item.id, item.content or "")

    def _index_entries(self, item: MemoryItem) -> List[Tuple[str, str, float]]:
        """(logical index key, member, score) for every index ``item`` belongs to, its term postings included."""
        score = item.created_at.timestamp()
        names = ["idx:global", f"idx:{item.scope_type or 'conversation'}"]
        if item.principal_id:
            names.append(f"principal:{item.principal_id}:idx")
        if item.conversation_id:
            names.append(f"conversation:{item.conversation_id}:idx")
        if item.fact is not None:
            names.append(FACTS_INDEX)
            if item.scope_type == "global":
                names.append(PROJECT_FACTS_INDEX)
            names.extend(name for name, belongs in self._owner_indexes(item) if belongs)
        entries = [(self._logical(name), item.id, score) for name in dict.fromkeys(names)]
        turn = _transcript_sequence(item)
        if item.conversation_id and turn is not None:
            # The conversation's turns alone, scored by sequence: "the newest N turns" whatever else it holds.
            entries.append((self._logical(f"conversation:{item.conversation_id}:turns"), item.id, float(turn)))
        return entries + self._term_entries(item)

    @staticmethod
    def _owner_indexes(item: MemoryItem) -> List[Tuple[str, bool]]:
        """Each owner index (pinned, instructions) of a fact's owner, and whether the fact belongs there now.

        A row with no fact record, or no owner, has none.
        """
        if item.fact is None:
            return []
        return [(name, owner.belongs(item.fact)) for owner in OWNER_INDEXES if (name := owner.name(item))]

    def _index_key(self, scope: str = "global") -> str:
        """Generate hierarchical index key by scope"""
        return f"{self._prefix}idx:{scope}"

    def _principal_index_key(self, principal_id: str) -> str:
        """Generate principal-specific index key"""
        return f"{self._prefix}principal:{principal_id}:idx"

    def _conversation_index_key(self, conversation_id: str) -> str:
        """Generate conversation-specific index key for O(k) retrieval"""
        return f"{self._prefix}conversation:{conversation_id}:idx"

    def _conversation_turns_key(self, conversation_id: str) -> str:
        """The conversation's transcript rows only, scored by their ``metadata.sequence``."""
        return f"{self._prefix}conversation:{conversation_id}:turns"

    def _zrevrange_ids(self, key: str, start: int = 0, end: int = -1) -> List[str]:
        return [decode_redis_id(m) for m in (self._r.zrevrange(key, start, end) or [])]

    def _payload_store(self) -> SyncEncryptedPayloadStore:
        if not self._encryption_service:
            raise RuntimeError("Encryption service not available for memory store")
        if self._encrypted_store is None:
            self._encrypted_store = SyncEncryptedPayloadStore(
                service_name="memory_store",
                redis_client=self._r,
                encryption_service=self._encryption_service,
            )
        return self._encrypted_store

    def _read_isolation(self) -> IsolationContext:
        return IsolationContext(
            tenant_id=self._tenant_id,
            principal_id=None,
            project_id=self._project_id,
        )

    def _item_from_payload(self, payload: Any) -> Optional[MemoryItem]:
        if not isinstance(payload, dict):
            return None
        memory_data = payload.get("memory", payload)
        if not isinstance(memory_data, dict):
            return None
        return MemoryItem(**memory_data)

    def _decrypt_hash_row(
        self,
        item_id: str,
        key: str,
        data: Dict[Any, Any],
    ) -> Optional[MemoryItem]:
        """The item in a hash already read; None when it belongs to another scope.

        A row that is there but does not open (decrypt failure, a payload that
        is not a memory item) raises ``RecordUnreadable``: it is never absent.
        """
        try:
            payload = self._payload_store().decrypt_json(
                key=key,
                data=data,
                isolation=self._read_isolation(),
                context=EncryptionContext.MEMORY.value,
            )
        except PermissionError as exc:
            stored = normalize_redis_str_mapping(data)
            if not stored.get("tenant_id") or not stored.get("project_id"):
                # Every memory row carries its tenant and project: one without is malformed, not another scope.
                raise unreadable_record("memory", key, self._tenant_id, exc) from exc
            # Tenant/project/principal mismatch: the item belongs to another scope.
            logger.debug(
                "memory_scope_mismatch_skip",
                memory_id=item_id,
                tenant_id=self._tenant_id,
                project_id=self._project_id,
                error=str(exc),
            )
            return None
        try:
            item = self._item_from_payload(payload)
        except (TypeError, ValueError) as exc:
            raise unreadable_record("memory", key, self._tenant_id, exc) from exc
        if item is None:
            raise unreadable_record("memory", key, self._tenant_id, ValueError("payload is not a memory item"))
        return item

    def _fetch_hash_rows(
        self, item_ids: Sequence[str], batch: int = ROW_READ_BATCH
    ) -> List[Tuple[str, str, Dict[Any, Any]]]:
        """The stored hash of each id that has one, in the given order: one round trip a batch of ids."""
        rows: List[Tuple[str, str, Dict[Any, Any]]] = []
        ids = list(item_ids)
        for start in range(0, len(ids), batch):
            chunk = ids[start:start + batch]
            keys = [self._key(mid) for mid in chunk]
            pipe = self._r.pipeline(transaction=False)
            for key in keys:
                pipe.hgetall(key)
            for mid, key, data in zip(chunk, keys, pipe.execute()):
                if data:
                    rows.append((mid, key, data))
        return rows

    def _items_from_hash_rows(
        self,
        rows: Sequence[Tuple[str, str, Dict[Any, Any]]],
        *,
        types: Optional[List[str]] = None,
    ) -> List[MemoryItem]:
        items: List[MemoryItem] = []
        for mid, key, data in rows:
            item = self._decrypt_hash_row(mid, key, data)
            if item is None:
                continue
            if types and item.type not in types:
                continue
            items.append(item)
        return items

    def _load_items(
        self,
        item_ids: Sequence[str],
        *,
        types: Optional[List[str]] = None,
    ) -> List[MemoryItem]:
        rows = self._fetch_hash_rows(item_ids)
        if not rows:
            return []
        return run_blocking_io(self._items_from_hash_rows, rows, types=types)

    def conversation_index_count(self, conversation_id: str) -> int:
        """Member count of the conversation index. Does not decrypt payloads."""
        return len(self._zrevrange_ids(self._conversation_index_key(conversation_id)))

    def upsert(self, item: MemoryItem) -> None:
        """Store an item and its index entries, and log the change, in one transaction.

        ``project_id`` defaults to the store's; ``tenant_id`` is required (the
        item is sealed under the tenant's key).
        """
        held_reads = _conversation_reads.get()
        if held_reads and item.conversation_id:
            held_reads.pop(self._conversation_index_key(item.conversation_id), None)
            held_reads.pop(self._conversation_turns_key(item.conversation_id), None)
        if not item.project_id:
            item.project_id = self._project_id
        if not item.tenant_id:
            raise ValueError("Memory encryption requires tenant_id")
        mapping = self._payload_store().seal_json(
            key=self._key(item.id),
            payload={"schema_version": "redis-memory-envelope-v1", "memory": item.model_dump(mode="json")},
            isolation=IsolationContext(tenant_id=item.tenant_id, principal_id=item.principal_id, project_id=item.project_id),
            context=EncryptionContext.MEMORY.value,
        )
        indexes = self._index_entries(item)
        sequence = (item.metadata or {}).get("sequence") if item.type == TRANSCRIPT_TYPE else None
        pipe = self._r.pipeline()
        pipe.hset(self._key(item.id), mapping=mapping)
        for index, member, score in indexes:
            pipe.zadd(tenant_key(self._tenant_id, index), {member: score})
        for name, belongs in self._owner_indexes(item):
            if not belongs:
                # Unpinned, superseded or held since it was written: no longer injected from that index.
                pipe.zrem(tenant_key(self._tenant_id, self._logical(name)), item.id)
        change_log.put_hash(
            pipe, self._tenant_id, self._logical(item.id), mapping, family="memory", indexes=indexes,
            conversation_id=item.conversation_id or "",
            sequence=int(sequence) if sequence is not None else None,
        )
        pipe.execute()

    def _queue_remove(self, pipe: Any, item_id: str, item: Optional[MemoryItem]) -> None:
        pipe.delete(self._key(item_id))
        pipe.zrem(self._index_key("global"), item_id)
        if item is not None:
            for index, member, _score in self._index_entries(item):
                pipe.zrem(tenant_key(self._tenant_id, index), member)
            for name, _belongs in self._owner_indexes(item):
                pipe.zrem(tenant_key(self._tenant_id, self._logical(name)), item_id)
        change_log.delete(pipe, self._tenant_id, self._logical(item_id), family="memory")

    def delete(self, item_id: str) -> bool:
        """Remove one item and its index entries, and log the tombstone. True if the item existed.

        An item that does not decrypt is removed too (with its global index
        entry; its other index entries cannot be named without its payload).
        """
        try:
            item = self.get(item_id)
            existed = item is not None
        except RecordUnreadable:
            item, existed = None, True
        pipe = self._r.pipeline()
        self._queue_remove(pipe, item_id, item)
        pipe.execute()
        _forget_conversation_reads()
        return existed

    def get(self, item_id: str) -> Optional[MemoryItem]:
        """The item, or None when it is absent or in another scope; ``RecordUnreadable`` when it does not open.

        The ciphertext of an unreadable item is kept: deleting on a decrypt
        failure would drop conversation history for good.
        """
        key = self._key(item_id)
        data = self._r.hgetall(key) or {}
        if not data:
            return None
        return run_blocking_io(self._decrypt_hash_row, item_id, key, data)

    def all(self, scope: str = "global") -> List[MemoryItem]:
        """Get all memories within a specific scope (ADR-0027)"""
        return self._load_items(self._zrevrange_ids(self._index_key(scope)))

    def recent(self, limit: int = 5, scope: str = "global") -> List[MemoryItem]:
        """Get recent memories within a specific scope (ADR-0027)"""
        return self._load_items(self._zrevrange_ids(self._index_key(scope), start=0, end=limit - 1))

    def by_conversation(
        self,
        conversation_id: str,
        limit: int = 250,
        types: Optional[List[str]] = None,
    ) -> List[MemoryItem]:
        """
        Get memories for a specific conversation using indexed O(k) retrieval.
        
        This method uses the conversation_id index for efficient retrieval,
        avoiding the O(n) scan of all memories required by the generic `all()` method.
        
        Args:
            conversation_id: The conversation ID to retrieve memories for
            limit: Maximum number of memories to return (default 250)
            types: Optional list of memory types to filter (e.g., ["conversation_turn", "tool_invocation"])
            
        Returns:
            List of MemoryItem objects for the conversation, sorted by timestamp (most recent first)
        """
        # A read of transcript rows alone uses the turns index, so its limit counts turns, not every row.
        index_key = (self._conversation_turns_key(conversation_id) if types == [TRANSCRIPT_TYPE]
                     else self._conversation_index_key(conversation_id))
        held_reads = _conversation_reads.get()
        if held_reads is None:
            return self._load_items(self._zrevrange_ids(index_key, start=0, end=limit - 1), types=types)
        held = held_reads.get(index_key)
        if held is None or held[0] < limit:
            ids = self._zrevrange_ids(index_key, start=0, end=limit - 1)
            loaded = self._load_items(ids)
            held = (limit, ids, {item.id: item for item in loaded})
            held_reads[index_key] = held
        _read_limit, ids, items = held
        return [items[mid] for mid in ids[:limit] if mid in items and (not types or items[mid].type in types)]

    def turns_between(self, conversation_id: str, first: int, last: int) -> List[MemoryItem]:
        """The conversation's transcript rows with ``metadata.sequence`` from ``first`` to ``last``, oldest first."""
        if last < first:
            return []
        ids = [decode_redis_id(m) for m in (self._r.zrangebyscore(
            self._conversation_turns_key(conversation_id), first, last) or [])]
        return self._load_items(ids, types=[TRANSCRIPT_TYPE])

    def turns_page(self, conversation_id: str, before: Optional[int], count: int) -> Tuple[List[MemoryItem], bool]:
        """The newest ``count`` transcript rows with a sequence below ``before`` (all when None), oldest first.

        One reverse range read of the turns index for ``count`` + 1 ids; the
        flag says whether older rows remain.
        """
        if count <= 0:
            return [], False
        from motet.core.conversations.shelf import shelved_logical

        upper = "+inf" if before is None else f"({int(before)}"
        pipe = self._r.pipeline(transaction=False)
        pipe.zrevrangebyscore(self._conversation_turns_key(conversation_id), upper, "-inf", start=0, num=count + 1)
        pipe.exists(tenant_key(self._tenant_id, shelved_logical(self._project_id, conversation_id)))
        found, shelved = pipe.execute()
        if shelved:
            return self._shelved_turns_page(conversation_id, before, count)
        ids = [decode_redis_id(m) for m in (found or [])]
        more = len(ids) > count
        return self._load_items(list(reversed(ids[:count])), types=[TRANSCRIPT_TYPE]), more

    def _shelved_turns_page(self, conversation_id: str, before: Optional[int],
                            count: int) -> Tuple[List[MemoryItem], bool]:
        """``turns_page`` of a shelved conversation: the platform reads Postgres and returns the rows sealed."""
        from motet.core.conversations.shelf import read_shelved_page

        sealed, more = read_shelved_page(self._tenant_id, self._project_id, conversation_id, before=before,
                                         count=count)
        rows = [(key[len(self._logical_prefix):], tenant_key(self._tenant_id, key), mapping)
                for key, mapping in sealed if key.startswith(self._logical_prefix)]
        return run_blocking_io(self._items_from_hash_rows, rows, types=[TRANSCRIPT_TYPE]), more

    def shelved_conversations(self, conversation_ids: Sequence[str]) -> List[str]:
        """Which of ``conversation_ids`` are shelved (their rows are in Postgres): one round trip."""
        from motet.core.conversations.shelf import shelved_among

        return shelved_among(self._r, self._tenant_id, self._project_id, conversation_ids)

    def shelved_exchanges(self, conversation_ids: Sequence[str], query_vector: bytes, *,
                          per_conversation: int) -> List[Tuple[MemoryItem, float]]:
        """The exchanges of shelved conversations nearest ``query_vector`` (the stored form), opened, with their
        cosine similarity: the platform scores them from Postgres."""
        from motet.core.conversations.shelf import search_shelved

        found = search_shelved(self._tenant_id, self._project_id, conversation_ids, query_vector,
                               per_conversation=per_conversation)
        rows = [(key[len(self._logical_prefix):], tenant_key(self._tenant_id, key), mapping)
                for key, mapping, _score in found if key.startswith(self._logical_prefix)]
        scores = {key[len(self._logical_prefix):]: score for key, _mapping, score in found}
        items = run_blocking_io(self._items_from_hash_rows, rows, types=[EXCHANGE_TYPE])
        return [(item, scores.get(item.id, 0.0)) for item in items]

    def has_shelved_conversations(self, principal_id: str) -> bool:
        """Whether any of the person's conversations in this project is shelved."""
        from motet.core.conversations.shelf import any_shelved

        return any_shelved(self._r, self._tenant_id, self._project_id, principal_id)

    def older_exchanges(self, principal_id: str, query_vector: bytes, *, limit: int,
                        at_from: Optional[float] = None, at_to: Optional[float] = None
                        ) -> Tuple[List[Tuple[MemoryItem, float]], Dict[str, Any]]:
        """The detailed search: the person's shelved exchanges nearest ``query_vector`` (the stored form), opened,
        with their cosine similarity, and what the platform read. Holds a place while it runs; raises
        ``OlderSearchRefused`` over a limit."""
        from motet.core.conversations.shelf import older_search_slot, search_older

        with older_search_slot(self._r, self._tenant_id, principal_id):
            found, info = search_older(self._tenant_id, self._project_id, principal_id, query_vector, limit=limit,
                                       at_from=at_from, at_to=at_to)
        rows = [(key[len(self._logical_prefix):], tenant_key(self._tenant_id, key), mapping)
                for key, mapping, _score in found if key.startswith(self._logical_prefix)]
        scores = {key[len(self._logical_prefix):]: score for key, _mapping, score in found}
        items = run_blocking_io(self._items_from_hash_rows, rows, types=[EXCHANGE_TYPE])
        return [(item, scores.get(item.id, 0.0)) for item in items], info

    def by_principal(
        self,
        principal_id: str,
        limit: int = 100,
        types: Optional[List[str]] = None,
    ) -> List[MemoryItem]:
        """
        Get memories for a specific principal using indexed O(k) retrieval.
        
        This method uses the principal_id index for efficient retrieval,
        avoiding the O(n) scan of all memories required by the generic `all()` method.
        
        Args:
            principal_id: The principal/user ID to retrieve memories for
            limit: Maximum number of memories to return (default 100)
            types: Optional list of memory types to filter
            
        Returns:
            List of MemoryItem objects for the principal, sorted by timestamp (most recent first)
        """
        return self._load_items(
            self._zrevrange_ids(
                self._principal_index_key(principal_id), start=0, end=limit - 1
            ),
            types=types,
        )

    def get_many(self, item_ids: Sequence[str]) -> List[MemoryItem]:
        """Items for ``item_ids`` that exist and decrypt, in the given order."""
        return self._load_items(list(item_ids))

    def principal_facts(self, principal_id: str, limit: int = 500) -> List[MemoryItem]:
        """The principal's newest fact rows (current and superseded), newest first.

        The principal's index intersected with ``idx:facts`` on ids, before
        any decrypt.
        """
        facts = set(self._zrevrange_ids(f"{self._prefix}{FACTS_INDEX}"))
        ids = [mid for mid in self._zrevrange_ids(self._principal_index_key(principal_id)) if mid in facts]
        return self._load_items(ids[: max(int(limit), 0)])

    def project_facts(self, limit: int = 500) -> List[MemoryItem]:
        """The project's newest project (global-scope) facts, newest first."""
        return self._load_items(
            self._zrevrange_ids(f"{self._prefix}{PROJECT_FACTS_INDEX}", start=0, end=max(int(limit), 1) - 1)
        )

    def pinned_facts(self, principal_id: str, limit: int = PINNED_FACTS_READ) -> List[MemoryItem]:
        """The principal's current pinned facts from a trusted source, then the project's, newest first each.

        Read from the pinned indexes (at most ``limit`` of each), however many
        newer facts the principal or the project has.
        """
        return self._owner_facts(PINNED_INDEX, principal_id, limit)

    def instruction_facts(self, principal_id: str, limit: int = INSTRUCTIONS_READ) -> List[MemoryItem]:
        """The principal's current instructions from a trusted source, then the project's, newest first each.

        Read from the instruction indexes (at most ``limit`` of each), however
        many newer facts the principal or the project has.
        """
        return self._owner_facts(INSTRUCTION_INDEX, principal_id, limit)

    def _owner_facts(self, owner: OwnerIndex, principal_id: str, limit: int) -> List[MemoryItem]:
        end = max(int(limit), 1) - 1
        ids = self._zrevrange_ids(f"{self._prefix}{owner.principal.format(principal_id=principal_id)}",
                                  start=0, end=end)
        ids += self._zrevrange_ids(f"{self._prefix}{owner.project}", start=0, end=end)
        return self._load_items(list(dict.fromkeys(ids)))

    def fact_ids(self) -> List[str]:
        """Ids of every fact row in the project, newest first (no decrypt)."""
        return self._zrevrange_ids(f"{self._prefix}{FACTS_INDEX}")

    def facts(self, limit: Optional[int] = None) -> List[MemoryItem]:
        """Every fact row in the project (every principal's and the project's), newest first."""
        ids = self.fact_ids()
        return self._load_items(ids if limit is None else ids[: max(int(limit), 0)])

    def _all_ids(self, scope: str = "global") -> List[str]:
        """Get all memory IDs within a specific scope"""
        return self._zrevrange_ids(self._index_key(scope))

    def _delete_ids(self, item_ids: Sequence[str], items: Sequence[MemoryItem], batch: int = 200) -> None:
        _forget_conversation_reads()
        by_id = {item.id: item for item in items}
        ids = list(item_ids)
        for start in range(0, len(ids), batch):
            pipe = self._r.pipeline()
            for mid in ids[start:start + batch]:
                self._queue_remove(pipe, mid, by_id.get(mid))
            pipe.execute()

    def clear_conversation(self, conversation_id: str) -> int:
        """Delete every item of one conversation (its index, not a scan of the tenant)."""
        ids = self._zrevrange_ids(self._conversation_index_key(conversation_id))
        self._delete_ids(ids, self._load_items(ids))
        return len(ids)

    def clear_all(self) -> int:
        """Clear all memories for this project/tenant (ADR-0027)"""
        ids = self._all_ids(scope="global")
        self._delete_ids(ids, self._load_items(ids))
        return len(ids)

__all__ = ["RedisStore"]

