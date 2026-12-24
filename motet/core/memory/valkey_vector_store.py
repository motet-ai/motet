"""
Motet - Valkey Search Vector Store (LTM semantic memory)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-18

Description:
    Valkey Search (RediSearch-compatible) implementation of VectorStoreBase for long-term
    memory semantic search. Uses FT.CREATE / FT.SEARCH with HNSW vector index and
    TAG fields for tenant/principal/project/conversation/agent isolation and fact state. Shares
    operational patterns with function discovery but uses a separate index and
    key prefix so memory vectors never share namespace with tool/workflow discovery.
    Every memory vector belongs to a tenant: ``{tid}:memvec:{id}`` in the
    tenant's own index ``{index_name}:{tid}``.

    Embedding is the stack's embedding service's: ``embedding_fn`` embeds rows
    (as documents) and ``query_embedding_fn`` embeds questions (under the
    model's query prompt); the store never loads a model of its own, and a
    store built without a query function (index creation, migrations) cannot
    query. Pre-computed vectors can be written via ``add_with_vectors()``.

Dependencies:
    - sentence_transformers: Embeddings fallback (only loaded when no embedding_fn provided)
    - UnifiedRedisManager: Sync binary Redis client for HASH + binary vector payloads
    - search_errors: ``SearchIndexNotProvisioned`` for a missing tenant index
    - motet.core.distributed.valkey_search: the shared Valkey Search plumbing
      (portal-aware client for every Valkey call, float32 vectors, TAG
      escaping, the HNSW ``FT.CREATE`` and KNN ``FT.SEARCH`` shapes, the reply
      parser, ``creates_indexes``); this module keeps the memory schema, the
      filters and the row mapping
    - structlog: Logging

Usage:
    from motet.core.memory.valkey_vector_store import ValkeyVectorStore

    store = ValkeyVectorStore(
        index_name="imf_memory_vectors_idx",
        key_prefix="memvec:",
        embedding_fn=embedding_service.embed,
        query_embedding_fn=embedding_service.embed_query,
        embedding_dim=embedding_service.get_embedding_dimension(),
    )

    store.add([memory_item])
    store.add_with_vectors([memory_item], [pre_computed_vector])

    # A process with no embedding service (the platform worker) that only deletes vectors:
    delete_only_store().clear_all(tenant_id="acme", project_id="research")
    results = store.query("user query", top_k=5,
        tenant_id="t1", principal_id="p1", agent_id="core.default")

Notes:
    - Index holds vectors plus retrieval fields and never any memory text:
      the encrypted KV store is the only place content, a fact's subject,
      entities and a row's tags live. A fact's row also carries its ``fact_state`` (current
      or superseded), ``fact_kind`` and ``fact_source`` TAGs (fixed
      vocabularies). A query returns ids, retrieval fields and scores with
      empty content, and callers rehydrate the row from KV by id. Keyword
      scoring runs over those decrypted rows, never over the index.
    - ``query(fact_state="current")`` keeps current facts only;
      ``with_project_facts=True`` widens the principal filter to the
      principal's rows or the project's (global-scope) facts in one KNN; an
      agent filter then applies to the principal's rows only.
    - ``refresh_fact_fields`` rewrites a fact row's fact TAGs in place
      (supersede, edit) without re-embedding; a fact with no row yet
      is skipped (its indexing reads the current record from KV).
    - A hit's ``metadata["search_score"]`` is cosine similarity
      (``1 - vector_distance``, -1..1) and ``metadata["vector_distance"]``
      the index's cosine distance.
    - Requires Valkey Search / Redis Stack FT module on the server used by the binary client.
    - The ``agent_id`` TAG field enables direct agent isolation in FT.SEARCH queries.
    - ``_ensure_tenant_index`` creates a tenant's index when it is missing
      (platform processes only; a seat logs and relies on the platform) and
      warns when its vector dimension differs from the embedder's. It never
      changes an existing index: ``tenant_index_create_args`` gives the
      current schema, and the stored-data migrations rebuild an index whose
      schema has drifted from it.
    - Writes, queries, deletes and clears require a tenant.
    - A row records the derivation version of the tenant key its vector
      was transformed under (``dv``) beside the transform version (``vt``).
    - Every FT.SEARCH (``query``, ``clear_all``) logs and raises on
      failure; a failed search never reads as "no memories". A missing tenant
      index raises ``SearchIndexNotProvisioned``
      (``motet.core.distributed.search_errors``); a gateway refusal, a
      dimension mismatch or a dead connection re-raises the client error.
      Row deletes and fact-field rewrites raise the same way. One hit that
      does not reconstruct into a MemoryItem (its ``metadata_json`` not a
      JSON object, its ``created_at`` missing or not ISO) is skipped and
      logged at warning (``valkey_memory_item_reconstruct_failed``, with its
      memory id); the query logs how many it dropped.
    - Every row write and delete is one pipelined round trip with its change in
      the tenant's change log (``motet.core.records.change_log``, naming the
      row's conversation): a rebuild
      restores rows as stored, without re-embedding; a change of embedding
      model re-embeds. The pipeline is ``row_pipeline`` (not MULTI/EXEC):
      Valkey Search holds a MULTI change to an indexed key until the next
      search of its index, and that queue can abort a later save or wedge
      Valkey during a fork.
"""

