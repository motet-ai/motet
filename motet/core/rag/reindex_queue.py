"""
Motet - Artifact RAG: reindexing what a lost Valkey took

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-21

Description:
    Chunks live only in Valkey. When the platform rebuilds a tenant's
    artifact listing from S3 after a loss, every restored artifact whose
    metadata says it was indexed (a preparation state ``prep_complete`` or
    ``prep_partial``, indexing not turned off) is queued here
    (``queue_indexed``): one hash in the tenant's keys,
    ``{tenant}:artifacts:reindex``, artifact id to its owner, then the
    tenant in the platform's ``motet:artifacts:reindex_tenants``. That set
    is a hint of which tenants have work, not the record of it: a pass
    re-adds any tenant whose queue holds entries the set lost
    (``REHINT_SECONDS``).

    The platform's periodic job (``imf.artifacts.reindex_lost``) takes a few
    artifacts per tenant per pass (``drain_once``) and runs
    ``core.prepare_artifact_index`` for each as the artifact's owner, two at
    a time, with ``force_reindex``: the same command, source and derived
    text the reindex API runs (``motet.core.rag.sources``). An artifact
    leaves the queue when its reindex ran, or after ``MAX_ATTEMPTS``
    failures; a pass that dies part way leaves the rest for the next one.

    A tenant whose Valkey sleeps is skipped and keeps its place in the
    hint: its queue waits for its wake, and the pass goes on to the next
    tenant. A tenant with entries queued does not fall asleep (the sleep
    check counts ``{tenant}:artifacts:reindex``), so a queue is left only
    when the tenant slept before it was written.

Dependencies:
    - motet.core.rag.sources: indexing eligibility, source and derived text
    - motet.core.artifacts: the artifact store (metadata and listing)
    - motet.core.workers.command_invoker: dispatch as the artifact's owner
    - motet.core.tenancy.tenant_status: a disabled tenant is skipped

Usage:
    from motet.core.rag.reindex_queue import drain_once, queue_indexed

    queue_indexed(redis, "acme", restored_sidecars)   # the rebuild, after restoring the listing
    report = drain_once(redis)                        # the periodic job

Notes:
    - Seats never see the queue (Valkey gateway); a tenant delete removes
      the tenant's queue with its keys, then its place in the set.
    - Throughput is ``TENANTS_PER_PASS`` x ``PER_TENANT_PER_PASS`` per pass
      (every 60 s), ``CONCURRENCY`` at once: low priority by design, so a
      large tenant's chunks come back over hours, not in one burst.
    - A command with no owner on record runs as the tenant's service
      principal.
"""

from __future__ import annotations

import json
import uuid
from typing import Any, Dict, Iterable, List, Mapping, Tuple

import structlog

from motet.core.distributed.tenant_keys import product_key, tenant_key
from motet.core.rag.sources import indexing_enabled
from motet.core.utils.redis_decode import redis_text

logger = structlog.get_logger(__name__)

TENANTS_KEY = product_key("artifacts:reindex_tenants")
# Set while the hint was checked against every tenant's queue recently; gone, the next pass checks again.
REHINTED_KEY = product_key("artifacts:reindex_rehinted")
REHINT_SECONDS = 600
TENANTS_PER_PASS = 2
PER_TENANT_PER_PASS = 4
CONCURRENCY = 2
MAX_ATTEMPTS = 3
INDEXED_STATES = ("prep_complete", "prep_partial")


def queue_key(tenant_id: str) -> str:
    """``{tenant}:artifacts:reindex``: artifact id to its owner."""
    return tenant_key(tenant_id, "artifacts:reindex")


def _metadata_of(sidecar: Mapping[str, Any]) -> Dict[str, Any]:
    raw = sidecar.get("metadata")
    if isinstance(raw, dict):
        return raw
    try:
        value = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def was_indexed(sidecar: Mapping[str, Any]) -> bool:
    """Whether an artifact's stored metadata says its chunks were indexed and indexing is on."""
    metadata = _metadata_of(sidecar)
    states = metadata.get("prep_state_by_strategy") or {}
    if not isinstance(states, dict) or not any(str(s) in INDEXED_STATES for s in states.values()):
        return False
    return indexing_enabled(metadata)


