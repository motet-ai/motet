"""
Motet - Stored-data migration 0011: artifact chunk text sealed in the row

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-06

Description:
    An artifact chunk's content (``content_text`` and ``structured_payload``)
    is sealed in its Valkey hash as ``_envelope`` under the tenant's key
    (context ``artifact_chunk``, bound to the chunk's key and its tenant,
    project and principal labels); the index holds no text. This migration
    seals every chunk row still holding its content in clear: it reads the
    two clear fields and the labels, writes the envelope and deletes the
    clear fields, one plain command each (a chunk row is indexed, so never
    MULTI/EXEC; a row cut short keeps a clear field and is sealed again on
    the next run). The embedding and every
    other field stay as they are, and the key's expiry is untouched. A row
    that already carries an envelope and no clear field is current.

    After the migrations, the index check finds the ``content_text`` and
    ``filename`` ``TEXT`` attributes of an index that declared them and
    rebuilds that index without them.

Dependencies:
    - motet.core.rag.repository: ``ArtifactChunkRepository.seal_content`` (the write path's sealing), ``SEALED_FIELDS``
    - motet.core.security.encrypted_payload_store: the envelope

Usage:
    python -m motet.core.data_migrations plan --only 0011_sealed_chunk_text
    python -m motet.core.data_migrations apply

Notes:
    - Rows are keyed by their Valkey key; the runner counts them per tenant
      from the key's prefix. A second run finds every row current.
    - Runs in the expand phase: a seat on the previous build reads a sealed
      row as a chunk without text until it is rolled, which is a weaker
      answer, not a failure.
    - Caught up by the scheduled pass only (``catch_up=BACKGROUND``):
      it rewrites every artifact chunk row, a per-tenant cost a first message
      would feel at a wake.
"""

from __future__ import annotations

import json
from typing import Any, Dict, Iterable, List, Optional

from motet.core.data_migrations.base import BACKGROUND, CURRENT, DataMigration, MigrationContext, Report
from motet.core.rag.repository import SEALED_FIELDS as CLEAR_FIELDS
from motet.core.utils.redis_decode import redis_text
from motet.core.tenancy.tenant_projection import scan_each_tenant

MIGRATION_ID = "0011_sealed_chunk_text"

# The fields the repository seals, as this migration finds them in clear on an older row.
LABEL_FIELDS = ("tenant_id", "project_id", "principal_id")


def _tenant_of(key: str) -> str:
    """The tenant prefix of a chunk key ``{T}:artifact_chunk:{T}:…``."""
    return key.split(":", 1)[0]


def seal_chunk_rows(redis: Any, binary: Any, encryption_service: Any, *, tenants: Optional[Iterable[str]] = None,
                    apply: bool) -> List[Report]:
    """Every chunk row still holding its content in clear is sealed; one report row each."""
    from motet.core.rag.repository import ArtifactChunkRepository

    wanted = set(tenants) if tenants else None
    repository = ArtifactChunkRepository(redis_client=binary, encryption_service=encryption_service)
    reports: List[Report] = []
    for raw in scan_each_tenant(redis, "artifact_chunk:*", platform=True, count=1000):
        key = redis_text(raw)
        tenant_id = _tenant_of(key)
        if wanted is not None and tenant_id not in wanted:
            continue
        if redis_text(redis.type(key)) != "hash":
            continue
        # The binary client: the row's embedding is bytes. Only the named fields are decoded.
        stored = {redis_text(f): v for f, v in (binary.hgetall(key) or {}).items()}
        fields = [redis_text(stored[name]) if name in stored else None
                  for name in (*CLEAR_FIELDS, "_envelope", *LABEL_FIELDS)]
        content_text, structured_raw, envelope = fields[0], fields[1], fields[2]
        labels: Dict[str, str] = {name: str(value or "") for name, value in zip(LABEL_FIELDS, fields[3:])}
        if content_text is None and structured_raw is None:
            reports.append({"store": "artifact_chunk", "key": key, "status": CURRENT, "sealed": bool(envelope)})
            continue
        if apply:
            structured: Any = None
            if structured_raw:
                structured = json.loads(structured_raw) or None
            mapping = repository.seal_content(
                key=key, content_text=content_text or "", structured_payload=structured,
                tenant_id=labels["tenant_id"] or tenant_id, project_id=labels["project_id"],
                principal_id=labels["principal_id"],
            )
            # Two indexed writes, so two round trips: nothing may follow a write that blocks on the index.
            binary.hset(key, mapping=mapping)
            binary.hdel(key, *CLEAR_FIELDS)
        reports.append({"store": "artifact_chunk", "key": key, "status": "sealed" if apply else "would_seal",
                        "had_text": bool(content_text), "had_structured": bool(structured_raw)})
    return reports


def run(ctx: MigrationContext, apply: bool) -> List[Report]:
    """Every chunk row in every tenant (or ``ctx.tenants``); sealed when it holds clear content and ``apply``."""
    binary = ctx.redis_binary if ctx.redis_binary is not None else ctx.redis
    return seal_chunk_rows(ctx.redis, binary, ctx.encryption_service, tenants=ctx.tenants, apply=apply)


MIGRATION = DataMigration(
    id=MIGRATION_ID,
    description="Seal each artifact chunk's text and structured payload in its row (the index holds no text)",
    run=run,
    catch_up=BACKGROUND,
)