from __future__ import annotations

import json
import os
from motet.core.utils.redis_decode import redis_text
from motet.core.distributed.tenant_keys import normalize_tenant_id
from motet.core.distributed.valkey_search import (
    ValkeySearchClient,
    creates_indexes as _creates_indexes,
    escape_tag_value as _escape_tag_query_value,
    float32_bytes,
    hash_index_create_args,
    knn_search_args,
    parse_search_rows,
    row_distance,
    row_pipeline,
)
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence, Union, cast

import structlog

from motet.core.retrieval.vector_transform import (
    SURFACE_MEMORY,
    VECTOR_TRANSFORM_VERSION,
    VT_FIELD,
    DV_FIELD,
    VectorTransform,
    transform_for,
)

from ..types import MemoryItem
from .base import VectorStoreBase, CacheMixin
from .facts import fact_state as _fact_state_of

logger = structlog.get_logger(__name__)

# The fields a KNN query returns (never text: a row holds none), the distance last.
_KNN_RETURN_FIELDS = (
    "memory_id",
    "metadata_json",
    "created_at",
    "tenant_id",
    "principal_id",
    "project_id",
    "conversation_id",
    "scope_type",
    "memory_type",
    "agent_id",
    "at",
    "vector_distance",
)


def _build_identity_filter(
    *,
    tenant_id: Optional[str] = None,
    principal_id: Optional[str] = None,
    conversation_id: Optional[str] = None,
    project_id: Optional[str] = None,
    agent_id: Optional[str] = None,
) -> str:
    """
    Build RediSearch TAG filter expression for tenant/principal/conversation/project/agent isolation.
    Returns empty string if no filters; otherwise returns predicate like
    @tenant_id:{t} @principal_id:{p} @conversation_id:{c} @project_id:{m} @agent_id:{a}.
    """
    parts: List[str] = []
    for field, val in (
        ("tenant_id", tenant_id),
        ("principal_id", principal_id),
        ("conversation_id", conversation_id),
        ("project_id", project_id),
        ("agent_id", agent_id),
    ):
        if val and str(val).strip():
            esc = _escape_tag_query_value(str(val).strip())
            parts.append(f"@{field}:{{{esc}}}")
    return " ".join(parts) if parts else ""


def _tag_any(field: str, values: Optional[Union[str, Sequence[str]]]) -> str:
    """``@field:{a|b}`` for one value or several (each escaped); "" for none."""
    if not values:
        return ""
    wanted = [values] if isinstance(values, str) else [v for v in values if v]
    if not wanted:
        return ""
    return f"@{field}:{{{'|'.join(_escape_tag_query_value(str(v)) for v in wanted)}}}"


def row_time(item: MemoryItem) -> float:
    """The time a vector row is filtered on (``at``, epoch seconds): ``metadata["at"]`` when set, else ``created_at``.

    An exchange row carries its turn's time in ``metadata["at"]`` (a backfilled
    one the transcript's); every other row its creation time.
    """
    raw = (item.metadata or {}).get("at")
    if raw is not None:
        try:
            return float(raw)
        except (TypeError, ValueError):
            pass
    created = item.created_at
    if created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    return created.timestamp()


def vector_row_mapping(item: MemoryItem, vector_bytes: bytes, *, derivation_version: Optional[int] = None) -> dict:
    """The vector row of ``item``: retrieval fields and the embedding, never memory text.

    ``derivation_version`` is the tenant's key version the vector's transform
    derives from (``VectorTransform.derivation_version``), stored as ``dv``.
    """
    tenant = (item.tenant_id or "") or "none"
    principal = (item.principal_id or "") or "none"
    project = (item.project_id or "") or "none"
    conv = (item.conversation_id or "") or "none"
    scope_t = (item.scope_type or "") or "none"
    mtype = (item.type or "") or "none"
    agent = str((item.metadata or {}).get("agent_id", "") or "").strip() or "none"
    created = item.created_at
    if hasattr(created, "isoformat"):
        created_s = created.isoformat()
    else:
        created_s = str(created)
    at = row_time(item)
    # Retrieval metadata only; content, subject, entities and tags stay
    # sealed in KV (ADR-0092, ADR-0177): no memory text is ever in a vector row.
    meta = {"scope_id": (item.metadata or {}).get("scope_id")}
    fact = item.fact
    if fact is not None:
        fact_fields = {
            b"fact_state": _fact_state_of(fact).encode("utf-8"),
            b"fact_kind": fact.kind.value.encode("utf-8"),
            b"fact_source": fact.source.value.encode("utf-8"),
        }
    else:
        fact_fields = {b"fact_state": b"none", b"fact_kind": b"none", b"fact_source": b"none"}
    return {
        **fact_fields,
        b"memory_id": str(item.id).encode("utf-8"),
        b"tenant_id": tenant.encode("utf-8"),
        b"principal_id": principal.encode("utf-8"),
        b"project_id": project.encode("utf-8"),
        b"conversation_id": conv.encode("utf-8"),
        b"scope_type": scope_t.encode("utf-8"),
        b"memory_type": mtype.encode("utf-8"),
        b"agent_id": agent.encode("utf-8"),
        b"metadata_json": json.dumps(meta, ensure_ascii=False).encode("utf-8"),
        b"created_at": created_s.encode("utf-8"),
        b"at": f"{at:.3f}".encode("utf-8"),
        b"embedding": vector_bytes,
        VT_FIELD.encode("utf-8"): str(VECTOR_TRANSFORM_VERSION).encode("utf-8"),
        **({DV_FIELD.encode("utf-8"): str(int(derivation_version)).encode("utf-8")} if derivation_version else {}),
    }


