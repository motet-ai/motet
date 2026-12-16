"""
Motet - Function Discovery Vector Retriever

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-06

Description:
    The vector half of function discovery's hybrid search:
    ``_ValkeyVectorRetriever`` keeps a Valkey Search HNSW index (``FT.CREATE``
    over HASH keys under the store's key prefix, cosine distance), writes and
    removes document vectors, and answers KNN queries (``FT.SEARCH``) with doc
    ids and distances. Catalog entries are embedded through the injected
    embedding function and questions through the query function (the
    model's query prompt); a retriever built for index creation alone has
    neither and never embeds.

    ``FunctionDiscoveryVectorStore`` owns one per index (the platform's, or a
    tenant's); ``tenant_catalog`` uses it to create a tenant's index at
    provision.

Dependencies:
    - motet.core.distributed.valkey_search: the shared Valkey Search plumbing
      (portal-aware client, float32 vectors, the HNSW ``FT.CREATE`` and KNN
      ``FT.SEARCH`` shapes, the reply parser, ``creates_indexes``)

Usage:
    from motet.core.tools.fd_vector_retriever import _ValkeyVectorRetriever

    retriever = _ValkeyVectorRetriever(
        index_name="function_discovery_acme",
        key_prefix="acme:fd:",
        embedding_fn=embedding_service.embed, query_embedding_fn=embedding_service.embed_query, dim=768,
    )
    hits = retriever.query(query_texts=["send an email"], n_results=20)
    hits["ids"][0], hits["distances"][0]

Notes:
    - With no ``redis_client`` (the store's case) each call resolves the
      client through the Redis manager (``VALKEY_CLIENT_ID``), so a seat's
      new lease after a wake applies. ``tenant_catalog`` passes its own
      client for one provision.
    - A seat never creates an index: when ``FT.INFO`` finds none it raises,
      since the platform creates tenant indexes at provision and on rebuild.
    - The retriever keeps its last question's vector, so the searches one
      ``core.tools_search`` call makes per kind (tools, workflows, skills)
      embed the question once.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

import structlog

from motet.core.distributed.valkey_search import (
    ValkeySearchClient,
    creates_indexes,
    float32_bytes,
    hash_index_create_args,
    knn_search_args,
    parse_search_rows,
    row_distance,
)

logger = structlog.get_logger(__name__)

#: The Redis manager's client id for discovery's Valkey traffic.
VALKEY_CLIENT_ID = "function_discovery_valkey"


class _ValkeyVectorRetriever:
    """Vector retriever backed by Valkey Search (FT.CREATE/FT.SEARCH over HASH keys)."""

    def __init__(
        self,
        *,
        redis_client: Optional[Any] = None,
        index_name: str,
        key_prefix: str,
        embedding_fn: Optional[Any] = None,
        query_embedding_fn: Optional[Any] = None,
        dim: int,
    ) -> None:
        self._redis = redis_client
        self._index_name = index_name
        self._key_prefix = key_prefix
        self._dim = dim
        self._embedding_fn = embedding_fn
        # A question embeds under the model's query prompt; catalog entries embed as documents.
        self._query_embedding_fn = query_embedding_fn
        # The last question and its vector; replaced whole, so a concurrent search never sees half of one.
        self._last_query: Optional[Tuple[str, List[float]]] = None
        self._ensure_index()

    def _portal_execute(self, *command: Any) -> Any:
        return self._search_client().execute(*command)

    def _portal_call(self, op: Any) -> Any:
        """Run one client operation portal-aware (async client on a command portal)."""
        return self._search_client().call(op)

    def _search_client(self) -> ValkeySearchClient:
        # No client of its own resolves one per call through the Redis manager.
        return ValkeySearchClient(self._redis, client_id=VALKEY_CLIENT_ID, binary=False)

    def _ensure_index(self) -> None:
        try:
            self._portal_execute("FT.INFO", self._index_name)
            return
        except Exception:
            pass  # index check best-effort; fall through to create
        if not creates_indexes():
            # A seat never creates a search index; the platform does at
            # tenant provision (materialize_tenant_catalog) and rebuild.
            raise RuntimeError(
                f"Search index {self._index_name} does not exist; the platform creates it at tenant provision"
            )
        self._portal_execute(
            *hash_index_create_args(self._index_name, self._key_prefix, ["doc_id", "TAG"], dim=self._dim)
        )

    @staticmethod
    def _to_float32_bytes(values: List[float]) -> bytes:
        return float32_bytes(values)

    def _build_knn_search_command(self, *, n_results: int, vec_bytes: bytes) -> List[Any]:
        """FT.SEARCH arguments for a KNN query over every document (doc ids and distances)."""
        return knn_search_args(
            self._index_name, vec_bytes=vec_bytes, k=n_results, return_fields=["doc_id", "vector_distance"],
        )

    def add_documents_batch(
        self,
        documents: List[str],
        *,
        doc_ids: List[str],
        mode: str = "unified",
    ) -> None:
        if not documents:
            return
        embeddings = [self._embed_text(document) for document in documents]
        for idx, doc_id in enumerate(doc_ids):
            key = f"{self._key_prefix}{doc_id}"
            vector_bytes = self._to_float32_bytes(embeddings[idx])
            mapping = {
                "doc_id": str(doc_id),
                "content": str(documents[idx]),
                "embedding": vector_bytes,
            }
            self._portal_call(lambda c, k=key, mp=mapping: c.hset(k, mapping=mp))

    def remove_documents_batch(self, doc_ids: List[str]) -> None:
        if not doc_ids:
            return
        keys = [f"{self._key_prefix}{doc_id}" for doc_id in doc_ids]
        self._portal_call(lambda c: c.delete(*keys))

    def clear_all(self) -> None:
        """
        Empty the index and its keyspace, leaving a freshly created empty index.

        The index is dropped *before* the keys are deleted, then recreated. Valkey
        Search applies key deletions to the vector graph asynchronously, so a full
        reindex that deleted every key and immediately rewrote the same keys raced
        its own pending deletions: the rewritten documents were counted in
        num_docs (and reported zero indexing failures) but were never inserted
        into the HNSW graph, making them permanently unreachable by KNN while
        looking healthy. Dropping the index first discards that pending work.
        """
        try:
            self._portal_execute("FT.DROPINDEX", self._index_name)
        except Exception as e:
            # Absent index is the expected case on first run; anything else is
            # still non-fatal because _ensure_index recreates below.
            logger.debug(
                "function_discovery_dropindex_skipped",
                index=self._index_name,
                error=str(e),
            )

        cursor = 0
        keys: List[str] = []
        while True:
            cursor, batch = self._portal_call(
                lambda c, cur=cursor: c.scan(cursor=cur, match=f"{self._key_prefix}*", count=500)
            )
            if batch:
                keys.extend(batch)
            if cursor == 0:
                break
        if keys:
            self._portal_call(lambda c: c.delete(*keys))

        self._ensure_index()

    def query(
        self,
        *,
        query_texts: List[str],
        n_results: int,
        bm25_ratio: float = 0.5,
    ) -> Dict[str, List[List[Any]]]:
        if not query_texts:
            return {"ids": [[]], "distances": [[]]}
        query_vec = self.embed_query(query_texts[0])
        vec_bytes = self._to_float32_bytes(query_vec)
        command_args = self._build_knn_search_command(n_results=n_results, vec_bytes=vec_bytes)
        resp = self._portal_execute(*command_args)

        ids: List[str] = []
        distances: List[float] = []
        for row in parse_search_rows(resp):
            doc_id = row.get("doc_id")
            if isinstance(doc_id, (bytes, bytearray)):
                doc_id = doc_id.decode()
            if not doc_id:
                continue
            ids.append(str(doc_id))
            distances.append(row_distance(row))
        return {"ids": [ids], "distances": [distances]}

    def embed_query(self, text: str) -> List[float]:
        """A question's vector, under the model's query prompt (the last one is kept, so a second half reuses it)."""
        if self._query_embedding_fn is None:
            raise RuntimeError("the discovery retriever was built without a query embedding function; it cannot query")
        last = getattr(self, "_last_query", None)
        if last is not None and last[0] == text:
            return last[1]
        vector = self._as_floats(self._query_embedding_fn(text))
        self._last_query = (text, vector)
        return vector

    def _embed_text(self, text: str) -> List[float]:
        """A catalog entry's vector, through the injected embedding function."""
        if self._embedding_fn is None:
            raise RuntimeError("the discovery retriever was built without an embedding function; it cannot index")
        return self._as_floats(self._embedding_fn(text))

    @staticmethod
    def _as_floats(embedding: Any) -> List[float]:
        embedding_list = embedding.tolist() if hasattr(embedding, "tolist") else list(embedding)
        return [float(value) for value in embedding_list]
