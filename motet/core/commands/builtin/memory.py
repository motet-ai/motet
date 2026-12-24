"""
Motet - Distributed Memory Commands

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-22

Description:
    The memory commands every worker runs: ``core.memory_store`` (one row;
    a principal- or global-scope row is a fact), ``core.memory_vector_index``
    (the async follow-on that embeds a long-term row into the tenant's
    vector index), ``core.memory_recall`` (the caller's and the project's
    facts, by meaning or newest first) and ``core.memory_forget`` (the
    caller's facts by id, description or subject, with the supersede
    cascade), and ``core.conversation_search`` (passages from the caller's
    own conversations: exchanges and summaries, by meaning, keywords and
    date; bundle code needs ``conversations: read``). Scope is the verified
    context's tenant, project and principal.

Dependencies:
    - motet.core.memory.manager.MemoryManager: ``store_memory``,
      ``hybrid_retrieve`` and ``search_conversations`` through ``motet.memory``'s
      manager proxy; ``forget`` on the worker's manager (``motet.memory.forget``
      is the SDK's, with public models)
    - motet.core.commands.command_data_classes: the commands' data models
    - The stack's vector store and the worker's embedding service
      (``core.memory_vector_index``)

Usage:
    from motet.core.commands.builtin.memory import memory_store, memory_recall

    stored = motet.do(memory_store, data=MemoryStoreData(
        content="You are vegetarian", type="fact", long_term=True,
        source="user_stated", kind="preference", subject="diet",
    ))
    facts = motet.do(memory_recall, data=MemoryRecallData(query="what do I eat?", limit=5))
    motet.do(memory_forget, data=MemoryForgetData(subject="diet"))

Notes:
    - ``memory_store`` writes a fact for a principal row: source, kind,
      subject, entities, confidence, pinned, safety_critical and evidence
      pass to the manager, which supersedes a current fact with the same subject; the
      result names what it superseded and any duplicate. It refuses a
      global row: project facts are written by an admin through the
      memories API or by a bundle through ``motet.memory``. Rows of other
      scopes are conversation episodes and turn scratch, written by the
      runtime (transcripts), never by bundles. ``store_in_scope`` is its
      body, which ``motet.memory.store_row`` runs inline outside a
      resumable body (no command round trip, the same checks)
    - ``memory_recall`` returns facts only, through ``hybrid_retrieve``:
      with a query, by meaning and keyword coverage; without one, the
      newest facts. ``include_superseded`` adds facts a newer one replaced
    - ``memory_vector_index`` carries the fact record into the vector row
      (state, kind and source; never the text, which stays sealed in KV)
    - ``memory_forget`` cascades to the facts a forgotten fact superseded
      (``cascaded``); ``description`` and ``subject`` select facts by
      meaning or by stored subject, and a forget that matched nothing
      returns the closest current facts (``candidates``)
    - These results are the runtime's rows; ``motet.memory`` maps them to the
      SDK's public models (``motet.core.memory.public``)
"""

from typing import Any, Dict, Optional

import structlog

from motet import motet
from motet.core.commands.decorator import get_motet_context, MotetContext
from motet.core.commands.utils import require_context_field
from motet.core.types import PoolType, MemoryScopeType, serialize_memory_items
from motet.core.commands.command_data_classes import (
    ConversationSearchData,
    MemoryStoreData,
    MemoryVectorIndexData,
    MemoryForgetData,
    MemoryRecallData,
)
from motet.core.commands.open_to import OpenTo
from motet.core.types import MemoryItem
from motet.core.distributed.tenant_keys import normalize_tenant_id

logger = structlog.get_logger(__name__)


def _enforce_tenant_context_for_memory(motet: MotetContext, operation: str) -> None:
    """
    Enforce tenant presence for memory operations when tenant filtering is enabled.

    This prevents silent namespace drift where store/recall falls back to default
    tenant context and reads/writes different prefixes.
    """
    cfg = getattr(getattr(motet, "stack", None), "config", None)
    enforce = bool(getattr(cfg, "tenant_enforce_memory_filter", False))
    if enforce:
        require_context_field(
            motet,
            field_name="tenant_id",
            operation=f"{operation} when tenant_enforce_memory_filter is enabled",
            error_template="{field} is required for {operation}",
        )


