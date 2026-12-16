"""
Motet - Artifact RAG Package

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-23

Description:
    Provides artifact retrieval over PreparedArtifactChunk records.
    The package stores embeddings in a tenant-scoped Valkey Search index and
    formats retrieved chunks for context injection.

Dependencies:
    - motet.core.distributed.redis_manager for Valkey/Redis-family access
    - motet.core.artifacts for source and derived artifact metadata
    - pydantic for structured retrieval and indexing models

Usage:
    from motet.core.rag import ArtifactChunkRepository, ArtifactRagRetriever

    repository = ArtifactChunkRepository()

Notes:
    - Preparation and chunking live in motet.core.artifacts.preparation.
    - Chunk search is fail-closed when required isolation fields are missing.
"""

from __future__ import annotations

from ..distributed.search_errors import SearchIndexNotProvisioned
from .repository import ArtifactChunkRepository, ensure_tenant_artifact_indexes
from .retriever import ArtifactRagRetriever
from .types import ArtifactChunkSearchResult, ArtifactRetrievalScope, IndexedFile

__all__ = [
    "ArtifactChunkRepository",
    "ArtifactChunkSearchResult",
    "ArtifactRagRetriever",
    "ArtifactRetrievalScope",
    "IndexedFile",
    "SearchIndexNotProvisioned",
    "ensure_tenant_artifact_indexes",
]
