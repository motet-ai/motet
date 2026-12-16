"""
Motet - Artifact RAG: which artifact is indexed, and from which text

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-12

Description:
    The rules that map an artifact to what ``core.prepare_artifact_index``
    indexes. An upload or tool artifact is a source; its current derived
    text (its newest ``derived_text`` artifact)
    is what is usually chunked. A derived-text artifact maps to its source
    and itself. Indexing is on for an artifact unless its metadata turns it
    off. The reindex API and the platform's reindex after a lost index both
    ask these functions, so they pick the same text.

Dependencies:
    - motet.core.artifacts.types: ArtifactKind and ArtifactMetadata
    - motet.core.artifacts.protocol: the store the derived text is listed from

Usage:
    from motet.core.rag.sources import indexing_enabled, resolve_source_and_derived

    source_id, derived_id, role = resolve_source_and_derived(
        store, meta, tenant_id="acme", principal_id="u1", project_id="default")

Notes:
    - ``role`` is ``source``, ``derived_text`` or ``unsupported`` (an
      artifact kind that is never indexed, or derived text with no source).
"""

from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional, Tuple

from motet.core.artifacts.protocol import ArtifactStoreProtocol
from motet.core.artifacts.types import ArtifactKind, ArtifactMetadata

Role = Literal["source", "derived_text", "unsupported"]

_INDEXING_KEYS = ("artifact_indexing_enabled", "indexing_enabled", "artifact_rag_enabled", "rag_eligible")
SOURCE_KINDS = (ArtifactKind.USER_UPLOAD, ArtifactKind.TOOL_ARTIFACT)


def indexing_enabled(metadata: Optional[Dict[str, Any]]) -> bool:
    """Whether an artifact's metadata allows chunk indexing; on unless a key turns it off."""
    md = metadata or {}
    for key in _INDEXING_KEYS:
        if key in md:
            return bool(md.get(key))
    return True


def select_current_derived_text(rows: List[ArtifactMetadata]) -> Optional[ArtifactMetadata]:
    """The current derived text among ``rows``: the newest."""
    candidates = [row for row in rows if row.kind == ArtifactKind.DERIVED_TEXT]
    if not candidates:
        return None
    return sorted(candidates, key=lambda row: (float(row.created_at or 0.0), row.id), reverse=True)[0]


def resolve_source_and_derived(
    store: ArtifactStoreProtocol,
    meta: ArtifactMetadata,
    *,
    tenant_id: str,
    principal_id: Optional[str],
    project_id: Optional[str],
) -> Tuple[Optional[str], Optional[str], Role]:
    """``(source_artifact_id, derived_text_artifact_id, role)`` for an artifact."""
    if meta.kind == ArtifactKind.DERIVED_TEXT:
        if not meta.source_artifact_id:
            return None, None, "unsupported"
        return meta.source_artifact_id, meta.id, "derived_text"
    if meta.kind not in SOURCE_KINDS:
        return None, None, "unsupported"
    rows = store.list(kind=ArtifactKind.DERIVED_TEXT, source_artifact_id=meta.id, limit=20, offset=0,
                      tenant_id=tenant_id, principal_id=principal_id, project_id=project_id)
    derived = select_current_derived_text(rows)
    return meta.id, (derived.id if derived else None), "source"


def conversation_of(
    store: ArtifactStoreProtocol,
    meta: ArtifactMetadata,
    source_id: Optional[str],
    *,
    tenant_id: str,
    principal_id: Optional[str],
    project_id: Optional[str],
) -> str:
    """The conversation an artifact (or its source) belongs to; empty when none is recorded."""
    conv = (meta.metadata or {}).get("conversation_id")
    if isinstance(conv, str) and conv.strip():
        return conv
    if source_id and source_id != meta.id:
        src = store.get_metadata(source_id, tenant_id=tenant_id, principal_id=principal_id, project_id=project_id)
        c2 = (src.metadata or {}).get("conversation_id") if src else None
        if isinstance(c2, str) and c2.strip():
            return c2
    return ""


__all__ = [
    "SOURCE_KINDS", "conversation_of", "indexing_enabled", "resolve_source_and_derived",
    "select_current_derived_text",
]
