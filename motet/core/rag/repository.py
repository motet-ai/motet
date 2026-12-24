"""
Motet - Artifact RAG Valkey Repository

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-18

Description:
    Stores and retrieves artifact text chunks in a tenant-scoped Valkey
    Search index. The repository owns FT.CREATE/FT.SEARCH command construction,
    deterministic chunk keys, isolation filters, and TTL synchronization with
    source artifact retention. Chunks live at
    ``{tenant}:artifact_chunk:{tenant}:{source}:{strategy}:{index}``. A
    chunk's text and structured payload are sealed in its hash (``_envelope``,
    the encrypted payload store's envelope under the tenant's key, context
    ``artifact_chunk``, bound to the chunk's key and its tenant, project and
    principal labels); the index holds vectors and filter fields, never text.
    Every read path (the KNN query, the scoped scan) opens the envelope after
    Valkey answers, so a chunk reaches the retriever with its text and a
    chunk that does not open raises ``RecordUnreadable``.

Dependencies:
    - motet.core.distributed.valkey_search: the shared Valkey Search plumbing
      (portal-aware client, float32 vectors, TAG escaping, the HNSW field of
      ``FT.CREATE``, the KNN ``FT.SEARCH`` shape, the reply parser,
      ``creates_indexes``)
    - motet.core.distributed.redis_manager for the sync binary Redis client
    - motet.core.security.encrypted_payload_store: ``SyncEncryptedPayloadStore``
      seals a chunk's text on write and opens it on read
    - motet.core.rag.types for chunk and search result models

Usage:
    repository = ArtifactChunkRepository()
    repository.upsert_chunks(chunks, embeddings)
    results = repository.search(query_embedding, tenant_id="tenant", ...)

Notes:
    - On a seat a command runs on a portal whose shared client is async:
      the term index's reads and the row pipelines go through the portal
      facade (``_client``), so they look synchronous there and off it alike.
    - Search is fail-closed when required scope fields are absent.
    - The lexical half of hybrid retrieval starts from the project's sealed
      term index (``lexical_candidates``: postings written with each chunk
      in ``upsert_chunks``, removed in ``delete_source_chunks``, pruned on
      read when a row is gone) and is scored in the retriever over the
      opened text; nothing in either index is text.
    - A chunk row records the derivation version of the tenant key its
      vector and postings were made under (``dv``); an emergency key
      rotation moves rows not at the current one.
      ``list_scoped_chunks`` lists the chunks of named artifacts only.
    - A read opens a chunk under the asker's isolation (tenant and project,
      plus the principal for a principal- or conversation-scoped read),
      which the scope filter already applied; the AAD is rebuilt from the
      labels stored on the row.
    - Only the platform creates indexes:
      ``provision_tenant`` and platform boot call
      ``ensure_tenant_artifact_indexes``. A tenant or blank worker (a seat)
      that finds the index missing raises ``SearchIndexNotProvisioned``,
      defined in ``motet.core.distributed.search_errors`` and shared with
      memory vectors.
    - ``ensure_index`` only creates a missing index; it never changes an
      existing one. ``create_index_args`` is the current schema, which the
      stored-data migrations compare a live index with and rebuild it from.
    - ``drop_artifact_chunks`` is what an artifact store's delete calls: a
      deleted artifact takes its chunks with it.
    - Chunk rows are written and deleted on a plain pipeline
      (``row_pipeline``), never MULTI/EXEC: Valkey Search holds a change made
      inside MULTI until the next search of the index, and that queue can
      abort a later save or wedge Valkey during a fork. The row is the last
      command of its round trip (its expiry a call of its own), after its
      postings, so a write cut short leaves a posting with no row, which a
      read prunes.
"""

from __future__ import annotations

import json
import math
from typing import Any, Dict, Iterable, Optional, Sequence, cast, get_args

import structlog
from pydantic import TypeAdapter

from ..artifacts.preparation import (
    ArtifactIndexState,
    ArtifactModality,
    ArtifactPrepState,
    ChunkCoordinate,
    ChunkKind,
    PreparedArtifactChunk,
    TextCoord,
)
from .types import ArtifactChunkSearchResult, ArtifactRetrievalScope, IndexedFile
from ..distributed.search_errors import SearchIndexNotProvisioned
from ..distributed.tenant_keys import tenant_key
from ..security.encrypted_payload_store import SEALED_ROW_FIELDS, IsolationContext, SyncEncryptedPayloadStore
from ..security.encryption_contexts import EncryptionContext
from motet.core.retrieval.vector_transform import (
    SURFACE_CHUNK as SURFACE_CHUNK_VECTORS,
    DV_FIELD,
    VECTOR_TRANSFORM_VERSION,
    VT_FIELD,
    VectorTransform,
    transform_for,
)
from motet.core.retrieval.term_index import SURFACE_CHUNK, TermIndex
from ..security.record_errors import unreadable_record
from ..distributed.valkey_search import (
    ValkeySearchClient,
    creates_indexes as _creates_indexes,
    escape_tag_value as _escape_tag_query_value,
    float32_bytes,
    hash_index_create_args,
    knn_search_args,
    parse_search_rows,
    row_pipeline,
)
from motet.core.utils.redis_decode import decode_bytes

logger = structlog.get_logger(__name__)

# The fields sealed in a chunk's envelope: the artifact's content.
SEALED_FIELDS = ("content_text", "structured_payload")

# A chunk row's ``shared`` TAG: its file is shared with its project (``project_share`` on the source).
SHARED = "1"
NOT_SHARED = "0"
# The most chunk rows one source artifact's share mark is rewritten for.
_MAX_CHUNKS_PER_SOURCE = 10000