def queue_indexed(redis: Any, tenant_id: str, sidecars: Iterable[Mapping[str, Any]]) -> int:
    """Queue every artifact among ``sidecars`` that had been indexed; how many."""
    return queue_artifacts(redis, tenant_id, [
        (str(sidecar["id"]), str(sidecar.get("principal_id") or ""), str(sidecar.get("project_id") or ""))
        for sidecar in sidecars if sidecar.get("id") and was_indexed(sidecar)
    ])


def queue_artifacts(redis: Any, tenant_id: str, artifacts: Iterable[Tuple[str, str, str]]) -> int:
    """Queue ``(artifact id, principal id, project id)`` entries for reindex as their owners; how many."""
    entries = {artifact_id: json.dumps({"principal_id": principal_id, "project_id": project_id, "attempts": 0})
               for artifact_id, principal_id, project_id in artifacts if artifact_id}
    if not entries:
        return 0
    redis.hset(queue_key(tenant_id), mapping=entries)
    redis.sadd(TENANTS_KEY, tenant_id)
    logger.info("artifact_reindex_queued", tenant_id=tenant_id, artifacts=len(entries))
    return len(entries)


def forget_tenant(redis: Any, tenant_id: str) -> None:
    """Drop a tenant's queue (its delete), then its place in the hint."""
    redis.delete(queue_key(tenant_id))
    redis.srem(TENANTS_KEY, tenant_id)


def rehint(redis: Any) -> List[str]:
    """Add every tenant whose queue holds entries back to the hint; the tenants added.

    The queue and the set are written in two steps, so a lost second step
    leaves work the set does not name. Runs at most every ``REHINT_SECONDS``.
    """
    from motet.core.tenancy.tenant_projection import for_each_tenant

    if not redis.set(REHINTED_KEY, "1", nx=True, ex=REHINT_SECONDS):
        return []
    from motet.core.distributed.tenant_valkey_sleep import awake_only, skipped_tenant

    hinted = {redis_text(t) for t in (redis.smembers(TENANTS_KEY) or [])}
    added = []
    for tenant_id in awake_only(t for t in for_each_tenant(redis, platform=True) if t not in hinted):
        try:
            if int(redis.hlen(queue_key(tenant_id)) or 0) > 0:
                added.append(tenant_id)
        except Exception as exc:
            if not skipped_tenant(exc, what="artifacts.reindex_lost", tenant_id=tenant_id):
                raise
    if added:
        redis.sadd(TENANTS_KEY, *added)
        logger.info("artifact_reindex_rehinted", tenants=added)
    return added


def reindex_one(tenant_id: str, artifact_id: str, owner: Mapping[str, Any]) -> Dict[str, Any]:
    """Run ``core.prepare_artifact_index`` for one artifact as its owner; the command's data.

    Raises when the command failed; a command that skipped the artifact
    (indexing off on the seat, an empty payload) returns ``skipped``.
    """
    from motet.core.artifacts import get_artifact_store
    from motet.core.commands.command_type_registry import command_type_registry
    from motet.core.commands.distributed import DistributedCommand
    from motet.core.rag.sources import conversation_of, resolve_source_and_derived
    from motet.core.security.user_grant_dispatch import tenant_service_principal
    from motet.core.workers import global_invoker

    principal_id = str(owner.get("principal_id") or "") or tenant_service_principal(tenant_id)
    project_id = str(owner.get("project_id") or "") or "default"
    scope = {"tenant_id": tenant_id, "principal_id": owner.get("principal_id") or None, "project_id": project_id}
    store = get_artifact_store()
    meta = store.get_metadata(artifact_id, **scope)
    if meta is None:
        return {"skipped": True, "reason": "artifact_gone"}
    source_id, derived_id, role = resolve_source_and_derived(store, meta, **scope)
    if role == "unsupported" or not source_id:
        return {"skipped": True, "reason": "not_indexable"}
    DistributedCommand._ensure_commands_registered()
    registration = command_type_registry.get("core.prepare_artifact_index")
    command = registration.implementation(
        task_id=str(uuid.uuid4()),
        conversation_id=conversation_of(store, meta, source_id, **scope),
        tenant_id=tenant_id, principal_id=principal_id, project_id=project_id,
        data=registration.data_class.model_validate(
            {"source_artifact_id": source_id, "derived_artifact_id": derived_id, "force_reindex": True}
        ),
    )
    from motet.core.commands.response_models import parse_command_envelope

    out = global_invoker.execute_command(command) or {}
    envelope = parse_command_envelope(out.get("result", out) if isinstance(out, dict) else out)
    if envelope.status != "success":
        raise RuntimeError(f"core.prepare_artifact_index failed: "
                           f"{envelope.error.message if envelope.error else envelope.status}")
    return envelope.data if isinstance(envelope.data, dict) else {}


