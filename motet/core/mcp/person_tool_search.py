"""
Motet - A person's added MCP tools in the tool search

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-18

Description:
    The organization's tool catalog holds one list per MCP service. A
    person's own server can list a tool that list lacks; the person's view
    keeps it (``motet.core.mcp.user_tool_views``, ``UserToolFilter.added``).
    ``PersonToolPool`` is those tools as a side pool for one search by that
    person: ``FunctionDiscoveryVectorStore.search_functions(side_pool=...)``
    ranks its entries with the catalog's in both halves before the fusion,
    so an added tool ranks where it would if the catalog held it.

    - ``entries``: one catalog-shaped tool entry per added tool, under a
      document id no catalog entry has (``person:tool:{name}``), with the
      tool as the person's server listed it (``definition``).
    - ``distances(query_vector)``: each entry's cosine distance to the
      question. The entries' vectors are stored under the project's keyed
      transform (``mcp.person_tool_vectors``); the question's vector goes
      through the same transform, and cosine between two transformed
      vectors is the model's, so the distances compare with the catalog's.
      An entry with no usable vector (none was made, or it was made by
      another embedding model) has no distance: the keyword half alone
      finds it.
    - ``described(registry)``: each added tool as a search answer, in the
      shape of a registered tool's description, its parameters extracted
      as the schema export extracts an MCP tool's.

    ``person_tool_pool`` builds the pool from a command's context. There is
    none for a context with no person, for a person with no added tools and
    when the person's views cannot be read.

Dependencies:
    - motet.core.mcp.user_tool_views: the person's cached views (added tools)
    - motet.core.mcp.person_tool_vectors: stored vectors, the embedded text and its hash
    - motet.core.tools.schema_exporter: parameter extraction for an MCP schema
    - motet.core.tools.fd_indexing: the catalog's description clip

Usage:
    from motet.core.mcp.person_tool_search import person_tool_pool

    pool = person_tool_pool(motet, store)            # None when the caller has no added tools
    hits = store.search_functions(query="...", search_types=["tool"], side_pool=pool)
    by_name = pool.described(registry) if pool else {}

Notes:
    - A pool is one person's in one project and is built per search from
      the cached view (``user_tool_views.CACHE_SECONDS``); its vectors are
      read once, at the first ``distances``.
    - Nothing here is written to the catalog or the registry, so no other
      person's search can return these tools.
"""

from __future__ import annotations

import math
from typing import Any, Dict, List, Optional, Sequence, Tuple

import structlog

logger = structlog.get_logger(__name__)

#: Prefix of a side entry's document id; no catalog document id starts with it.
DOC_PREFIX = "person:tool:"


