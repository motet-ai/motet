"""
Motet - Shared Checkpoint Redis Helpers

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-17

Description:
    DRY Redis plumbing for turn and workflow checkpoint stores. A checkpoint
    is a sealed blob: a hash whose ``_envelope`` holds the nested JSON under
    the tenant's key (the encrypted payload store; AAD bound to the logical
    key and the row's ``tenant_id``, ``project_id`` and ``principal_id``
    labels, stored in clear beside it), with a TTL on the key and, when the
    caller names a change-log family, a change-log entry of the sealed
    mapping so the platform's record rebuilds it. Id-to-resource index
    entries are clear JSON (they hold ids). Resume commands share principal
    re-authorization and conversation rebind. Domain models
    (TurnCheckpoint / WorkflowCheckpoint) stay separate — this module only
    owns storage shape and resume auth helpers.

Dependencies:
    - motet.core.distributed.redis_manager: store/retrieve + portal-aware Redis calls
    - motet.core.security.encrypted_payload_store: the envelope a checkpoint is sealed in
    - motet.core.records.change_log: the change a sealed checkpoint appends
    - structlog: Structured logging

Usage:
    from motet.core.checkpoints.redis_store import (
        scoped_key, queue_sealed_blob, load_sealed_blob,
        queue_id_index, lookup_id_index, clear_id_index,
        from_nested_blob, to_nested_blob,
        assert_checkpoint_principal, bind_resume_conversation,
        validate_handback_observations,
    )

Notes:
    - Must not import reasoning or orchestration (package cycle rule).
    - queue_sealed_blob and queue_id_index queue on the caller's pipeline,
      so a store's checkpoint, its handles and its change-log entries are
      one transaction; the caller wraps execute. load_sealed_blob answers None
      only for a missing key; a row that is there and does not open (wrong
      key or AAD, a string where a hash should be, a malformed envelope)
      raises ``RecordUnreadable``. A checkpoint needs a tenant: the envelope
      is sealed under the tenant's key, so a store without one is refused.
    - store_json_blob / load_json_blob are for clear JSON: index entries and
      task control signals (``motet.core.distributed.task_control``).
    - from_nested_blob accepts only the nested shape at the store's
      schema_version; anything else raises ValueError, which the turn and
      workflow loaders report as RecordUnreadable.
    - TTL and index-delete ops use the portal-aware client facade
      (``get_portal_redis_client``); blob reads/writes go through the
      portal-aware structured-data helpers.
"""

from __future__ import annotations

import json
import time
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import structlog

from motet.core.security.encrypted_payload_store import IsolationContext, SyncEncryptedPayloadStore
from motet.core.security.record_errors import unreadable_record

logger = structlog.get_logger(__name__)


def scoped_key(
    prefix: str,
    tenant_id: Optional[str],
    project_id: Optional[str],
    resource_id: str,
) -> str:
    """Build a tenant/project-scoped Redis key: ``{tenant}:{prefix}:{tenant}:{project}:{id}``; no tenant is the platform's."""
    from motet.core.distributed.tenant_keys import PLATFORM_TENANT_ID, normalize_tenant_id, tenant_key

    tid = normalize_tenant_id(tenant_id) or PLATFORM_TENANT_ID
    return tenant_key(tid, f"{prefix}:{tid}:{project_id or 'default'}:{resource_id}")


def from_nested_blob(
    data: Any,
    *,
    sections: Sequence[Tuple[Sequence[str], str]],
    id_field: str,
    schema_version: int,
    extras: Optional[Sequence[str]] = None,
    required_extras: Sequence[str] = (),
    keep_none: Sequence[str] = (),
) -> Dict[str, Any]:
    """Turn a stored nested blob into flat model kwargs; raise ``ValueError`` on any other shape.

    ``sections`` is a sequence of ``(field_names, section_name)``. The blob must
    carry ``schema_version == schema_version``, a non-empty ``id_field``, every
    section as a mapping, and a non-empty value for each of ``required_extras``.
    Section fields are read from their section only. ``None`` values are
    dropped so the model's defaults apply, except the ``keep_none`` fields:
    their default is read from the running command when a checkpoint is
    made, so a stored ``None`` stays ``None`` in whatever command loads it.
    """
    if not isinstance(data, dict):
        raise ValueError(f"stored checkpoint is a {type(data).__name__}, not a mapping")
    stored_version = data.get("schema_version")
    if stored_version != schema_version:
        raise ValueError(
            f"stored checkpoint has schema_version {stored_version!r}; "
            f"expected {schema_version}"
        )
    if not str(data.get(id_field) or "").strip():
        raise ValueError(f"stored checkpoint has no {id_field}")
    for _, section_name in sections:
        if not isinstance(data.get(section_name), dict):
            raise ValueError(f"stored checkpoint has no '{section_name}' section")
    for extra in required_extras:
        if data.get(extra) in (None, ""):
            raise ValueError(f"stored checkpoint has no {extra}")

    flat: Dict[str, Any] = {
        id_field: data[id_field],
        "created_at": data.get("created_at"),
        "schema_version": stored_version,
    }
    for extra in extras or ():
        if extra in data:
            flat[extra] = data[extra]
    for fields, section_name in sections:
        section = data[section_name]
        for key in fields:
            if key in section:
                flat[key] = section[key]
    kept = {k: v for k, v in flat.items() if v is not None}
    kept.update({name: flat.get(name) for name in keep_none})
    return kept