def _log_memory_context(motet: MotetContext, operation: str, extra: Optional[Dict[str, Any]] = None) -> None:
    """Log key context fields used for memory namespace routing."""
    fields: Dict[str, Any] = {
        "operation": operation,
        "command_id": getattr(motet, "command_id", None),
        "task_id": getattr(motet, "task_id", None),
        "tenant_id": getattr(motet, "tenant_id", None),
        "project_id": getattr(motet, "project_id", None),
        "principal_id": getattr(motet, "principal_id", None),
        "conversation_id": getattr(motet, "conversation_id", None),
    }
    if extra:
        fields.update(extra)
    logger.info("memory_command_context", **fields)


def _trusted_store_conversation_id(motet: MotetContext, requested: Optional[str]) -> Optional[str]:
    """Allow a store override for the current conversation, a recorded child, or one started from it."""
    cid = str(requested or "").strip()
    if not cid:
        return None
    current = str(getattr(motet, "conversation_id", None) or "").strip()
    if cid == current:
        return cid
    tenant_id = normalize_tenant_id(getattr(motet, "tenant_id", None)) or None
    from motet.core.conversations.lineage import parent_conversation_id_of

    parent = parent_conversation_id_of(cid, tenant_id=tenant_id)
    if parent and parent == current:
        return cid
    from motet.core.conversations.started import was_started_from

    if current and was_started_from(str(getattr(motet, "project_id", None) or "default"), tenant_id or "",
                                    str(getattr(motet, "principal_id", None) or ""), cid, current):
        return cid
    logger.warning(
        "memory_store_conversation_id_override_rejected",
        requested=cid,
        current=current or None,
        tenant_id=tenant_id,
    )
    return None


# === Memory Storage ===

@motet.command(
    open_to=OpenTo.MEMBERS,
    description=(
        "Store one memory row in the caller's tenant and project. A principal row (long_term, or scope_type "
        "principal) is a fact with source, kind and subject; other rows are conversation episodes and turn "
        "scratch. Project facts (scope_type global) are refused here."
    ),
    timeout_seconds=30,
    preferred_pool_type=PoolType.HIGH_CONCURRENCY
)
def memory_store(data: MemoryStoreData) -> Dict[str, Any]:
    """
    Store one row through ``MemoryManager.store_memory`` in the caller's scope.

    ``long_term`` without a ``scope_type`` is the principal's fact, kept
    across their conversations. Without either, the row is filed in the
    current conversation (conversation scope). ``conversation_id`` is
    honoured only for the current conversation or a recorded child of it;
    a ``conversation_id`` in ``metadata`` is dropped.

    Returns ``memory_id``, ``stored`` and, for a fact, ``superseded``,
    ``duplicate_of`` and ``status`` (``current`` or ``held``).

    Example:
        result = motet.do(memory_store, data=MemoryStoreData(
            content="You are vegetarian", type="fact", long_term=True,
            source="user_stated", kind="preference", subject="diet",
        ))
    """

    return store_in_scope(get_motet_context(), data)


def store_in_scope(motet: MotetContext, data: MemoryStoreData) -> Dict[str, Any]:
    """``core.memory_store``'s body with every check, for runtime code already on a memory worker.

    ``motet.memory.store_row`` runs it inline outside a resumable body, so a
    transcript write costs no command round trip; the command runs the same
    function.
    """
    if not motet.memory:
        raise ValueError("Memory manager not available")
    _enforce_tenant_context_for_memory(motet, "memory_store")
    _log_memory_context(
        motet,
        "memory_store",
        extra={"memory_type": data.type, "scope_type": data.scope_type},
    )

    scope = None
    if data.scope_type:
        try:
            scope = MemoryScopeType(data.scope_type)
        except ValueError:
            raise ValueError(f"Unknown memory scope_type '{data.scope_type}'")
    if scope == MemoryScopeType.GLOBAL:
        # A project fact reaches every member's turns: an admin writes it in
        # Manage, a bundle through motet.memory.store(scope="project"), which
        # names the bundle from the running code. No caller names a writer.
        raise ValueError("core.memory_store does not write project facts (scope_type 'global'); an admin writes "
                         "them in Manage, a bundle with motet.memory.store(..., scope=\"project\")")
    if not scope and data.long_term:
        scope = MemoryScopeType.PRINCIPAL

    caller_metadata = dict(data.metadata or {})
    caller_metadata.pop("conversation_id", None)
    override_cid = _trusted_store_conversation_id(motet, data.conversation_id)
    if override_cid:
        caller_metadata["conversation_id"] = override_cid
    fact_fields = {
        name: getattr(data, name)
        for name in ("source", "kind", "subject", "entities", "confidence", "pinned", "safety_critical",
                     "evidence_span")
        if getattr(data, name) is not None
    }
    if fact_fields:
        fact_fields.setdefault("created_by", "core.memory_store")
    result = motet.memory.store_memory(
        content=data.content,
        type=data.type,
        metadata=caller_metadata,
        scope=scope,
        long_term=data.long_term,
        motet_context=motet,
        **fact_fields,
    )
    out: Dict[str, Any] = {"memory_id": result["id"], "stored": True}
    for key in ("superseded", "duplicate_of", "status"):
        if key in result:
            out[key] = result[key]
    return out