# The fields a chunk search returns, the distance last.
_SEARCH_RETURN_FIELDS = (
    "source_artifact_id",
    "derived_artifact_id",
    "chunk_index",
    "chunk_kind",
    "_envelope",
    "content_hash",
    "coordinates",
    "byte_range_start",
    "byte_range_end",
    "page_number",
    "content_type",
    "artifact_tags",
    "filename",
    "modality",
    "confidence",
    "prep_strategy_id",
    "prep_strategy_version",
    "prep_state",
    "index_state",
    "chunk_cache_key",
    "tenant_id",
    "principal_id",
    "project_id",
    "role",
    "shared",
    "conversation_id",
    "created_at",
    "expires_at",
    "vector_distance",
)


_COORDINATE_ADAPTER = TypeAdapter(ChunkCoordinate)
_VALID_ARTIFACT_MODALITIES = set(get_args(ArtifactModality))
_VALID_ARTIFACT_PREP_STATES = set(get_args(ArtifactPrepState))
_VALID_ARTIFACT_INDEX_STATES = set(get_args(ArtifactIndexState))
_VALID_CHUNK_KINDS = set(get_args(ChunkKind))



def _normalize_tags(values: Optional[list[str]]) -> list[str]:
    """Return stable non-empty tag strings for indexing and filtering."""

    return list(dict.fromkeys(str(value).strip() for value in values or [] if str(value).strip()))


def _encode_tags(values: Optional[list[str]]) -> str:
    """Encode tags for Redis HASH storage and RediSearch TAG indexing."""

    return ",".join(_normalize_tags(values))


def _decode_tags(value: Any) -> list[str]:
    """Decode comma-separated artifact tags from HASH/Search fields."""

    raw = str(decode_bytes(value) or "")
    return _normalize_tags([part for part in raw.split(",")])


def _decode_chunk_kind(value: Any) -> ChunkKind:
    """Decode and validate a stored chunk kind literal from Redis fields."""

    raw = str(decode_bytes(value) or "text").strip()
    if raw in _VALID_CHUNK_KINDS:
        return cast(ChunkKind, raw)
    logger.warning("artifact_rag_invalid_chunk_kind", chunk_kind=raw)
    return "text"


def _decode_modality(value: Any) -> ArtifactModality:
    """Decode and validate a stored artifact modality literal from Redis fields."""

    raw = str(decode_bytes(value) or "text").strip()
    if raw in _VALID_ARTIFACT_MODALITIES:
        return cast(ArtifactModality, raw)
    logger.warning("artifact_rag_invalid_modality", modality=raw)
    return "text"


def _decode_prep_state(value: Any) -> ArtifactPrepState:
    """Decode and validate a stored artifact preparation state literal."""

    raw = str(decode_bytes(value) or "prep_complete").strip()
    if raw in _VALID_ARTIFACT_PREP_STATES:
        return cast(ArtifactPrepState, raw)
    logger.warning("artifact_rag_invalid_prep_state", prep_state=raw)
    return "prep_complete"


def _decode_index_state(value: Any) -> ArtifactIndexState:
    """Decode and validate a stored artifact index state literal."""

    raw = str(decode_bytes(value) or "index_complete").strip()
    if raw in _VALID_ARTIFACT_INDEX_STATES:
        return cast(ArtifactIndexState, raw)
    logger.warning("artifact_rag_invalid_index_state", index_state=raw)
    return "index_complete"


def _decode_json(value: Any, default: Any) -> Any:
    raw = decode_bytes(value)
    if raw in (None, ""):
        return default
    if isinstance(raw, (dict, list)):
        return raw
    try:
        return json.loads(str(raw))
    except Exception:
        return default


def _decode_coordinates(doc: dict[str, Any]) -> ChunkCoordinate:
    raw = _decode_json(doc.get("coordinates"), {})
    if isinstance(raw, dict) and raw.get("kind"):
        try:
            return cast(ChunkCoordinate, _COORDINATE_ADAPTER.validate_python(raw))
        except Exception:
            pass
    return TextCoord(
        byte_start=int(float(doc.get("byte_range_start") or 0)),
        byte_end=int(float(doc.get("byte_range_end") or 0)),
        page_number=(
            int(float(doc["page_number"]))
            if str(doc.get("page_number") or "").strip() not in ("", "0")
            else None
        ),
    )