def _take(redis: Any, tenant_id: str, limit: int) -> List[tuple]:
    held = redis.hgetall(queue_key(tenant_id)) or {}
    items = sorted((redis_text(k), redis_text(v)) for k, v in held.items())
    return [(artifact_id, json.loads(raw)) for artifact_id, raw in items[:limit]]


def drain_once(redis: Any) -> Dict[str, Any]:
    """One pass: reindex a few queued artifacts of a few tenants; what ran, failed and remains."""
    from motet.core.distributed.tenant_valkey_sleep import awake_only, skipped_tenant
    from motet.core.tenancy.tenant_status import tenant_disabled
    from motet.core.workers.concurrency_primitives import WorkerExecutor, WorkerLock

    rehint(redis)
    hinted = sorted(redis_text(t) for t in (redis.smembers(TENANTS_KEY) or []))
    tenants = awake_only(hinted)  # a sleeping tenant keeps its hint; its queue waits for its wake
    work: List[tuple] = []
    for tenant_id in tenants:
        if len({t for t, *_ in work}) >= TENANTS_PER_PASS:
            break
        if tenant_disabled(tenant_id):
            continue
        try:
            items = _take(redis, tenant_id, PER_TENANT_PER_PASS)
        except Exception as exc:
            if skipped_tenant(exc, what="artifacts.reindex_lost", tenant_id=tenant_id):
                continue
            raise
        if not items:
            redis.srem(TENANTS_KEY, tenant_id)
            continue
        work.extend((tenant_id, artifact_id, owner) for artifact_id, owner in items)

    report: Dict[str, Any] = {"reindexed": 0, "skipped": 0, "failed": 0, "dropped": 0,
                              "waiting_asleep": len(hinted) - len(tenants)}
    counted = WorkerLock()

    def _count(outcome: str) -> None:
        with counted:
            report[outcome] += 1

    def _run(tenant_id: str, artifact_id: str, owner: Dict[str, Any]) -> None:
        try:
            result = reindex_one(tenant_id, artifact_id, owner)
            if result.get("skipped"):
                logger.info("artifact_reindex_skipped", tenant_id=tenant_id, artifact_id=artifact_id,
                            reason=result.get("reason"))
            _count("skipped" if result.get("skipped") else "reindexed")
            redis.hdel(queue_key(tenant_id), artifact_id)
        except Exception as exc:
            attempts = int(owner.get("attempts") or 0) + 1
            logger.warning("artifact_reindex_failed", tenant_id=tenant_id, artifact_id=artifact_id,
                           attempts=attempts, error=str(exc), error_type=type(exc).__name__)
            _count("failed")
            if attempts >= MAX_ATTEMPTS:
                redis.hdel(queue_key(tenant_id), artifact_id)
                _count("dropped")
            else:
                redis.hset(queue_key(tenant_id), artifact_id, json.dumps({**owner, "attempts": attempts}))

    with WorkerExecutor(max_workers=CONCURRENCY) as pool:
        for future in [pool.submit(_run, *item) for item in work]:
            future.result()
    report["remaining"] = {t: int(redis.hlen(queue_key(t)) or 0) for t in {t for t, *_ in work}}
    if work:
        logger.info("artifact_reindex_pass", **report)
    return report


__all__ = [
    "CONCURRENCY", "MAX_ATTEMPTS", "PER_TENANT_PER_PASS", "REHINT_SECONDS", "TENANTS_KEY", "TENANTS_PER_PASS",
    "drain_once", "forget_tenant", "queue_indexed", "queue_key", "rehint", "reindex_one", "was_indexed",
]