@motet.command(
    open_to=OpenTo.AUTHORS,
    description="Load a memory row by id and upsert its embedding into the vector store for semantic search.",
    timeout_seconds=120,
    preferred_pool_type=PoolType.HIGH_CONCURRENCY,
)
def memory_vector_index(data: MemoryVectorIndexData) -> Dict[str, Any]:
    """
    Load a memory row from KV by id and upsert its embedding into the vector store (ADR-0092).

    Runs as a fire-and-forget follow-on after ``memory_store`` persists to KV. Indexing is
    always async (Valkey-only), so the critical path does not block on embedding or Valkey
    Search I/O.
    """
    motet = get_motet_context()

    if not motet.memory:
        raise ValueError("Memory manager not available")
    vector_store = motet.memory._vector_store("memory_vector_index")
    if vector_store is None:
        raise ValueError("Vector memory is off on this worker")
    _enforce_tenant_context_for_memory(motet, "memory_vector_index")
    _log_memory_context(
        motet,
        "memory_vector_index",
        extra={"memory_id": data.memory_id},
    )

    kv = motet.memory._scoped_kv_store(motet)
    if not kv or not hasattr(kv, "get"):
        raise ValueError("KV store not available")

    item = kv.get(data.memory_id)
    if not item:
        logger.warning("memory_vector_index_kv_miss", memory_id=data.memory_id)
        return {"indexed": False, "memory_id": data.memory_id, "reason": "not_found"}

    vitem = MemoryItem(
        id=item.id,
        type=item.type,
        content=item.content,
        tags=list(item.tags or []),
        metadata=dict(item.metadata or {}),
        project_id=item.project_id,
        tenant_id=item.tenant_id,
        principal_id=item.principal_id,
        conversation_id=item.conversation_id,
        scope_type=item.scope_type,
        scope_id=item.scope_id,
        fact=item.fact,
        created_at=item.created_at,
    )

    try:
        # Prefer centralized EmbeddingService (shared model, avoids duplicate load)
        embedding_service = motet._worker_context.get("embedding_service") if hasattr(motet, "_worker_context") else None
        if embedding_service and hasattr(vector_store, "add_with_vectors"):
            vec = embedding_service.embed(vitem.content)
            vector_store.add_with_vectors([vitem], [vec])
        else:
            vector_store.add([vitem])
    except Exception as e:
        logger.error(
            "memory_vector_index_add_failed",
            memory_id=data.memory_id,
            error=str(e),
            error_type=type(e).__name__,
            exc_info=True,
        )
        raise
    return {"indexed": True, "memory_id": data.memory_id}


# === Memory Recall ===

@motet.command(
    open_to=OpenTo.MEMBERS,
    description=(
        "Recall the caller's facts and the project's facts: by meaning for a query, else the newest. "
        "Current facts only unless include_superseded."
    ),
    timeout_seconds=30,
    preferred_pool_type=PoolType.HIGH_CONCURRENCY
)
def memory_recall(data: MemoryRecallData) -> Dict[str, Any]:
    """
    Recall facts through ``MemoryManager.hybrid_retrieve``, never filtered by conversation.

    With a query, the caller's and the project's facts by meaning (cosine
    >= 0.30) and keyword coverage; without one, the newest. Facts a newer
    one replaced come back only with ``include_superseded``. Returns
    ``items`` (serialized facts with their ``fact`` record) and ``count``.

    Example:
        result = motet.do(memory_recall, data=MemoryRecallData(query="where do I live?", limit=5))
    """

    motet = get_motet_context()

    if not motet.memory:
        raise ValueError("Memory manager not available")
    _enforce_tenant_context_for_memory(motet, "memory_recall")
    _log_memory_context(
        motet,
        "memory_recall",
        extra={"limit": data.limit, "query_present": bool(data.query)},
    )
    results = motet.memory.hybrid_retrieve(
        query=data.query,
        limit=max(int(data.limit or 1), 1),
        motet_context=motet,
        current_only=not data.include_superseded,
    )
    items = serialize_memory_items(results)
    return {"items": items, "count": len(items)}