class PersonToolPool:
    """One person's added MCP tools in one project, as a side pool for the tool search."""

    def __init__(self, tenant_id: str, project_id: Optional[str],
                 tools: Dict[str, Tuple[str, Dict[str, Any], str]], *, encryption_service: Any = None,
                 redis_client: Any = None) -> None:
        """``tools``: ``{canonical name: (service id, the tool as its server listed it, vector hash or "")}``."""
        from motet.core.mcp.person_tool_vectors import added_tool_keywords
        from motet.core.tools.fd_indexing import FunctionDiscoveryIndexingMixin

        self.tenant_id = tenant_id
        self.project_id = project_id
        self._encryption_service = encryption_service
        self._redis_client = redis_client
        self._hashes: Dict[str, str] = {}
        self._vectors: Optional[Dict[str, List[float]]] = None
        self.entries: Dict[str, Dict[str, Any]] = {}
        for name, (service_id, tool, digest) in tools.items():
            doc_id = f"{DOC_PREFIX}{name}"
            self.entries[doc_id] = {
                "type": "tool",
                "tool_name": name,
                "category": "mcp",
                "is_mcp": True,
                "mcp_service_id": service_id,
                "mcp_tool_name": str(tool.get("name") or ""),
                "description": FunctionDiscoveryIndexingMixin._clip_entry_description(tool.get("description")),
                "keywords": added_tool_keywords(service_id, tool),
                "per_person": True,
                "definition": dict(tool),
            }
            if digest:
                self._hashes[doc_id] = digest

    def _stored_vectors(self, dim: int) -> Dict[str, List[float]]:
        if self._vectors is None:
            from motet.core.mcp.person_tool_vectors import load_vectors

            by_hash = load_vectors(self.tenant_id, self.project_id, self._hashes.values(), dim=dim,
                                   redis_client=self._redis_client, encryption_service=self._encryption_service)
            self._vectors = {doc_id: by_hash[digest] for doc_id, digest in self._hashes.items() if digest in by_hash}
        return self._vectors

    def distances(self, query_vector: Sequence[float]) -> Dict[str, float]:
        """Each entry's cosine distance to the question (``1 - cosine``, what the catalog's KNN returns).

        ``query_vector`` is the embedding model's vector of the question; an
        entry with no stored vector is left out.
        """
        from motet.core.mcp.person_tool_vectors import transformed_query

        if not self._hashes:
            return {}
        query = [float(v) for v in query_vector]
        vectors = self._stored_vectors(len(query))
        if not vectors:
            return {}
        asked = transformed_query(query, tenant_id=self.tenant_id, project_id=self.project_id,
                                  encryption_service=self._encryption_service)
        asked_norm = math.sqrt(sum(v * v for v in asked))
        if asked_norm == 0.0:
            return {}
        out: Dict[str, float] = {}
        for doc_id, vector in vectors.items():
            norm = math.sqrt(sum(v * v for v in vector))
            if norm == 0.0:
                continue
            out[doc_id] = 1.0 - sum(a * b for a, b in zip(asked, vector)) / (asked_norm * norm)
        return out

    def described(self, registry: Any) -> Dict[str, Dict[str, Any]]:
        """Each added tool as a search answer, by canonical name: its own description and parameters."""
        from motet.core.tools.schema_exporter import ToolSchemaExporter
        from motet.core.workers.mcp_watcher import _infer_mcp_tool_capabilities

        exporter = ToolSchemaExporter(registry)
        out: Dict[str, Dict[str, Any]] = {}
        for entry in self.entries.values():
            tool = entry["definition"]
            description = str(tool.get("description") or "")
            _keywords, data_types = _infer_mcp_tool_capabilities(
                entry["mcp_service_id"], entry["mcp_tool_name"], description)
            out[entry["tool_name"]] = {
                "name": entry["tool_name"],
                "description": description,
                "category": entry["category"],
                "triggers": [],
                "priority": 10,
                "schema": exporter._extract_json_schema({"inputSchema": tool.get("inputSchema") or {}}),
                "data_types": list(data_types),
                "keywords": list(entry["keywords"]),
                "expose_to_agents": True,
                "per_person": True,
            }
        return out


def person_tool_pool(motet: Any, store: Any = None, *, encryption_service: Any = None) -> Optional[PersonToolPool]:
    """The side pool of the context's person in its project; None when there is nothing to add.

    ``store`` is the discovery store the search runs on: an added tool's
    vector is used only when its hash is the hash of the tool's text under
    the store's embedding model and dimension, so a vector another model
    made is never compared with this model's question.
    """
    from motet.core.mcp.user_tool_views import user_tool_filter_from_context

    if motet is None:
        return None
    flt = user_tool_filter_from_context(motet)
    if flt.unavailable or not flt.added:
        return None
    tenant_id = str(getattr(motet, "tenant_id", None) or "")
    model = str(getattr(store, "embedding_model", "") or "")
    dim = int(getattr(store, "_embedding_dim", 0) or 0)
    tools: Dict[str, Tuple[str, Dict[str, Any], str]] = {}
    for service_id, by_tool in flt.added.items():
        for tool_name, (tool, digest) in by_tool.items():
            tools[f"mcp.{service_id}.{tool_name}"] = (service_id, tool, _usable_hash(service_id, tool, digest, model, dim))
    if not tools:
        return None
    return PersonToolPool(tenant_id, getattr(motet, "project_id", None), tools, encryption_service=encryption_service)


def _usable_hash(service_id: str, tool: Dict[str, Any], digest: str, model: str, dim: int) -> str:
    """``digest`` when it is the hash of this tool's text under ``model`` and ``dim``, else ``""``."""
    if not digest or not model or dim <= 0:
        return ""
    from motet.core.mcp.person_tool_vectors import added_tool_text, content_hash

    return digest if digest == content_hash(added_tool_text(service_id, tool), model=model, dim=dim) else ""


__all__ = ["DOC_PREFIX", "PersonToolPool", "person_tool_pool"]