def to_nested_blob(
    flat: Dict[str, Any],
    *,
    sections: Sequence[Tuple[Sequence[str], str]],
    id_field: str,
    schema_version: int,
    extras: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """Build a nested Redis blob from a flat model dump."""
    nested: Dict[str, Any] = {
        "schema_version": schema_version,
        id_field: flat[id_field],
        "created_at": flat["created_at"],
    }
    for extra in extras or ():
        nested[extra] = flat.get(extra)
    for fields, section_name in sections:
        nested[section_name] = {key: flat.get(key) for key in fields}
    return nested


def store_json_blob(
    service: str,
    key: str,
    payload: Dict[str, Any],
    ttl_seconds: int,
    *,
    error_label: str,
) -> None:
    """Persist a JSON blob and set TTL. Raises RuntimeError on failure."""
    from motet.core.distributed.redis_manager import (
        get_portal_redis_client,
        store_structured_data_sync,
    )

    try:
        store_structured_data_sync(service, key, payload, format_type="json_string")
        get_portal_redis_client(service).expire(key, ttl_seconds)
    except Exception as e:
        logger.error(
            f"{error_label}_store_failed",
            key=key,
            error=str(e),
            error_type=type(e).__name__,
            exc_info=True,
        )
        raise RuntimeError(f"failed to persist {error_label}: {e}") from e


def payload_store(service: str) -> SyncEncryptedPayloadStore:
    """The envelope logic a checkpoint store seals and opens with (its I/O is the caller's pipeline)."""
    from motet.core.security.encrypted_payload_store import get_sync_encrypted_payload_store

    return get_sync_encrypted_payload_store(service)


def queue_sealed_blob(
    pipe: Any,
    service: str,
    key: str,
    payload: Dict[str, Any],
    ttl_seconds: Optional[int],
    *,
    context: str,
    tenant_id: Optional[str],
    project_id: Optional[str],
    principal_id: Optional[str],
    change_family: Optional[str] = None,
    change_indexes: Sequence[Tuple[str, str, float]] = (),
    store: Optional[SyncEncryptedPayloadStore] = None,
) -> Dict[str, str]:
    """Queue on ``pipe`` the sealed hash for ``payload`` at ``key``: whatever was there goes, the mapping is
    written, the key expires in ``ttl_seconds`` (None: no expiry), and with ``change_family`` the change log gets
    the sealed mapping with ``change_indexes`` as its index entries. Returns the mapping. ``store`` is the
    envelope logic to use instead of the service's (a migration's, with its own encryption service).
    """
    from motet.core.distributed.tenant_keys import stable_aad_logical_key
    from motet.core.records import change_log

    tenant = str(tenant_id or "").strip()
    if not tenant:
        raise ValueError(f"{context}: a sealed checkpoint needs a tenant (key={key})")
    mapping = (store or payload_store(service)).seal_json(
        key=key, payload=payload,
        isolation=IsolationContext(tenant_id=tenant, project_id=project_id or None, principal_id=principal_id or None),
        context=context,
    )
    pipe.delete(key)
    pipe.hset(key, mapping=mapping)
    if ttl_seconds:
        pipe.expire(key, int(ttl_seconds))
    if change_family:
        change_log.put_hash(
            pipe, tenant, stable_aad_logical_key(key, tenant), mapping, family=change_family,
            indexes=change_indexes, expires_at=(time.time() + int(ttl_seconds)) if ttl_seconds else None,
        )
    return mapping


def queue_id_index(
    pipe: Any,
    index_key: str,
    *,
    target_field: str,
    target_id: str,
    ttl_seconds: int,
    tenant_id: Optional[str] = None,
    change_family: Optional[str] = None,
) -> None:
    """Queue on ``pipe`` a handle-to-resource index entry (clear JSON, it holds an id) with the blob's TTL; with
    ``change_family`` and a tenant, its change-log entry too, so the record rebuilds the handle with the blob."""
    from motet.core.distributed.tenant_keys import stable_aad_logical_key
    from motet.core.records import change_log

    value = json.dumps({target_field: target_id})
    tenant = str(tenant_id or "").strip()
    pipe.set(index_key, value, ex=ttl_seconds)
    if change_family and tenant:
        change_log.put_string(pipe, tenant, stable_aad_logical_key(index_key, tenant), value,
                              family=change_family, expires_at=time.time() + ttl_seconds)


def load_sealed_blob(
    service: str,
    key: str,
    *,
    context: str,
    tenant_id: Optional[str],
    project_id: Optional[str],
    principal_id: Optional[str] = None,
    error_label: str,
) -> Optional[Dict[str, Any]]:
    """Open the sealed blob at ``key`` under the caller's isolation; None only when the key is absent.

    A row that is there and does not open raises ``RecordUnreadable``
    (logged as ``stored_record_unreadable``); a key holding something other
    than a hash is such a row. A Valkey outage propagates as itself.
    """
    from motet.core.distributed.redis_manager import get_portal_redis_client

    from motet.core.utils.redis_decode import redis_text

    tenant = str(tenant_id or "").strip()
    if not tenant:
        raise ValueError(f"{context}: a sealed checkpoint needs a tenant (key={key})")
    client = get_portal_redis_client(service)
    kind = redis_text(client.type(key))
    if kind == "none":
        return None
    if kind != "hash":
        # Something other than a hash under the key: the record is there and is not a checkpoint.
        raise unreadable_record(error_label, key, tenant, ValueError(f"a {kind} where the sealed hash should be"))
    raw = client.hgetall(key)
    if not raw:
        return None
    opened = payload_store(service).decrypt_json(
        key=key, data=raw,
        isolation=IsolationContext(tenant_id=tenant, project_id=project_id or None, principal_id=principal_id or None),
        context=context,
    )
    if not isinstance(opened, dict):
        raise unreadable_record(error_label, key, tenant, ValueError("sealed checkpoint is not an object"))
    return opened


def load_json_blob(service: str, key: str, *, error_label: str) -> Optional[Dict[str, Any]]:
    """Load a JSON blob; returns None on miss or soft failure."""
    try:
        from motet.core.distributed.redis_manager import retrieve_structured_data_sync

        data = retrieve_structured_data_sync(service, key, format_type="json_string")
        return data if isinstance(data, dict) else None
    except Exception as e:
        logger.warning(
            f"{error_label}_load_failed",
            key=key,
            error=str(e),
            error_type=type(e).__name__,
        )
        return None


def write_id_index(
    service: str,
    index_key: str,
    *,
    target_field: str,
    target_id: str,
    ttl_seconds: int,
    tenant_id: Optional[str] = None,
    change_family: Optional[str] = None,
) -> None:
    """Write a handle→resource index entry with the same TTL as the primary blob.

    With ``change_family`` (and a tenant), the entry is change-logged as a
    string so the record rebuilds the handle with the blob it resolves to.
    """
    import json
    import time

    from motet.core.distributed.redis_manager import get_portal_redis_client
    from motet.core.distributed.tenant_keys import stable_aad_logical_key
    from motet.core.records import change_log

    value = json.dumps({target_field: target_id})
    tenant = str(tenant_id or "").strip()
    pipe = get_portal_redis_client(service).pipeline()
    pipe.set(index_key, value, ex=ttl_seconds)
    if change_family and tenant:
        change_log.put_string(pipe, tenant, stable_aad_logical_key(index_key, tenant), value,
                              family=change_family, expires_at=time.time() + ttl_seconds)
    pipe.execute()


def lookup_id_index(
    service: str,
    index_key: str,
    *,
    target_field: str,
    error_label: str = "checkpoint_index",
) -> Optional[str]:
    """Resolve an index key to the target resource id."""
    data = load_json_blob(service, index_key, error_label=error_label)
    value = (data or {}).get(target_field)
    return str(value) if value else None


def clear_id_index(
    service: str,
    index_keys: Iterable[str],
    *,
    error_label: str = "checkpoint_index",
) -> None:
    """Delete index keys (best-effort)."""
    keys = [k for k in index_keys if k]
    if not keys:
        return
    try:
        from motet.core.distributed.redis_manager import get_portal_redis_client

        get_portal_redis_client(service).delete(*keys)
    except Exception as e:
        logger.warning(
            f"{error_label}_clear_failed",
            key_count=len(keys),
            error=str(e),
            error_type=type(e).__name__,
        )


def assert_checkpoint_principal(
    recorded_principal: Optional[str],
    caller_principal: Optional[str],
    *,
    resource_label: str,
    resource_id: str,
) -> None:
    """Raise PermissionError when a non-empty recorded principal does not match caller."""
    recorded = str(recorded_principal or "").strip()
    caller = str(caller_principal or "").strip()
    if recorded and caller and caller != recorded:
        logger.warning(
            "checkpoint_principal_mismatch",
            resource_label=resource_label,
            resource_id=resource_id,
            recorded_principal=recorded,
            caller_principal=caller,
        )
        raise PermissionError(
            f"{resource_label}: '{resource_id}' belongs to a different principal"
        )


def bind_resume_conversation(
    motet: Any,
    conversation_id: Optional[str],
    *,
    log_context: Optional[Dict[str, Any]] = None,
) -> Optional[str]:
    """Rebind ``motet.conversation_id`` to the checkpoint conversation when needed.

    Facade clients often omit conversation headers on tool-result POSTs, so Motet
    mints a fresh id. Binding back preserves prompt-cache affinity and cost
    attribution with the suspend call.
    """
    cid = str(conversation_id or "").strip()
    if not cid:
        return None
    current = str(getattr(motet, "conversation_id", "") or "").strip()
    if current == cid:
        return cid

    ctx = dict(log_context or {})
    if isinstance(getattr(type(motet), "conversation_id", None), property):
        dctx = getattr(motet, "distributed_context", None)
        if dctx is not None and hasattr(dctx, "conversation_id"):
            dctx.conversation_id = cid
        if hasattr(motet, "_conversation_id_fallback"):
            motet._conversation_id_fallback = cid
    else:
        try:
            motet.conversation_id = cid
        except Exception as e:
            logger.warning(
                "resume_conversation_bind_failed",
                checkpoint_conversation_id=cid,
                request_conversation_id=current or None,
                error=str(e),
                error_type=type(e).__name__,
                **ctx,
            )
            return None

    if str(getattr(motet, "conversation_id", "") or "").strip() != cid:
        logger.warning(
            "resume_conversation_bind_failed",
            checkpoint_conversation_id=cid,
            request_conversation_id=current or None,
            bound_conversation_id=str(getattr(motet, "conversation_id", "") or "") or None,
            **ctx,
        )
        return None

    logger.info(
        "resume_conversation_rebound",
        from_conversation_id=current or None,
        to_conversation_id=cid,
        **ctx,
    )
    return cid


def validate_handback_observations(
    recorded_ids: Iterable[str],
    observations: List[Dict[str, Any]],
    *,
    exclude_ids: Optional[Iterable[str]] = None,
    id_field: str = "tool_call_id",
    error_prefix: str = "resume",
) -> Dict[str, Dict[str, Any]]:
    """Validate handback observations: known ids, no duplicates, none missing.

    ``exclude_ids`` are recorded ids the caller need not cover (e.g. Motet-owned
    execute-at-resume calls). Observations for excluded ids are discarded.
    Returns observations keyed by id.
    """
    recorded = {str(i) for i in recorded_ids if str(i or "").strip()}
    excluded = {str(i) for i in (exclude_ids or ()) if str(i or "").strip()}
    by_id: Dict[str, Dict[str, Any]] = {}
    for obs in observations:
        obs_id = str(obs.get(id_field) or "").strip()
        if not obs_id:
            raise ValueError(f"{error_prefix}: observation missing {id_field}")
        if obs_id not in recorded:
            raise ValueError(
                f"{error_prefix}: observation for unknown {id_field} '{obs_id}'"
            )
        if obs_id in excluded:
            logger.warning(
                "handback_observation_for_excluded_id_discarded",
                **{id_field: obs_id},
                error_prefix=error_prefix,
            )
            continue
        if obs_id in by_id:
            raise ValueError(
                f"{error_prefix}: duplicate observation for {id_field} '{obs_id}'"
            )
        by_id[obs_id] = obs

    missing = sorted(recorded - set(by_id) - excluded)
    if missing:
        raise ValueError(
            f"{error_prefix}: missing observations for {id_field}s: "
            + ", ".join(missing)
        )
    return by_id