class ArtifactChunkRepository:
    """Valkey Search repository for artifact chunk vectors."""

    def __init__(
        self,
        *,
        redis_client: Any = None,
        redis_client_id: str = "artifact_rag_valkey",
        embedding_dim: Optional[int] = None,
        encryption_service: Any = None,
    ) -> None:
        self._redis_client_id = redis_client_id
        if embedding_dim is None:
            from motet.core.tenancy.search_indexes import model_dimension

            embedding_dim = model_dimension()  # the stack model's dimension
        self._dim = int(embedding_dim)
        self._encryption_service = encryption_service
        self._sealed_store: Optional[SyncEncryptedPayloadStore] = None
        self._term_indexes: dict[tuple[str, str], TermIndex] = {}
        if redis_client is not None:
            self._redis = redis_client
        else:
            from ..distributed.redis_manager import get_redis_manager

            self._redis = get_redis_manager().get_sync_binary_client(redis_client_id)

    @property
    def _client(self) -> Any:
        """The portal-aware facade of the repository's client: every call looks synchronous, on a seat (where a
        command runs on a portal and the shared client is async) and off it alike. The term index's reads and
        the row pipelines go through it, never through a raw client an op was handed."""
        facade = getattr(self, "_portal_client", None)
        if facade is None:
            from motet.core.distributed.redis_manager import get_portal_redis_client

            facade = get_portal_redis_client(self._redis_client_id, binary=True, sync_client=self._redis)
            self._portal_client = facade
        return facade

    def _portal_execute(self, *command: Any) -> Any:
        return self._search_client().execute(*command)

    def _search_client(self) -> ValkeySearchClient:
        return ValkeySearchClient(self._redis, client_id=self._redis_client_id, binary=True)

    def _payload_store(self) -> SyncEncryptedPayloadStore:
        """The envelope logic that seals and opens a chunk's content (no I/O of its own)."""
        if self._sealed_store is None:
            self._sealed_store = SyncEncryptedPayloadStore(
                service_name="artifact_rag", redis_client=self._redis, encryption_service=self._encryption_service,
            )
        return self._sealed_store

    def term_index(self, tenant_id: str, project_id: str) -> TermIndex:
        """The project's sealed term index for chunks (its key derived once per tenant and project)."""
        found = self._term_indexes.get((tenant_id, project_id))
        if found is None:
            found = TermIndex.for_tenant(tenant_id, project_id=project_id, surface=SURFACE_CHUNK,
                                         encryption_service=self._encryption_service)
            self._term_indexes[(tenant_id, project_id)] = found
        return found

    def doc_id(self, tenant_id: str, key: str) -> str:
        """The chunk's id in the term index: its key without the tenant's chunk prefix."""
        return key[len(self.key_prefix(tenant_id)):] if key.startswith(self.key_prefix(tenant_id)) else key

    @staticmethod
    def indexed_text(filename: Optional[str], content_text: Optional[str]) -> str:
        """What the term index sees of a chunk: its file name and its text."""
        return f"{filename or ''}\n{content_text or ''}"

    @staticmethod
    def read_isolation(
        *, scope: ArtifactRetrievalScope, tenant_id: str, project_id: str, principal_id: Optional[str],
    ) -> IsolationContext:
        """The isolation a read opens chunks under: the scope filter's own fields."""
        own = scope in (ArtifactRetrievalScope.CONVERSATION, ArtifactRetrievalScope.PRINCIPAL)
        return IsolationContext(
            tenant_id=tenant_id, project_id=project_id or None, principal_id=(principal_id or None) if own else None,
        )

    @staticmethod
    def row_isolation(isolation: IsolationContext, row: Dict[str, Any]) -> IsolationContext:
        """The isolation one row opens under: another person's row shared with the project opens at tenant and project.

        The scope filter (or ``row_in_scope``) has already admitted the row; the sealed row's AAD names its writer.
        """
        if isolation.principal_id and str(row.get("principal_id") or "") != isolation.principal_id \
                and str(row.get("shared") or "") == SHARED:
            return IsolationContext(tenant_id=isolation.tenant_id, project_id=isolation.project_id, principal_id=None)
        return isolation

    @staticmethod
    def index_name(tenant_id: str) -> str:
        """Return the per-tenant artifact chunk index name."""

        return f"artifact_chunks:{tenant_id}"

    @classmethod
    def key_prefix(cls, tenant_id: str) -> str:
        """Return the per-tenant artifact chunk key prefix (tenant-prefixed)."""

        return tenant_key(tenant_id, f"artifact_chunk:{tenant_id}") + ":"

    @classmethod
    def chunk_key(
        cls,
        *,
        tenant_id: str,
        source_artifact_id: str,
        chunk_index: int,
        prep_strategy_id: str = "text_default",
    ) -> str:
        """Return the deterministic Valkey key for a source artifact chunk."""

        return f"{cls.key_prefix(tenant_id)}{source_artifact_id}:{prep_strategy_id}:{int(chunk_index)}"

    @staticmethod
    def _to_float32_bytes(values: Iterable[float]) -> bytes:
        return float32_bytes(values)

    def transform(self, *, tenant_id: str, project_id: str) -> VectorTransform:
        """The project's keyed transform of chunk vectors (its ``derivation_version`` goes on the row as ``dv``)."""
        return transform_for(self._encryption_service, tenant_id, project_id=project_id or "none",
                             surface=SURFACE_CHUNK_VECTORS, dim=self._dim)

    def stored_vector(self, vector: Sequence[float], *, tenant_id: str, project_id: str) -> list[float]:
        """The form in which a chunk vector is stored and compared: the project's keyed transform of it."""
        return self.transform(tenant_id=tenant_id, project_id=project_id).apply(vector)

    def ensure_index(self, *, tenant_id: str) -> None:
        """Create the tenant-scoped Valkey Search index when it does not exist."""

        if not tenant_id:
            raise ValueError("tenant_id is required to create artifact chunk index")
        index_name = self.index_name(tenant_id)

        try:
            self._portal_execute("FT.INFO", index_name)
            exists = True
        except Exception:
            exists = False

        if exists:
            return

        if not _creates_indexes():
            raise SearchIndexNotProvisioned(
                f"Search index {index_name} does not exist; the platform creates it "
                "(tenant provision or platform boot)"
            )
        self._create_index(tenant_id=tenant_id, index_name=index_name)

    def _create_index(self, *, tenant_id: str, index_name: str) -> None:
        """FT.CREATE the current artifact-chunk schema for one tenant."""

        self._portal_execute(*self.create_index_args(tenant_id=tenant_id, index_name=index_name))

    def create_index_args(self, *, tenant_id: str, index_name: str) -> list[Any]:
        """The FT.CREATE arguments of the current artifact-chunk schema for one tenant.

        The stored-data migrations compare a live index with these to find
        schema drift.
        """

        fields: list[Any] = [
            "source_artifact_id",
            "TAG",
            "derived_artifact_id",
            "TAG",
            "tenant_id",
            "TAG",
            "principal_id",
            "TAG",
            "project_id",
            "TAG",
            "role",
            "TAG",
            "conversation_id",
            "TAG",
            "content_type",
            "TAG",
            "artifact_tags",
            "TAG",
            "chunk_kind",
            "TAG",
            "modality",
            "TAG",
            "prep_strategy_id",
            "TAG",
            "prep_strategy_version",
            "TAG",
            "prep_state",
            "TAG",
            "index_state",
            "TAG",
            "chunk_index",
            "NUMERIC",
            "byte_range_start",
            "NUMERIC",
            "byte_range_end",
            "NUMERIC",
            "page_number",
            "NUMERIC",
            "created_at",
            "NUMERIC",
            "expires_at",
            "NUMERIC",
            "content_hash",
            "TAG",
            "chunk_cache_key",
            "TAG",
            "confidence",
            "NUMERIC",
            "shared",
            "TAG",
        ]
        return hash_index_create_args(index_name, self.key_prefix(tenant_id), fields, dim=self._dim)

    def delete_source_chunks(self, *, tenant_id: str, source_artifact_id: str) -> int:
        """Delete all indexed chunks for a source artifact in one tenant."""

        if not tenant_id or not source_artifact_id:
            return 0
        pattern = f"{self.key_prefix(tenant_id)}{source_artifact_id}:*"
        keys: list[Any] = list(self._scan_keys(pattern=pattern, count=500))
        if not keys:
            return 0

        # Each row's postings (named by its d: set under its project's index), then the rows.
        client = self._client
        projects = [decode_bytes((client.hmget(k, "project_id") or [None])[0]) for k in keys]
        pipe = row_pipeline(client)
        for key, project_id in zip(keys, projects):
            key_str = str(decode_bytes(key))
            if project_id:
                self.term_index(tenant_id, str(project_id)).queue_remove(pipe, self.doc_id(tenant_id, key_str), client)
        pipe.delete(*keys)
        pipe.execute()
        return len(keys)

    def set_source_shared(self, *, tenant_id: str, source_artifact_id: str, shared: bool) -> int:
        """Mark every indexed chunk of a source artifact shared with its project, or not; the number marked.

        One ``HSET`` per row outside MULTI (``row_pipeline``), the rule for indexed rows.
        """
        if not tenant_id or not source_artifact_id:
            return 0
        self.ensure_index(tenant_id=tenant_id)
        reply = self._portal_execute(
            "FT.SEARCH", self.index_name(tenant_id),
            f"@source_artifact_id:{{{_escape_tag_query_value(source_artifact_id)}}}",
            "NOCONTENT", "LIMIT", "0", str(_MAX_CHUNKS_PER_SOURCE),
        )
        keys = [decode_bytes(key) for key in (reply[1:] if isinstance(reply, (list, tuple)) else [])]
        if not keys:
            return 0
        pipe = row_pipeline(self._client)
        for key in keys:
            pipe.hset(key, "shared", SHARED if shared else NOT_SHARED)
        pipe.execute()
        return len(keys)

    def count_source_chunks_by_strategy(self, *, tenant_id: str, source_artifact_id: str) -> dict[str, int]:
        """Count indexed chunks grouped by preparation strategy for one source artifact."""

        counts: dict[str, int] = {}
        if not tenant_id or not source_artifact_id:
            return counts
        pattern = f"{self.key_prefix(tenant_id)}{source_artifact_id}:*"
        for key in self._scan_keys(pattern=pattern, count=500):
            raw = self._client.hgetall(key)
            if not isinstance(raw, dict):
                continue
            doc = {str(decode_bytes(field)): decode_bytes(value) for field, value in raw.items()}
            strategy_id = str(doc.get("prep_strategy_id") or "unknown")
            counts[strategy_id] = counts.get(strategy_id, 0) + 1
        return counts

    def count_chunks_matching_cache_key(
        self,
        *,
        tenant_id: str,
        source_artifact_id: str,
        prep_strategy_id: str,
        chunk_cache_key: str,
    ) -> int:
        """Return how many indexed chunks match source, strategy, and preparation cache key."""

        if not tenant_id or not source_artifact_id or not prep_strategy_id or not chunk_cache_key:
            return 0
        index_name = self.index_name(tenant_id)
        try:
            self._portal_execute("FT.INFO", index_name)
        except Exception:
            return 0
        query = (
            f"(@source_artifact_id:{{{_escape_tag_query_value(source_artifact_id)}}}) "
            f"(@prep_strategy_id:{{{_escape_tag_query_value(prep_strategy_id)}}}) "
            f"(@chunk_cache_key:{{{_escape_tag_query_value(chunk_cache_key)}}})"
        )
        try:
            raw = self._portal_execute("FT.SEARCH", index_name, query, "LIMIT", "0", "0")
        except Exception as e:
            logger.warning(
                "artifact_chunk_cache_key_search_failed",
                error=str(e),
                error_type=type(e).__name__,
            )
            return 0
        if not raw:
            return 0
        try:
            return int(raw[0])
        except (TypeError, ValueError):
            return 0

    def _scan_keys(self, *, pattern: str, count: int = 500) -> list[Any]:
        """Return keys matching a pattern from a synchronous Redis SCAN."""

        cursor = 0
        keys: list[Any] = []
        while True:
            scan_result = cast(tuple[int, list[Any]], self._client.scan(cursor=cursor, match=pattern, count=count))
            cursor, batch = scan_result
            keys.extend(batch or [])
            if int(cursor) == 0:
                break
        return keys

    def upsert_chunks(
        self,
        chunks: list[PreparedArtifactChunk],
        embeddings: list[list[float]],
        *,
        replace_source: bool = True,
    ) -> int:
        """Store chunks and vectors, replacing existing chunks for the source by default."""

        if not chunks:
            return 0
        if len(chunks) != len(embeddings):
            raise ValueError("chunks and embeddings must have the same length")

        tenant_id = chunks[0].tenant_id
        source_artifact_id = chunks[0].source_artifact_id
        self.ensure_index(tenant_id=tenant_id)
        if replace_source:
            self.delete_source_chunks(tenant_id=tenant_id, source_artifact_id=source_artifact_id)

        written = 0
        for chunk, embedding in zip(chunks, embeddings):
            transform = self.transform(tenant_id=chunk.tenant_id, project_id=chunk.project_id)
            key = self.chunk_key(
                tenant_id=chunk.tenant_id,
                source_artifact_id=chunk.source_artifact_id,
                chunk_index=chunk.chunk_index,
                prep_strategy_id=chunk.prep_strategy_id,
            )
            mapping: dict[str, Any] = {
                "source_artifact_id": chunk.source_artifact_id,
                "derived_artifact_id": chunk.derived_artifact_id or "",
                "tenant_id": chunk.tenant_id,
                "principal_id": chunk.principal_id,
                "project_id": chunk.project_id,
                "role": chunk.role or "user",
                "shared": SHARED if chunk.shared else NOT_SHARED,
                "conversation_id": chunk.conversation_id,
                "content_type": chunk.content_type,
                "artifact_tags": _encode_tags(chunk.artifact_tags),
                "filename": chunk.filename or "",
                "chunk_kind": chunk.chunk_kind,
                "coordinates": json.dumps(chunk.coordinates.model_dump(mode="json"), sort_keys=True, default=str),
                "modality": chunk.modality,
                "confidence": float(chunk.confidence),
                "prep_strategy_id": chunk.prep_strategy_id,
                "prep_strategy_version": chunk.prep_strategy_version,
                "prep_state": chunk.prep_state,
                "index_state": "index_complete",
                "chunk_cache_key": chunk.chunk_cache_key,
                "chunk_index": int(chunk.chunk_index),
                "byte_range_start": int(getattr(chunk.coordinates, "byte_start", 0) or 0),
                "byte_range_end": int(getattr(chunk.coordinates, "byte_end", 0) or 0),
                "page_number": int(
                    getattr(chunk.coordinates, "page_number", None)
                    or getattr(chunk.coordinates, "page", None)
                    or 0
                ),
                "created_at": float(chunk.created_at),
                "expires_at": float(chunk.expires_at or 0),
                "content_hash": chunk.content_hash,
                "embedding": self._to_float32_bytes(transform.apply(embedding)),
                VT_FIELD: str(VECTOR_TRANSFORM_VERSION),
                DV_FIELD: str(transform.derivation_version),
            }
            mapping.update(self.seal_content(
                key=key, content_text=chunk.content_text, structured_payload=chunk.structured_payload,
                tenant_id=chunk.tenant_id, project_id=chunk.project_id, principal_id=chunk.principal_id,
            ))
            index = self.term_index(chunk.tenant_id, chunk.project_id)
            text = self.indexed_text(chunk.filename, chunk.content_text)

            # The postings then the row in one round trip, the row last (``row_pipeline``); then its expiry.
            expires = int(chunk.expires_at) if chunk.expires_at else None
            pipe = row_pipeline(self._client)
            index.queue_add(pipe, self.doc_id(index.tenant_id, key), text, expires_at=expires)
            pipe.hset(key, mapping=mapping)
            pipe.execute()
            if expires:
                self._client.expireat(key, expires)
            written += 1
        return written

    def seal_content(
        self,
        *,
        key: str,
        content_text: str,
        structured_payload: Optional[dict[str, Any]],
        tenant_id: str,
        project_id: str,
        principal_id: str,
    ) -> Dict[str, str]:
        """The hash fields that seal a chunk's content at ``key``: ``_envelope`` and the labels its AAD binds."""
        return self._payload_store().seal_json(
            key=key,
            payload={"content_text": content_text, "structured_payload": structured_payload or None},
            isolation=IsolationContext(tenant_id=tenant_id, project_id=project_id or None, principal_id=principal_id or None),
            context=EncryptionContext.ARTIFACT_CHUNK.value,
        )

    def open_content(self, *, key: str, row: Dict[str, Any], isolation: IsolationContext) -> Dict[str, Any]:
        """The sealed content of the chunk hash ``row`` at ``key``: ``content_text`` and ``structured_payload``.

        Raises ``RecordUnreadable`` for a row that is there and does not
        open (a missing envelope included): a chunk is never silently empty.
        """
        sealed = {name: row[name] for name in SEALED_ROW_FIELDS if name in row}
        opened = self._payload_store().decrypt_json(
            key=key, data=sealed, isolation=isolation, context=EncryptionContext.ARTIFACT_CHUNK.value,
        )
        if not isinstance(opened, dict):
            raise unreadable_record("artifact_chunk", key, str(row.get("tenant_id") or ""),
                                    ValueError("sealed chunk content is not an object"))
        return opened

    def _required_filter(
        self,
        *,
        scope: ArtifactRetrievalScope,
        tenant_id: str,
        project_id: str,
        principal_id: Optional[str],
        role: Optional[str],
        conversation_id: Optional[str],
        artifact_ids: Optional[list[str]] = None,
        artifact_tags: Optional[list[str]] = None,
    ) -> str:
        if not tenant_id or not project_id:
            raise ValueError("tenant_id and project_id are required for artifact RAG retrieval")
        if not role:
            raise ValueError("role is required for artifact RAG retrieval")
        if scope in (ArtifactRetrievalScope.CONVERSATION, ArtifactRetrievalScope.PRINCIPAL) and not principal_id:
            raise ValueError("principal_id is required for artifact RAG retrieval")
        if scope is ArtifactRetrievalScope.CONVERSATION and not conversation_id:
            raise ValueError("conversation_id is required for conversation-scoped artifact RAG retrieval")

        filters = [
            ("tenant_id", tenant_id),
            ("project_id", project_id),
            ("role", role),
        ]
        if principal_id and scope is ArtifactRetrievalScope.CONVERSATION:
            filters.append(("principal_id", principal_id))
        if conversation_id and scope is ArtifactRetrievalScope.CONVERSATION:
            filters.append(("conversation_id", conversation_id))

        parts = [f"@{field}:{{{_escape_tag_query_value(str(value))}}}" for field, value in filters]
        if principal_id and scope is ArtifactRetrievalScope.PRINCIPAL:
            # The person's own files, and every file shared with the project.
            parts.append(f"(@principal_id:{{{_escape_tag_query_value(str(principal_id))}}} | @shared:{{{SHARED}}})")
        if artifact_ids:
            escaped_ids = "|".join(_escape_tag_query_value(str(value)) for value in artifact_ids if str(value).strip())
            if escaped_ids:
                parts.append(f"@source_artifact_id:{{{escaped_ids}}}")
        for tag in _normalize_tags(artifact_tags):
            parts.append(f"@artifact_tags:{{{_escape_tag_query_value(tag)}}}")
        return " ".join(parts)

    def build_search_command(
        self,
        *,
        query_embedding: list[float],
        tenant_id: str,
        project_id: str,
        principal_id: Optional[str],
        role: Optional[str],
        conversation_id: Optional[str],
        scope: ArtifactRetrievalScope = ArtifactRetrievalScope.CONVERSATION,
        artifact_ids: Optional[list[str]] = None,
        artifact_tags: Optional[list[str]] = None,
        top_k: int = 5,
    ) -> list[Any]:
        """Build an FT.SEARCH command for scoped artifact chunk KNN retrieval."""

        filter_query = self._required_filter(
            scope=scope,
            tenant_id=tenant_id,
            project_id=project_id,
            principal_id=principal_id,
            role=role,
            conversation_id=conversation_id,
            artifact_ids=artifact_ids,
            artifact_tags=artifact_tags,
        )
        return knn_search_args(
            self.index_name(tenant_id),
            vec_bytes=self._to_float32_bytes(
                self.stored_vector(query_embedding, tenant_id=tenant_id, project_id=project_id)),
            k=top_k,
            filter_expr=filter_query,
            return_fields=_SEARCH_RETURN_FIELDS,
        )

    def search(
        self,
        *,
        query_embedding: list[float],
        tenant_id: str,
        project_id: str,
        principal_id: Optional[str],
        role: Optional[str],
        conversation_id: Optional[str],
        scope: ArtifactRetrievalScope = ArtifactRetrievalScope.CONVERSATION,
        artifact_ids: Optional[list[str]] = None,
        artifact_tags: Optional[list[str]] = None,
        top_k: int = 5,
    ) -> list[ArtifactChunkSearchResult]:
        """Search artifact chunks with mandatory scope filters."""

        self.ensure_index(tenant_id=tenant_id)
        command = self.build_search_command(
            query_embedding=query_embedding,
            tenant_id=tenant_id,
            project_id=project_id,
            principal_id=principal_id,
            role=role,
            conversation_id=conversation_id,
            scope=scope,
            artifact_ids=artifact_ids,
            artifact_tags=artifact_tags,
            top_k=top_k,
        )
        response = self._portal_execute(*command)
        isolation = self.read_isolation(scope=scope, tenant_id=tenant_id, project_id=project_id, principal_id=principal_id)
        return self._parse_search_response(response, isolation=isolation)

    def indexed_files(
        self, *, tenant_id: str, project_id: str, principal_id: str, role: str = "user", limit: int = 200,
    ) -> list[IndexedFile]:
        """The files a person can use in the project that have chunks (their own and the project's shared files),
        newest first: one FT.AGGREGATE, nothing opened.

        Grouped by source artifact over the index's clear fields: the file's conversation, content type, owner,
        share mark, last page and creation time. Names are not in the index (they are sealed), so a caller that shows files
        opens the metadata of the few it shows.
        """
        self.ensure_index(tenant_id=tenant_id)
        query = self._required_filter(
            scope=ArtifactRetrievalScope.PRINCIPAL, tenant_id=tenant_id, project_id=project_id,
            principal_id=principal_id, role=role, conversation_id=None,
        )
        reply = self._portal_execute(
            "FT.AGGREGATE", self.index_name(tenant_id), query,
            "LOAD", "7", "@source_artifact_id", "@conversation_id", "@content_type", "@principal_id", "@shared",
            "@page_number", "@created_at",
            "GROUPBY", "5", "@source_artifact_id", "@conversation_id", "@content_type", "@principal_id", "@shared",
            "REDUCE", "MAX", "1", "@page_number", "AS", "pages",
            "REDUCE", "MAX", "1", "@created_at", "AS", "created_at",
            "SORTBY", "2", "@created_at", "DESC",
            "LIMIT", "0", str(max(1, int(limit))),
        )
        files: list[IndexedFile] = []
        for row in reply[1:] if isinstance(reply, (list, tuple)) else []:
            fields = {str(decode_bytes(row[i])): decode_bytes(row[i + 1]) for i in range(0, len(row) - 1, 2)}
            source_id = str(fields.get("source_artifact_id") or "")
            if not source_id:
                continue
            files.append(IndexedFile(
                source_artifact_id=source_id,
                conversation_id=str(fields.get("conversation_id") or ""),
                content_type=str(fields.get("content_type") or ""),
                principal_id=str(fields.get("principal_id") or ""),
                shared=str(fields.get("shared") or "") == SHARED,
                pages=int(float(fields.get("pages") or 0)),
                created_at=float(fields.get("created_at") or 0.0),
            ))
        return files

    def _parse_search_response(self, response: Any, *, isolation: IsolationContext) -> list[ArtifactChunkSearchResult]:
        results: list[ArtifactChunkSearchResult] = []
        for row in parse_search_rows(response):
            doc: dict[str, Any] = {name: decode_bytes(value) for name, value in row.items()}
            # The reply carries no key: the chunk's key is a function of its fields, as it was written.
            key = self.chunk_key(
                tenant_id=str(doc.get("tenant_id") or ""), source_artifact_id=str(doc.get("source_artifact_id") or ""),
                chunk_index=int(float(doc.get("chunk_index") or 0)),
                prep_strategy_id=str(doc.get("prep_strategy_id") or "text_default"),
            )
            distance = float(doc.get("vector_distance") or 0.0)
            similarity = max(0.0, min(1.0, 1.0 - distance)) if math.isfinite(distance) else 0.0
            result = self._result_from_row(doc, key=key, isolation=isolation, distance=distance, similarity=similarity)
            if result is not None:
                results.append(result)
        return results

    def _parse_hash_mapping(
        self, mapping: Any, *, key: str, isolation: IsolationContext,
    ) -> Optional[ArtifactChunkSearchResult]:
        if not isinstance(mapping, dict) or not mapping:
            return None
        doc = {str(decode_bytes(field)): decode_bytes(value) for field, value in mapping.items()
               if decode_bytes(field) != "embedding"}
        return self._result_from_row(
            doc, key=key, isolation=isolation,
            distance=float(doc.get("vector_distance") or 1.0), similarity=float(doc.get("similarity") or 0.0),
        )

    def _result_from_row(
        self, doc: dict[str, Any], *, key: str, isolation: IsolationContext, distance: float, similarity: float,
    ) -> Optional[ArtifactChunkSearchResult]:
        """One chunk from its decoded hash fields: the content opened first (its failure propagates), then the model.

        A row whose other fields do not fit the model is logged and skipped.
        """
        content = self.open_content(key=key, row=doc, isolation=self.row_isolation(isolation, doc))
        try:
            return ArtifactChunkSearchResult(
                source_artifact_id=str(doc.get("source_artifact_id") or ""),
                derived_artifact_id=str(doc.get("derived_artifact_id") or "") or None,
                chunk_index=int(float(doc.get("chunk_index") or 0)),
                chunk_kind=_decode_chunk_kind(doc.get("chunk_kind")),
                content_text=str(content.get("content_text") or ""),
                structured_payload=content.get("structured_payload") or None,
                content_hash=str(doc.get("content_hash") or ""),
                coordinates=_decode_coordinates(doc),
                content_type=str(doc.get("content_type") or "text/plain"),
                artifact_tags=_decode_tags(doc.get("artifact_tags")),
                filename=str(doc.get("filename") or "") or None,
                modality=_decode_modality(doc.get("modality")),
                confidence=float(doc.get("confidence") or 1.0),
                prep_strategy_id=str(doc.get("prep_strategy_id") or "text_default"),
                prep_strategy_version=str(doc.get("prep_strategy_version") or "1.0.0"),
                prep_state=_decode_prep_state(doc.get("prep_state")),
                index_state=_decode_index_state(doc.get("index_state")),
                chunk_cache_key=str(doc.get("chunk_cache_key") or ""),
                tenant_id=str(doc.get("tenant_id") or ""),
                principal_id=str(doc.get("principal_id") or ""),
                project_id=str(doc.get("project_id") or ""),
                role=str(doc.get("role") or "user"),
                shared=str(doc.get("shared") or "") == SHARED,
                conversation_id=str(doc.get("conversation_id") or ""),
                created_at=float(doc.get("created_at") or 0),
                expires_at=float(doc["expires_at"]) if str(doc.get("expires_at") or "").strip() else None,
                vector_distance=distance,
                similarity=similarity,
            )
        except Exception as e:
            logger.warning("artifact_rag_chunk_row_parse_failed", key=key, error=str(e), error_type=type(e).__name__)
            return None

    @staticmethod
    def row_in_scope(
        labels: dict[str, str], *, tenant_id: str, project_id: str, principal_id: Optional[str], role: Optional[str],
        conversation_id: Optional[str], scope: ArtifactRetrievalScope, required_tags: set[str],
    ) -> bool:
        """The scope filter on a row's clear labels, before the row is opened."""
        if labels.get("tenant_id") != tenant_id or labels.get("project_id") != project_id or labels.get("role") != role:
            return False
        own = labels.get("principal_id") == str(principal_id or "")
        if scope is ArtifactRetrievalScope.CONVERSATION and not own:
            return False
        if scope is ArtifactRetrievalScope.PRINCIPAL and not (own or labels.get("shared") == SHARED):
            return False
        if scope is ArtifactRetrievalScope.CONVERSATION and labels.get("conversation_id") != str(conversation_id or ""):
            return False
        if required_tags and not required_tags.issubset(set(_decode_tags(labels.get("artifact_tags")))):
            return False
        return True

    @staticmethod
    def _labels(raw: dict[Any, Any]) -> dict[str, str]:
        return {str(decode_bytes(f)): str(decode_bytes(v) or "") for f, v in raw.items() if decode_bytes(f) != "embedding"}

    def lexical_candidates(
        self,
        *,
        query_text: str,
        tenant_id: str,
        project_id: str,
        principal_id: Optional[str],
        role: Optional[str],
        conversation_id: Optional[str],
        scope: ArtifactRetrievalScope = ArtifactRetrievalScope.CONVERSATION,
        artifact_ids: Optional[list[str]] = None,
        artifact_tags: Optional[list[str]] = None,
        limit: int = 20,
    ) -> list[ArtifactChunkSearchResult]:
        """The chunks the sealed term index names for ``query_text``, best BM25 first, opened under the asker's scope.

        A candidate whose row is gone (an expired chunk) is dropped and its
        postings removed. Deterministic: the same question over the same
        project gives the same list.
        """
        self._required_filter(
            scope=scope, tenant_id=tenant_id, project_id=project_id, principal_id=principal_id, role=role,
            conversation_id=conversation_id, artifact_ids=artifact_ids, artifact_tags=artifact_tags,
        )
        limit = max(1, int(limit or 20))
        index = self.term_index(tenant_id, project_id)
        ranked = index.candidates(self._client, query_text, limit=limit * 4)
        if not ranked:
            return []
        prefix = self.key_prefix(tenant_id)
        wanted = [f"{str(a).strip()}:" for a in (artifact_ids or []) if str(a).strip()]
        required_tags = set(_normalize_tags(artifact_tags))
        isolation = self.read_isolation(scope=scope, tenant_id=tenant_id, project_id=project_id, principal_id=principal_id)
        chunks: list[ArtifactChunkSearchResult] = []
        missing: list[str] = []
        for doc_id, _score in ranked:
            if wanted and not any(doc_id.startswith(w) for w in wanted):
                continue
            key = prefix + doc_id
            raw = self._client.hgetall(key)
            if not isinstance(raw, dict) or not raw:
                missing.append(doc_id)
                continue
            if not self.row_in_scope(self._labels(raw), tenant_id=tenant_id, project_id=project_id,
                                     principal_id=principal_id, role=role, conversation_id=conversation_id,
                                     scope=scope, required_tags=required_tags):
                continue
            chunk = self._parse_hash_mapping(raw, key=key, isolation=isolation)
            if chunk is None:
                continue
            chunks.append(chunk)
            if len(chunks) >= limit:
                break
        if missing:
            client = self._client
            pipe = client.pipeline()
            for doc_id in missing:
                index.queue_remove(pipe, doc_id, client)
            pipe.execute()
            logger.info("artifact_chunk_postings_pruned", tenant_id=tenant_id, project_id=project_id, pruned=len(missing))
        return chunks

    def list_scoped_chunks(
        self,
        *,
        tenant_id: str,
        project_id: str,
        principal_id: Optional[str],
        role: Optional[str],
        conversation_id: Optional[str],
        scope: ArtifactRetrievalScope = ArtifactRetrievalScope.CONVERSATION,
        artifact_ids: Optional[list[str]] = None,
        artifact_tags: Optional[list[str]] = None,
        max_candidates: int = 200,
    ) -> list[ArtifactChunkSearchResult]:
        """The chunks of the named artifacts that are in the asker's scope, bounded; never a whole-project scan.

        Position-ordered retrieval over named artifacts reads this; lexical
        retrieval reads ``lexical_candidates``.
        """
        if not [a for a in (artifact_ids or []) if str(a).strip()]:
            raise ValueError("list_scoped_chunks needs artifact_ids; lexical retrieval reads the term index")
        self._required_filter(
            scope=scope,
            tenant_id=tenant_id,
            project_id=project_id,
            principal_id=principal_id,
            role=role,
            conversation_id=conversation_id,
            artifact_ids=artifact_ids,
            artifact_tags=artifact_tags,
        )
        required_tags = set(_normalize_tags(artifact_tags))
        prefix = self.key_prefix(tenant_id)
        patterns = [f"{prefix}{source_id}:*" for source_id in artifact_ids or [] if str(source_id).strip()]
        isolation = self.read_isolation(scope=scope, tenant_id=tenant_id, project_id=project_id, principal_id=principal_id)
        chunks: list[ArtifactChunkSearchResult] = []
        seen_keys: set[str] = set()
        limit = max(1, int(max_candidates or 200))
        for pattern in patterns:
            for key in self._scan_keys(pattern=pattern):
                key_str = str(decode_bytes(key))
                if key_str in seen_keys:
                    continue
                seen_keys.add(key_str)
                raw = self._client.hgetall(key)
                if not isinstance(raw, dict) or not raw:
                    continue
                if not self.row_in_scope(self._labels(raw), tenant_id=tenant_id, project_id=project_id,
                                         principal_id=principal_id, role=role, conversation_id=conversation_id,
                                         scope=scope, required_tags=required_tags):
                    continue
                chunk = self._parse_hash_mapping(raw, key=key_str, isolation=isolation)
                if chunk is None:
                    continue
                chunks.append(chunk)
                if len(chunks) >= limit:
                    return chunks
        return chunks


