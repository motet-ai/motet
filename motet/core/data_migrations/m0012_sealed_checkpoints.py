"""
Motet - Stored-data migration 0012: checkpoints sealed in their rows

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-03

Description:
    A turn checkpoint (``{T}:turn_checkpoint:{T}:{project}:{id}``) and a
    workflow checkpoint (``{T}:workflow_checkpoint:{T}:{project}:{run}``) are
    sealed hashes: ``_envelope`` under the tenant's key (contexts
    ``turn_checkpoint`` and ``workflow_checkpoint``), the tenant, project
    and principal labels in clear beside it, the key's TTL kept. This
    migration rewrites every checkpoint still stored as a JSON string: it
    reads the blob, takes the labels from the blob's identity section and
    the tenant from the key, writes the sealed hash in the string's place
    with the string's remaining TTL, and appends the change-log entry the
    store would (family ``turn`` or ``workflow``; a paused workflow run's
    carrying its paused-set entry). A hash already there is current; a
    string that is not a checkpoint of its kind is reported unreadable.
    Index entries (``...:index:...``), the paused set and the by-task set
    hold ids and are not touched.

Dependencies:
    - motet.core.checkpoints.redis_store: ``queue_sealed_blob`` (the stores' own write, with this run's encryption service)

Usage:
    python -m motet.core.data_migrations plan --only 0012_sealed_checkpoints
    python -m motet.core.data_migrations apply

Notes:
    - Report rows are keyed by the Valkey key and name the kind and the
      TTL carried over. A second run finds every row current.
    - Runs in the expand phase: a seat on the previous build that reads a
      sealed checkpoint reports it as absent until it is rolled, so a
      resume in that window fails as not found rather than reading clear
      text.
"""

from __future__ import annotations

import json
import time
from typing import Any, Dict, Iterable, List, Optional, Tuple

from motet.core.data_migrations.base import CURRENT, UNREADABLE, DataMigration, MigrationContext, Report
from motet.core.utils.redis_decode import redis_text
from motet.core.tenancy.tenant_projection import scan_each_tenant

MIGRATION_ID = "0012_sealed_checkpoints"

# (key pattern, context and service name, change-log family)
KINDS: Tuple[Tuple[str, str, str], ...] = (
    ("turn_checkpoint:*", "turn_checkpoint", "turn"),
    ("workflow_checkpoint:*", "workflow_checkpoint", "workflow"),
)
# Keys under the same prefixes that are not checkpoints.
_NOT_A_CHECKPOINT = (":index:", ":paused:")


def _tenant_of(key: str) -> str:
    return key.split(":", 1)[0]


def _identity(blob: Dict[str, Any]) -> Dict[str, Any]:
    identity = blob.get("identity")
    return identity if isinstance(identity, dict) else {}


def _paused_index(key: str, tenant_id: str, blob: Dict[str, Any]) -> List[Tuple[str, str, float]]:
    """A paused workflow run's paused-set entry, as the store records it on the checkpoint's change."""
    from motet.core.distributed.tenant_keys import stable_aad_logical_key
    from motet.core.workflow.checkpoint import WorkflowRunStatus, _paused_index_key

    lifecycle: Dict[str, Any] = blob["lifecycle"] if isinstance(blob.get("lifecycle"), dict) else {}
    status = str(lifecycle.get("status") or blob.get("status") or "")
    if status != WorkflowRunStatus.PAUSED.value:
        return []
    identity = _identity(blob)
    run_id = str(identity.get("workflow_run_id") or key.rsplit(":", 1)[-1])
    paused_key = _paused_index_key(tenant_id, str(identity.get("project_id") or "default"))
    updated_at = float(lifecycle.get("updated_at") or time.time())
    return [(stable_aad_logical_key(paused_key, tenant_id), run_id, updated_at)]


def seal_checkpoint_rows(redis: Any, encryption_service: Any, *, tenants: Optional[Iterable[str]] = None,
                         apply: bool) -> List[Report]:
    """Every checkpoint still stored as a string is sealed into a hash; one report row each."""
    from motet.core.checkpoints.redis_store import queue_sealed_blob
    from motet.core.security.encrypted_payload_store import SyncEncryptedPayloadStore

    wanted = set(tenants) if tenants else None
    reports: List[Report] = []
    stores: Dict[str, SyncEncryptedPayloadStore] = {}

    for pattern, context, family in KINDS:
        service = context
        stores[service] = SyncEncryptedPayloadStore(service_name=service, redis_client=redis,
                                                    encryption_service=encryption_service)
        for raw in scan_each_tenant(redis, pattern, platform=True, count=1000):
            key = redis_text(raw)
            if any(marker in key for marker in _NOT_A_CHECKPOINT):
                continue
            tenant_id = _tenant_of(key)
            if wanted is not None and tenant_id not in wanted:
                continue
            kind = redis_text(redis.type(key))
            if kind == "hash":
                reports.append({"store": context, "key": key, "status": CURRENT})
                continue
            if kind != "string":
                continue
            try:
                blob = json.loads(redis_text(redis.get(key)))
                identity = _identity(blob)
                if not isinstance(blob, dict) or not identity:
                    raise ValueError("not a nested checkpoint blob")
            except (ValueError, TypeError) as e:
                reports.append({"store": context, "key": key, "status": UNREADABLE, "reason": str(e)})
                continue
            ttl = int(redis.ttl(key) or 0)
            if apply:
                pipe = redis.pipeline(transaction=True)
                queue_sealed_blob(
                    pipe, service, key, blob, ttl if ttl > 0 else None, context=context,
                    tenant_id=str(identity.get("tenant_id") or tenant_id),
                    project_id=str(identity.get("project_id") or "") or None,
                    principal_id=str(identity.get("principal_id") or "") or None,
                    change_family=family,
                    change_indexes=_paused_index(key, tenant_id, blob) if context == "workflow_checkpoint" else (),
                    store=stores[service],
                )
                pipe.execute()
            reports.append({"store": context, "key": key, "status": "sealed" if apply else "would_seal",
                            "ttl_seconds": ttl})
    return reports


def run(ctx: MigrationContext, apply: bool) -> List[Report]:
    """Every turn and workflow checkpoint in every tenant (or ``ctx.tenants``); sealed when stored as a string and ``apply``."""
    return seal_checkpoint_rows(ctx.redis, ctx.encryption_service, tenants=ctx.tenants, apply=apply)


MIGRATION = DataMigration(
    id=MIGRATION_ID,
    description="Seal each turn and workflow checkpoint in its row (a hash with an envelope; the string form is gone)",
    run=run,
)
