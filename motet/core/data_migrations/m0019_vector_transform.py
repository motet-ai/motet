"""
Motet - Stored-data migration 0019: every stored vector under the keyed transform

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-06

Description:
    Stored vectors are the project's keyed transform of the model's
    (``motet/core/retrieval/vector_transform.py``), and a vector row names
    the transform version it was written under (``vt``). A row without it
    holds a model-space vector that the transformed query no longer matches,
    so this migration brings every vector under the transform:

    - Memory vector rows (``{T}:memvec:{id}``): the re-embed of migration
      0017 (``reembed_memory_vectors``), which treats a row without the
      current ``vt`` as stale, re-embeds it from its sealed memory row and
      writes it back transformed, with its change-log record.
    - Artifact chunks: every artifact with a chunk row lacking ``vt`` is
      queued, as its owner, in the reindex queue the platform drains, whose
      re-index writes transformed vectors. Until an artifact is re-indexed
      its untransformed chunks are not where the transformed query looks.

    A second run reports every row current.

Dependencies:
    - motet.core.data_migrations.m0017_text_model_reembed: the memory re-embed
    - motet.core.rag.reindex_queue: the chunk queue (``queue_artifacts``)

Usage:
    python -m motet.core.data_migrations plan --only 0019_vector_transform
    python -m motet.core.data_migrations apply

Notes:
    - Report rows: ``memory_vector`` per tenant and project (from 0017's
      re-embed) and ``artifact_chunk`` per tenant (artifacts queued).
    - Runs in the expand phase. ``ctx.extra["embed_batch"]`` replaces the
      stack's embedding service in tests.
    - Caught up by the scheduled pass only (``catch_up=BACKGROUND``):
      it rewrites every memory and chunk vector, a per-tenant cost a first message
      would feel at a wake.
"""

from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from motet.core.data_migrations.base import BACKGROUND, CURRENT, DataMigration, MigrationContext, Report
from motet.core.utils.redis_decode import redis_text
from motet.core.tenancy.tenant_projection import scan_each_tenant

MIGRATION_ID = "0019_vector_transform"


def queue_untransformed_artifacts(redis: Any, binary: Any, *, tenants: Optional[Iterable[str]] = None,
                                  apply: bool) -> List[Report]:
    """Every artifact with a chunk row written before the transform is queued for reindex; one report row per tenant."""
    from motet.core.rag.reindex_queue import queue_artifacts
    from motet.core.retrieval.vector_transform import VECTOR_TRANSFORM_VERSION, VT_FIELD

    wanted = set(tenants) if tenants else None
    stale: Dict[str, Dict[str, Tuple[str, str, str]]] = {}
    current: Dict[str, Set[str]] = {}
    for raw in scan_each_tenant(redis, "artifact_chunk:*", platform=True, count=1000):
        key = redis_text(raw)
        tenant_id = key.split(":", 1)[0]
        if wanted is not None and tenant_id not in wanted:
            continue
        if redis_text(redis.type(key)) != "hash":
            continue
        fields = [redis_text(v) if v is not None else "" for v in
                  (binary.hmget(key, "source_artifact_id", "principal_id", "project_id", VT_FIELD) or [None] * 4)]
        source_id, principal_id, project_id, vt = fields
        if not source_id:
            continue
        if vt != str(VECTOR_TRANSFORM_VERSION):
            stale.setdefault(tenant_id, {})[source_id] = (source_id, principal_id, project_id)
        else:
            current.setdefault(tenant_id, set()).add(source_id)
    reports: List[Report] = []
    for tenant_id in sorted(set(stale) | set(current)):
        outdated = stale.get(tenant_id, {})
        queued = queue_artifacts(redis, tenant_id, list(outdated.values())) if (apply and outdated) else 0
        status = CURRENT if not outdated else ("queued" if apply else "would_queue")
        reports.append({"store": "artifact_chunk", "key": tenant_id, "status": status, "outdated": len(outdated),
                        "queued": queued, "current": len(current.get(tenant_id, set()) - set(outdated))})
    return reports


def run(ctx: MigrationContext, apply: bool) -> List[Report]:
    """Memory vectors re-embedded under the transform, then artifacts with untransformed chunks queued."""
    from motet.core.data_migrations.m0017_text_model_reembed import reembed_memory_vectors, text_model

    binary = ctx.redis_binary if ctx.redis_binary is not None else ctx.redis
    wanted = set(ctx.tenants) if ctx.tenants else None
    _model, dim = text_model()
    return (reembed_memory_vectors(ctx.redis, binary, ctx.encryption_service, dim=dim,
                                   embedder=ctx.extra.get("embed_batch"), tenants=wanted, apply=apply)
            + queue_untransformed_artifacts(ctx.redis, binary, tenants=wanted, apply=apply))


MIGRATION = DataMigration(
    id=MIGRATION_ID,
    description="Store every memory vector and artifact chunk vector under the project's keyed transform",
    run=run,
    catch_up=BACKGROUND,
)