def drop_artifact_chunks(tenant_id: str, artifact_id: str) -> int:
    """Delete the chunks indexed from ``artifact_id`` (just deleted, or a file from a chat no longer shared); how many.

    A failure here is logged and the delete or unshare stands: the chunks
    then live until their own expiry.
    """
    try:
        return ArtifactChunkRepository().delete_source_chunks(tenant_id=tenant_id, source_artifact_id=artifact_id)
    except Exception as exc:
        logger.warning("artifact_chunks_not_deleted", tenant_id=tenant_id, artifact_id=artifact_id,
                       error=str(exc), error_type=type(exc).__name__, exc_info=True)
        return 0


def ensure_tenant_artifact_indexes(
    tenant_ids: Iterable[str],
    *,
    embedding_dim: Optional[int] = None,
    redis_client: Any = None,
) -> Dict[str, str]:
    """Create each tenant's missing artifact chunk index (platform only); tenant -> outcome."""
    repository = ArtifactChunkRepository(redis_client=redis_client, embedding_dim=embedding_dim)
    outcomes: Dict[str, str] = {}
    for tenant_id in tenant_ids:
        try:
            repository.ensure_index(tenant_id=tenant_id)
            outcomes[tenant_id] = "ready"
        except Exception as e:
            logger.error("artifact_rag_index_ensure_failed", tenant_id=tenant_id, error=str(e), exc_info=True)
            outcomes[tenant_id] = f"failed: {type(e).__name__}"
    return outcomes