def _require_tenant(tenant_id: Optional[str]) -> str:
    """Memory vectors are always a tenant's: a usable tenant id or ValueError."""
    from ..distributed.tenant_keys import is_usable_tenant_id

    tid = normalize_tenant_id(tenant_id)
    if not is_usable_tenant_id(tid):
        raise ValueError("tenant_id is required for memory vectors")
    return tid


class ValkeyVectorStore(VectorStoreBase, CacheMixin):
    """Vector store for LTM memory using Valkey Search KNN + TAG filters (ADR-0092)."""

    def __init__(
        self,
        *,
        index_name: Optional[str] = None,
        key_prefix: Optional[str] = None,
        redis_client_id: str = "memory_vector_valkey",
        embedding_fn: Any,
        query_embedding_fn: Optional[Any] = None,
        embedding_dim: Optional[int] = None,
        enable_embedding_cache: bool = True,
        enable_result_cache: bool = False,
        encryption_service: Any = None,
    ) -> None:
        # ``embedding_fn`` embeds stored text (documents); ``query_embedding_fn`` embeds a question under the model's
        # query prompt. A store built for index creation alone has no query function and never queries.
        self._query_embedding_fn = query_embedding_fn
        # Every stored and queried vector goes through the project's keyed transform (the tenant's key, resolved
        # from the stack's encryption service when none is given).
        self._encryption_service = encryption_service
        self._index_name = index_name or os.getenv(
            "MOTET_MEMORY_VECTOR_VALKEY_INDEX", "imf_memory_vectors_idx"
        )
        self._key_prefix = key_prefix or os.getenv(
            "MOTET_MEMORY_VECTOR_VALKEY_PREFIX", "memvec:"
        )
        self._redis_client_id = redis_client_id

        from ..distributed.redis_manager import get_redis_manager

        self._redis = get_redis_manager().get_sync_binary_client(redis_client_id)

        self._embedding_fn = embedding_fn
        self._dim = int(embedding_dim) if embedding_dim is not None else len(embedding_fn("probe"))

        self._init_cache(enable_embedding_cache=enable_embedding_cache, enable_result_cache=enable_result_cache)
        super().__init__(ttl_seconds=None)

    def _portal_execute(self, *command: Any) -> Any:
        return self._search_client().execute(*command)

    def ping(self) -> bool:
        """True when the store's Valkey answers PING (the API's vector health probe)."""
        return bool(self._portal_execute("PING"))

    def _portal_call(self, op: Any) -> Any:
        """Run one client operation portal-aware (async client on a command portal)."""
        return self._search_client().call(op)

    def _search_client(self) -> ValkeySearchClient:
        return ValkeySearchClient(self._redis, client_id=self._redis_client_id, binary=True)

    def _search(self, *command: Any, event: str, tenant_id: str) -> Any:
        """Run one FT.SEARCH on a tenant index; log and raise on any failure.

        A missing tenant index raises ``SearchIndexNotProvisioned`` (the
        platform creates it); every other failure re-raises as is. A failed
        search never reads as "no memories".
        """
        from ..distributed.search_errors import SearchIndexNotProvisioned, is_missing_index_error

        index_name = command[1]
        try:
            return self._portal_execute(*command)
        except Exception as e:
            missing = is_missing_index_error(e)
            logger.error(
                event,
                index=index_name,
                tenant_id=tenant_id,
                error=str(e),
                error_type=type(e).__name__,
                index_missing=missing,
                exc_info=True,
            )
            if missing:
                raise SearchIndexNotProvisioned(
                    f"Memory vector index {index_name} does not exist; the platform "
                    "creates it (tenant provision or platform boot)"
                ) from e
            raise

    def _embed_query(self, text: str) -> List[float]:
        """A question's vector, under the model's query prompt."""
        if self._query_embedding_fn is None:
            raise RuntimeError("ValkeyVectorStore was built without a query embedding function; it cannot query")
        cache_key = f"query\x00{text}"
        if self._embed_cache_enabled and cache_key in self._embed_cache:
            return self._embed_cache[cache_key]
        emb = self._query_embedding_fn(text)
        emb = emb.tolist() if hasattr(emb, "tolist") else list(emb)
        if self._embed_cache_enabled:
            self._embed_cache[cache_key] = emb
        return emb

    def _embed_text(self, text: str) -> List[float]:
        cache_key = text
        if self._embed_cache_enabled and cache_key in self._embed_cache:
            return self._embed_cache[cache_key]
        emb = self._embedding_fn(text)
        emb = emb.tolist() if hasattr(emb, "tolist") else list(emb)
        if self._embed_cache_enabled:
            self._embed_cache[cache_key] = emb
        return emb

    def _to_float32_bytes(self, values: List[float]) -> bytes:
        return float32_bytes(values)

    def _transform(self, tenant_id: str, project_id: Optional[str]) -> VectorTransform:
        """The keyed transform of this tenant's project (memory vectors share one surface)."""
        return transform_for(getattr(self, "_encryption_service", None), tenant_id,
                             project_id=(project_id or "") or "none", surface=SURFACE_MEMORY, dim=self._dim)

    def query_vector(self, text: str, *, tenant_id: Optional[str], project_id: Optional[str]) -> bytes:
        """``text`` as a query, in the stored form (the project's transform, float32 bytes): what a stored vector is
        compared with."""
        tid = _require_tenant(tenant_id)
        return self._to_float32_bytes(self._transform(tid, project_id).apply(self._embed_query(text)))

    def _hash_index_create_args(self, index_name: str, prefix: str) -> List[Any]:
        """FT.CREATE arguments for a memory HASH + HNSW index on ``prefix``: retrieval fields, never text."""
        fields = [
            "memory_id",
            "TAG",
            "tenant_id",
            "TAG",
            "principal_id",
            "TAG",
            "project_id",
            "TAG",
            "conversation_id",
            "TAG",
            "scope_type",
            "TAG",
            "memory_type",
            "TAG",
            "agent_id",
            "TAG",
            "fact_state",
            "TAG",
            "fact_kind",
            "TAG",
            "fact_source",
            "TAG",
            "at",
            "NUMERIC",
        ]
        return hash_index_create_args(index_name, prefix, fields, dim=self._dim)

    def _create_hash_index(self, index_name: str, prefix: str, *, created_event: str) -> None:
        """Create a memory vector index. Ignore a race where another worker created it."""
        try:
            self._portal_execute(*self._hash_index_create_args(index_name, prefix))
            logger.info(created_event, index=index_name, prefix=prefix, dim=self._dim)
        except Exception as e:
            message = str(e).lower()
            if "already exists" in message or "index already exists" in message:
                logger.info(
                    "valkey_memory_vector_index_create_race",
                    index=index_name,
                    prefix=prefix,
                    error=str(e),
                )
                return
            logger.error(
                "valkey_memory_vector_index_create_failed",
                index=index_name,
                prefix=prefix,
                error=str(e),
                error_type=type(e).__name__,
                exc_info=True,
            )
            raise

    def _ensure_hash_index(self, index_name: str, prefix: str, *, created_event: str) -> None:
        """Create the index when it is missing; warn when its dimension differs from the embedder's."""
        try:
            info = self._portal_execute("FT.INFO", index_name)
        except Exception:
            if not _creates_indexes():
                # A seat never creates a search index: the platform does
                # (tenant provision, platform boot).
                logger.warning("valkey_memory_vector_index_missing", index=index_name,
                               note="created by the platform; not by this worker")
                return
            self._create_hash_index(index_name, prefix, created_event=created_event)
            return
        idx_dim = self._extract_vector_dim_from_ft_info(info)
        if idx_dim is not None and idx_dim != self._dim:
            logger.warning(
                "valkey_index_dimension_mismatch",
                index=index_name,
                index_dim=idx_dim,
                embedder_dim=self._dim,
                message="Index dimension does not match embedder; FT.SEARCH may fail. Recreate index or change embedding model.",
            )

    def _extract_vector_dim_from_ft_info(self, info: Any) -> Optional[int]:
        """Extract vector dimension from FT.INFO response (nested key-value structure)."""
        if not info or not isinstance(info, (list, tuple)):
            return None

        def _find_dim(obj: Any) -> Optional[int]:
            if isinstance(obj, (list, tuple)):
                for i, item in enumerate(obj):
                    key = item
                    if isinstance(key, (bytes, bytearray)):
                        key = key.decode("utf-8", errors="replace")
                    if str(key).lower() == "dim" and i + 1 < len(obj):
                        val = obj[i + 1]
                        if isinstance(val, (bytes, bytearray)):
                            val = val.decode("utf-8", errors="replace")
                        try:
                            return int(val)
                        except (TypeError, ValueError):
                            pass
                    found = _find_dim(item)
                    if found is not None:
                        return found
            return None

        return _find_dim(info)

    def _logical_hash_key(self, memory_id: str) -> str:
        return f"{self._key_prefix}{memory_id}"

    def _hash_key(self, memory_id: str, tenant_id: Optional[str]) -> str:
        from ..distributed.tenant_keys import tenant_key

        return tenant_key(_require_tenant(tenant_id), self._logical_hash_key(memory_id))

    def _logged(self, build: Any) -> Any:
        """Run ``build(pipe)`` as one round trip (the row and its change-log entry), portal-aware.

        Deliberately not a MULTI/EXEC transaction (``row_pipeline``): a plain
        pipeline keeps the single round trip and lets the index ingest the row
        at once instead of queueing it until the next search. ``build``
        queues the row's write last.
        """
        def _op(c: Any) -> Any:
            pipe = row_pipeline(c)
            build(pipe)
            return pipe.execute()

        return self._portal_call(_op)

    def _write_row(self, tenant_id: str, memory_id: str, mapping: Dict[Any, Any]) -> None:
        """Write a vector row and log it as stored (a rebuild restores it without re-embedding)."""
        from ..records import change_log

        key, logical = self._hash_key(memory_id, tenant_id), self._logical_hash_key(memory_id)
        conversation = redis_text(mapping.get(b"conversation_id", mapping.get("conversation_id")) or "")

        def _build(pipe: Any) -> None:
            # The indexed write goes last (``row_pipeline``): nothing may follow a write that blocks on the index.
            change_log.put_hash(pipe, tenant_id, logical, mapping, family="vector",
                                conversation_id="" if conversation == "none" else conversation)
            pipe.hset(key, mapping=mapping)

        self._logged(_build)

    def _delete_key(self, key: str) -> None:
        """Delete a vector row by its full key and log the tombstone."""
        from ..records import change_log

        tenant_id, _, logical = key.partition(":")

        def _build(pipe: Any) -> None:
            change_log.delete(pipe, tenant_id, logical, family="vector")
            pipe.delete(key)

        self._logged(_build)

    def _tenant_index_name(self, tenant_id: str) -> str:
        return f"{self._index_name}:{tenant_id}"

    def _index_for(self, tenant_id: Optional[str]) -> str:
        """The tenant's own index."""
        return self._tenant_index_name(_require_tenant(tenant_id))

    def _tenant_hash_prefix(self, tenant_id: str) -> str:
        from ..distributed.tenant_keys import tenant_key

        return tenant_key(tenant_id, self._key_prefix.rstrip(":")) + ":"

    def tenant_index_create_args(self, tenant_id: str) -> List[Any]:
        """The FT.CREATE arguments of the current schema for a tenant's index (schema drift checks)."""
        tid = _require_tenant(tenant_id)
        return self._hash_index_create_args(self._tenant_index_name(tid), self._tenant_hash_prefix(tid))

    def _ensure_tenant_index(self, tenant_id: str) -> None:
        tid = _require_tenant(tenant_id)
        self._ensure_hash_index(
            self._tenant_index_name(tid),
            self._tenant_hash_prefix(tid),
            created_event="valkey_memory_vector_tenant_index_created",
        )

    def _memory_item_to_mapping(self, item: MemoryItem, vector_bytes: bytes) -> dict:
        return vector_row_mapping(item, vector_bytes)


    def _memory_item_from_field_map(self, field_map: dict[Any, Any], distance: float) -> Optional[MemoryItem]:
        try:
            def _g(*names: str) -> Any:
                for n in names:
                    if n in field_map:
                        return field_map[n]
                    nb = n.encode("utf-8")
                    if nb in field_map:
                        return field_map[nb]
                return None

            mid = redis_text(_g("memory_id"))
            content = ""  # the index holds no content; the encrypted KV store does
            # Metadata or a time that does not parse makes the hit malformed (skipped
            # below, warned and counted), never one with no scope or a fresh time.
            meta_raw = _g("metadata_json")
            meta: dict = {}
            if meta_raw:
                meta = json.loads(redis_text(meta_raw))
                if not isinstance(meta, dict):
                    raise ValueError(f"metadata_json is {type(meta).__name__}, not an object")
            created_raw = redis_text(_g("created_at"))
            if not created_raw:
                raise ValueError("created_at is missing")
            created_at = datetime.fromisoformat(created_raw.replace("Z", "+00:00"))

            def _tag_or_none(name: str) -> Optional[str]:
                v = _g(name)
                s = redis_text(v)
                if not s or s == "none":
                    return None
                return s

            tenant_id = _tag_or_none("tenant_id")
            principal_id = _tag_or_none("principal_id")
            project_id = _tag_or_none("project_id")
            conversation_id = _tag_or_none("conversation_id")
            scope_type = _tag_or_none("scope_type") or "conversation"
            mtype = redis_text(_g("memory_type")) or "memory"
            agent_id = _tag_or_none("agent_id")

            meta = dict(meta)
            # COSINE index: distance is 1 - cosine similarity (0..2).
            similarity = max(-1.0, min(1.0, 1.0 - float(distance)))
            meta["search_score"] = similarity
            meta["vector_distance"] = float(distance)
            at_raw = redis_text(_g("at"))
            if at_raw:
                try:
                    meta["at"] = float(at_raw)
                except ValueError:
                    pass
            if agent_id:
                meta["agent_id"] = agent_id

            return MemoryItem(
                id=mid or "unknown",
                type=mtype,
                content=content,
                tags=[],
                metadata=meta,
                created_at=created_at,
                project_id=project_id,
                tenant_id=tenant_id,
                principal_id=principal_id,
                conversation_id=conversation_id,
                scope_type=scope_type,
                scope_id=meta.get("scope_id"),
            )
        except (TypeError, ValueError, KeyError, AttributeError) as e:
            # One malformed hit is skipped (the query counts it); a store or
            # search error never reaches here, it raises from ``_search``.
            raw_id = field_map.get("memory_id", field_map.get(b"memory_id"))
            logger.warning(
                "valkey_memory_item_reconstruct_failed",
                memory_id=redis_text(raw_id) or None,
                error=str(e),
                error_type=type(e).__name__,
            )
            return None

    def add(self, items: List[MemoryItem]) -> None:
        for m in items:
            emb = self._embed_text(m.content)
            transform = self._transform(_require_tenant(m.tenant_id), m.project_id)
            vec_bytes = self._to_float32_bytes(transform.apply(emb))
            mapping = vector_row_mapping(m, vec_bytes, derivation_version=transform.derivation_version)
            self._ensure_tenant_index(m.tenant_id)
            self._write_row(_require_tenant(m.tenant_id), m.id, mapping)

    def add_with_vectors(self, items: List[MemoryItem], vectors: List[List[float]]) -> None:
        """Write items with pre-computed embedding vectors (the model's; stored through the transform)."""
        if len(items) != len(vectors):
            raise ValueError(f"items ({len(items)}) and vectors ({len(vectors)}) must have same length")
        for m, vec in zip(items, vectors):
            transform = self._transform(_require_tenant(m.tenant_id), m.project_id)
            vec_bytes = self._to_float32_bytes(transform.apply(vec))
            mapping = vector_row_mapping(m, vec_bytes, derivation_version=transform.derivation_version)
            self._ensure_tenant_index(m.tenant_id)
            self._write_row(_require_tenant(m.tenant_id), m.id, mapping)

    def _build_knn_query(
        self,
        *,
        top_k: int,
        vec_bytes: bytes,
        tenant_id: Optional[str] = None,
        principal_id: Optional[str] = None,
        conversation_id: Optional[str] = None,
        project_id: Optional[str] = None,
        agent_id: Optional[str] = None,
        index_name: Optional[str] = None,
        fact_state: Optional[Union[str, Sequence[str]]] = None,
        with_project_facts: bool = False,
        memory_types: Optional[Sequence[str]] = None,
        at_from: Optional[float] = None,
        at_to: Optional[float] = None,
    ) -> List[Any]:
        filter_parts: List[str] = []

        # Identity isolation (ADR-0092). With project facts, the principal
        # filter becomes "this principal's rows or the project's facts".
        # A project fact belongs to no agent, so an agent filter narrows only
        # the principal's side of that OR.
        widen = bool(with_project_facts and principal_id and str(principal_id).strip())
        id_filter = _build_identity_filter(
            tenant_id=tenant_id,
            principal_id=None if widen else principal_id,
            conversation_id=conversation_id,
            project_id=project_id,
            agent_id=None if widen else agent_id,
        )
        if id_filter:
            filter_parts.append(id_filter)
        if widen:
            mine = f"@principal_id:{{{_escape_tag_query_value(str(principal_id).strip())}}}"
            if agent_id and str(agent_id).strip():
                mine = f"({mine} @agent_id:{{{_escape_tag_query_value(str(agent_id).strip())}}})"
            filter_parts.append(f"({mine} | @scope_type:{{global}})")
        tag_any = _tag_any("fact_state", fact_state)
        if tag_any:
            filter_parts.append(tag_any)
        tag_any = _tag_any("memory_type", memory_types)
        if tag_any:
            filter_parts.append(tag_any)
        if at_from is not None or at_to is not None:
            low = f"{float(at_from):.3f}" if at_from is not None else "-inf"
            high = f"{float(at_to):.3f}" if at_to is not None else "+inf"
            filter_parts.append(f"@at:[{low} {high}]")

        return knn_search_args(
            index_name or self._index_name,
            vec_bytes=vec_bytes,
            k=top_k,
            filter_expr=" ".join(filter_parts) or None,
            return_fields=_KNN_RETURN_FIELDS,
        )

    def query(
        self,
        text: str,
        top_k: int = 3,
        *,
        tenant_id: Optional[str] = None,
        principal_id: Optional[str] = None,
        conversation_id: Optional[str] = None,
        project_id: Optional[str] = None,
        agent_id: Optional[str] = None,
        fact_state: Optional[Union[str, Sequence[str]]] = None,
        with_project_facts: bool = False,
        memory_types: Optional[Sequence[str]] = None,
        at_from: Optional[float] = None,
        at_to: Optional[float] = None,
    ) -> List[MemoryItem]:
        cache_key = None
        if self._result_cache_enabled:
            cache_key = (
                text,
                top_k,
                tenant_id,
                principal_id,
                conversation_id,
                project_id,
                agent_id,
                fact_state if isinstance(fact_state, (str, type(None))) else tuple(fact_state),
                with_project_facts,
                tuple(memory_types or ()),
                at_from,
                at_to,
            )
            if cache_key in self._query_cache:
                return self._query_cache[cache_key]

        tid = _require_tenant(tenant_id)
        qvec = self._transform(tid, project_id).apply(self._embed_query(text))
        vec_bytes = self._to_float32_bytes(qvec)
        self._ensure_tenant_index(tid)
        cmd = self._build_knn_query(
            top_k=top_k,
            vec_bytes=vec_bytes,
            tenant_id=tid,
            principal_id=principal_id,
            conversation_id=conversation_id,
            project_id=project_id,
            agent_id=agent_id,
            index_name=self._index_for(tid),
            fact_state=fact_state,
            with_project_facts=with_project_facts,
            memory_types=memory_types,
            at_from=at_from,
            at_to=at_to,
        )
        resp = self._search(*cmd, event="valkey_memory_vector_query_failed", tenant_id=tid)

        out: List[MemoryItem] = []
        dropped = 0
        for field_map in parse_search_rows(resp):
            dist = row_distance(field_map)
            item = self._memory_item_from_field_map(field_map, dist)
            if not item:
                dropped += 1
                continue
            out.append(item)
        if dropped:
            logger.warning("valkey_memory_query_hits_dropped", tenant_id=tid, dropped=dropped, returned=len(out))

        if self._result_cache_enabled and cache_key is not None:
            self._query_cache[cache_key] = out
        return out

    def similarities(self, text: str, memory_ids: Sequence[str], *, tenant_id: Optional[str] = None,
                     project_id: Optional[str] = None) -> Dict[str, float]:
        """Cosine similarity of ``text`` (as a query) to each listed row's stored vector; rows without one are absent.

        For candidates another index named (the sealed term index), so they
        rank beside the KNN's hits on the same scale.
        """
        import math
        import struct

        tid = _require_tenant(tenant_id)
        if not memory_ids:
            return {}
        # The rows' project is the caller's (the term index that named them is the project's).
        qvec = self._transform(tid, project_id).apply(self._embed_query(text))
        qnorm = math.sqrt(sum(v * v for v in qvec)) or 1.0
        out: Dict[str, float] = {}
        for mid in memory_ids:
            key = self._hash_key(mid, tid)
            blob = self._portal_call(lambda c, k=key: c.hget(k, "embedding"))
            if not blob or len(blob) != 4 * len(qvec):
                continue
            vec = struct.unpack(f"<{len(qvec)}f", blob)
            norm = math.sqrt(sum(v * v for v in vec)) or 1.0
            out[mid] = sum(a * b for a, b in zip(qvec, vec)) / (qnorm * norm)
        return out

    def refresh_fact_fields(self, items: List[MemoryItem], *, tenant_id: Optional[str] = None,
                            project_id: Optional[str] = None) -> int:
        """Rewrite each fact's row fact TAGs from ``items`` (no re-embed); rows not indexed are skipped.

        Each row must be the tenant's and, when set, the project's. Raises on
        any read or write failure. Returns the rows rewritten.
        """
        tid = _require_tenant(tenant_id)
        updated = 0
        for item in items:
            if item.fact is None:
                continue
            try:
                key = self._hash_key(item.id, tid)
                raw = cast(dict[Any, Any], self._portal_call(lambda c, k=key: c.hgetall(k)))
                if not raw:
                    continue
                field_map: dict[Any, Any] = {redis_text(bk): bv for bk, bv in raw.items()}
                if redis_text(field_map.get("tenant_id")) != tid:
                    continue
                if project_id and redis_text(field_map.get("project_id")) not in (project_id, "none", ""):
                    continue
                fresh = self._memory_item_to_mapping(item, b"")
                for name in ("fact_state", "fact_kind", "fact_source"):
                    field_map[name] = fresh[name.encode("utf-8")]
                self._write_row(tid, item.id, field_map)
                updated += 1
            except Exception as e:
                logger.error("valkey_memory_vector_refresh_fact_failed", memory_id=item.id, tenant_id=tid,
                             error=str(e), error_type=type(e).__name__, exc_info=True)
                raise
        return updated

    def delete_ids(
        self,
        ids: List[str],
        *,
        tenant_id: Optional[str] = None,
        principal_id: Optional[str] = None,
        conversation_id: Optional[str] = None,
        project_id: Optional[str] = None,
        agent_id: Optional[str] = None,
    ) -> int:
        tenant_id = _require_tenant(tenant_id)
        if not ids:
            return 0
        deleted = 0
        for mid in ids:
            try:
                key = self._hash_key(mid, tenant_id)
                raw = cast(dict[Any, Any], self._portal_call(lambda c, k=key: c.hgetall(k)))
                if not raw:
                    continue
                field_map: dict[Any, Any] = {}
                for bk, bv in raw.items():
                    kb = redis_text(bk)
                    field_map[kb] = bv
                if redis_text(field_map.get("tenant_id")) != tenant_id:
                    continue
                if principal_id and redis_text(field_map.get("principal_id")) not in (principal_id, "none", ""):
                    continue
                if project_id and redis_text(field_map.get("project_id")) not in (project_id, "none", ""):
                    continue
                self._delete_key(key)
                deleted += 1
            except Exception as e:
                logger.error("valkey_memory_vector_delete_failed", memory_id=mid, tenant_id=tenant_id,
                             error=str(e), error_type=type(e).__name__, exc_info=True)
                raise
        return deleted

    def clear_all(
        self,
        *,
        tenant_id: Optional[str] = None,
        principal_id: Optional[str] = None,
        conversation_id: Optional[str] = None,
        project_id: Optional[str] = None,
        agent_id: Optional[str] = None,
    ) -> int:
        """Clear a tenant's vector documents (optionally narrowed by principal, conversation, project, agent)."""
        tid = _require_tenant(tenant_id)
        id_filter = _build_identity_filter(
            tenant_id=tid,
            principal_id=principal_id,
            conversation_id=conversation_id,
            project_id=project_id,
            agent_id=agent_id,
        )
        return self._clear_by_filter(id_filter, limit=100000, tenant_id=tid)

    def _clear_by_filter(self, filter_expr: str, *, tenant_id: str, limit: int = 10000) -> int:
        """Delete documents in the tenant's index matching a RediSearch filter (paginated)."""
        index_name = self._index_for(tenant_id)
        n = 0
        page_size = min(limit, 1000)
        while n < limit:
            resp = self._search(
                "FT.SEARCH",
                index_name,
                filter_expr,
                "LIMIT",
                "0",
                str(page_size),
                "NOCONTENT",
                "DIALECT",
                "2",
                event="valkey_memory_vector_clear_failed",
                tenant_id=tenant_id,
            )
            if not resp or len(resp) < 2:
                break
            total_hits: Optional[int] = None
            try:
                total_hits = int(resp[0])
            except Exception:
                total_hits = None
            batch_keys = []
            for i in range(1, len(resp)):
                rk = resp[i]
                key = redis_text(rk)
                batch_keys.append(key)
            deleted_this_round = 0
            for key in batch_keys:
                try:
                    self._delete_key(key)
                except Exception as e:
                    logger.error("valkey_memory_vector_delete_failed", key=key, index=index_name,
                                 error=str(e), error_type=type(e).__name__, exc_info=True)
                    raise
                n += 1
                deleted_this_round += 1
                if n >= limit:
                    break
            # Always re-query from offset 0 because deleting documents mutates result set.
            if deleted_this_round == 0:
                break
            if total_hits is not None and n >= total_hits:
                break
        return n

def delete_only_store() -> ValkeyVectorStore:
    """The memory vector store for a process that only deletes vectors (the platform worker's project delete).

    Deleting needs the tenant's index and keys, not an embedding service,
    which the platform worker does not have. The store has the stack's
    index and key names; asked to embed anything, it raises.
    """
    from ..config import get_config

    def _embeds_nothing(_text: Any) -> Any:
        raise RuntimeError("this memory vector store deletes vectors only; it has no embedding service")

    config = get_config()
    return ValkeyVectorStore(
        index_name=getattr(config, "memory_vector_valkey_index", None),
        key_prefix=getattr(config, "memory_vector_valkey_prefix", None),
        redis_client_id=getattr(config, "memory_vector_redis_client_id", "memory_vector_valkey"),
        embedding_fn=_embeds_nothing, embedding_dim=1, enable_embedding_cache=False,
    )


__all__ = ["ValkeyVectorStore", "delete_only_store"]