# === Memory Forget ===

@motet.command(
    open_to=OpenTo.MEMBERS,
    description=(
        "Forget the caller's facts by id, description (by meaning) or subject, with the older facts they "
        "superseded; their vectors go too."
    ),
    timeout_seconds=30,
    preferred_pool_type=PoolType.HIGH_CONCURRENCY
)
def memory_forget(data: MemoryForgetData) -> Dict[str, Any]:
    """
    Delete the caller's own memories by id, description or subject.

    Rows of other principals in the project are skipped. ``description``
    deletes the caller's own long-term facts that match it by meaning, and
    ``subject`` the current facts about a subject; they are returned under
    ``forgotten``, or, when nothing matched, the closest current facts
    under ``candidates`` (whole rows). Every forgotten fact takes the facts
    it superseded with it (``cascaded``). ``forgotten`` lists the rows any
    selector deleted.

    Example:
        result = motet.do(memory_forget, data=MemoryForgetData(
            description="my favourite fruit is the persimmon"
        ))
    """

    motet_ctx = get_motet_context()

    if not motet_ctx.memory:
        raise ValueError("Memory manager not available")
    _enforce_tenant_context_for_memory(motet_ctx, "memory_forget")
    _log_memory_context(
        motet_ctx,
        "memory_forget",
        extra={
            "ids_count": len(data.memory_ids or []),
            "by_description": bool(data.description),
            "by_subject": bool(data.subject),
        },
    )

    # ``motet.memory.forget`` is the SDK surface (public models); the command answers with the manager's rows.
    manager = (getattr(motet_ctx, "_worker_context", None) or {}).get("memory_manager")
    if manager is None:
        raise ValueError("Memory manager not available")
    result = manager.forget(
        memory_ids=data.memory_ids,
        description=data.description,
        subject=data.subject,
        motet_context=motet_ctx,
    )

    out = {
        "deleted": result.get("deleted", 0),
        "ids": result.get("ids", []),
        "vector_deleted": result.get("vector_deleted", 0),
        "forgotten": result.get("forgotten", []),
        "cascaded": result.get("cascaded", []),
    }
    if result.get("candidates"):
        out["candidates"] = result["candidates"]
    return out


# === Conversation Search ===

@motet.command(
    open_to=OpenTo.MEMBERS,
    description=(
        "Search the caller's own conversations in this project for what was said: passages by the person and "
        "the agent with their dates. Date phrases in the query filter by when."
    ),
    timeout_seconds=60,
    preferred_pool_type=PoolType.HIGH_CONCURRENCY,
)
def conversation_search(data: ConversationSearchData) -> Dict[str, Any]:
    """
    Search the caller's exchanges and conversation summaries (``MemoryManager.search_conversations``).

    The conversation the call is made from is left out unless
    ``include_current``. ``since`` / ``until`` bound when it was said;
    without them, date phrases in the query do. Returns ``results`` (conversation, title, date,
    passages labelled ``you`` / ``agent`` / ``summary``, score),
    ``date_range``, ``searched`` and ``older`` (whether the detailed search
    over shelved conversations ran: with ``include_older``, or when nothing
    else matched). Visible to the caller only; never injected into a turn.

    Example:
        found = motet.do(conversation_search, data=ConversationSearchData(query="what did we decide about the boat?"))
    """
    motet_ctx = get_motet_context()

    if not motet_ctx.memory:
        raise ValueError("Memory manager not available")
    _enforce_tenant_context_for_memory(motet_ctx, "conversation_search")
    _log_memory_context(motet_ctx, "conversation_search", extra={"limit": data.limit})
    exclude = None if data.include_current else (motet_ctx.conversation_id or None)
    return motet_ctx.memory.search_conversations(data.query, limit=data.limit, since=data.since,
                                                 until=data.until, exclude_conversation=exclude,
                                                 motet_context=motet_ctx, include_older=data.include_older,
                                                 conversation_id=data.conversation_id)


__all__ = [
    "conversation_search",
    "memory_store",
    "memory_vector_index",
    "memory_recall",
    "memory_forget",
    "store_in_scope",
]
