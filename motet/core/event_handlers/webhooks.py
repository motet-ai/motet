"""
Motet - Webhook sources: a tenant's registered senders, and receiving their deliveries

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-30

Description:
    A tenant admin registers a webhook source: a name (``github``,
    ``shop-orders``), a kind (``github``, ``stripe``, ``generic``: whose
    signature scheme the requests carry, ``motet_sdk.webhooks``) and the
    project its deliveries belong to (``default`` unless the admin names
    one), where the handlers that receive them run. The source's record is
    ``{T}:webhooks:sources`` (one field per source: kind, project,
    description, enabled, who created it and when), written through
    the change log so it survives a Valkey loss; its signing secret is the
    tenant's vault row ``webhook:{source}`` (tenant scope), which only this
    module writes and reads: ``motet.vault``, seats, devices and the vault
    API's JWT routes refuse the id.

    ``receive`` is what ``POST /api/v1/events/{source}`` does with a
    request: the source must exist and be enabled; the request is checked
    with the source's signature scheme (or was made by a service account
    or tenant admin of the tenant, in which case it carries no signature);
    a body over ``MOTET_WEBHOOK_MAX_BYTES`` (256 KiB) is refused; past
    ``MOTET_WEBHOOK_PER_MINUTE`` (300) requests a minute the source answers
    429; a delivery id seen in the last day is acknowledged and dropped.
    Then the delivery is appended to the tenant's event stream
    (``{T}:events:stream``) as ``webhook.{source}.{type}`` with
    ``publisher: webhook`` provenance naming the source's project and an
    event id derived from the
    delivery id (so a sender's retry is the same event), where the
    platform's matching pass delivers it to the bundles' handlers that
    observe the kind. It is not broadcast on the tenant's pub/sub channel:
    a webhook payload reaches only the handlers that subscribe to it.

    Each source counts what it received, accepted, refused and dropped as
    a duplicate, and when it last received one (``{T}:webhooks:stats:{source}``).

Dependencies:
    - motet_sdk.webhooks: signatures, event types and kinds
    - motet.core.security.vault_service / vault_client: the signing secret
    - motet.core.records.change_log: the durable source record
    - motet.core.event_handlers.keys: the event stream

Usage:
    from motet.core.event_handlers import webhooks
    source, secret = webhooks.create_source(redis, "acme", "github", kind="github", by="admin-1")
    webhooks.receive(redis, "acme", "github", headers, body)   # the API's ingest route

Notes:
    - A new or rotated secret is generated (32 random bytes, URL-safe)
      unless the admin supplies one (Stripe issues its own); it is shown
      once, when it is set, and never returned again.
"""

from __future__ import annotations

import json
import secrets
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Mapping, Optional, Tuple

import structlog

from motet.core.event_handlers import keys
from motet.core.distributed.tenant_keys import tenant_key
from motet.core.utils.env import env_int
from motet.core.utils.redis_decode import redis_text

logger = structlog.get_logger(__name__)

SOURCES_LOGICAL = "webhooks:sources"
CHANGE_FAMILY = "webhooks"
SEEN_SECONDS = 86_400
DEFAULT_PROJECT_ID = "default"


def source_project(record: Mapping[str, Any]) -> str:
    """The project a source's deliveries belong to: the one it was registered with, ``default`` otherwise."""
    return str(record.get("project_id") or DEFAULT_PROJECT_ID)


class WebhookSourceError(ValueError):
    """A source request that cannot be carried out; ``status`` is the HTTP answer."""

    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


def max_bytes() -> int:
    return max(1024, env_int("MOTET_WEBHOOK_MAX_BYTES", 262_144))


def per_minute() -> int:
    return max(1, env_int("MOTET_WEBHOOK_PER_MINUTE", 300))


def sources_key(tenant_id: str) -> str:
    return tenant_key(tenant_id, SOURCES_LOGICAL)


def stats_key(tenant_id: str, source: str) -> str:
    return tenant_key(tenant_id, f"webhooks:stats:{source}")


def seen_key(tenant_id: str, source: str, delivery_id: str) -> str:
    return tenant_key(tenant_id, f"webhooks:seen:{source}:{delivery_id}")


def rate_key(tenant_id: str, source: str, minute: int) -> str:
    return tenant_key(tenant_id, f"webhooks:rate:{source}:{minute}")


# --- records ---


def _loads(raw: Any) -> Optional[Dict[str, Any]]:
    try:
        value = json.loads(redis_text(raw))
        if isinstance(value, str):
            value = json.loads(value)
    except (TypeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def list_sources(redis: Any, tenant_id: str) -> List[Dict[str, Any]]:
    """The tenant's sources with their counters, by name."""
    out = []
    for name, raw in sorted((redis.hgetall(sources_key(tenant_id)) or {}).items(), key=lambda kv: redis_text(kv[0])):
        record = _loads(raw)
        if record:
            stats = {redis_text(k): redis_text(v) for k, v in (redis.hgetall(stats_key(tenant_id, redis_text(name))) or {}).items()}
            out.append({**record, "stats": stats})
    return out


def get_source(redis: Any, tenant_id: str, name: str) -> Optional[Dict[str, Any]]:
    return _loads(redis.hget(sources_key(tenant_id), name))


def _write_source(redis: Any, tenant_id: str, record: Dict[str, Any]) -> None:
    from motet.core.records import change_log

    value = json.dumps(record, separators=(",", ":"), sort_keys=True)
    pipe = redis.pipeline()
    pipe.hset(sources_key(tenant_id), record["name"], value)
    change_log.put_field(pipe, tenant_id, SOURCES_LOGICAL, record["name"], value, family=CHANGE_FAMILY)
    pipe.execute()


def _vault() -> Any:
    from motet.core.security.vault_client import get_vault_client

    client = get_vault_client()
    if client is None:
        raise WebhookSourceError("the vault is not available in this process", status=503)
    return client


def _store_secret(tenant_id: str, name: str, secret: str) -> None:
    from motet_sdk.vault_ids import webhook_secret_id

    from motet.core.security.system_principals import SYSTEM_PRINCIPAL_VAULT_CLIENT
    from motet.core.security.vault_service import CredentialScope, CredentialType

    client = _vault()
    stored = client.vault_service.store_credential(
        credential_id=webhook_secret_id(name), credential_data={"secret": secret},
        credential_type=CredentialType.CUSTOM, scope=CredentialScope.TENANT,
        principal_id=SYSTEM_PRINCIPAL_VAULT_CLIENT,
        tenant_id=tenant_id, description=f"Signing secret of webhook source {name}",
    )
    if not stored:
        raise WebhookSourceError("the signing secret could not be stored", status=503)
    client._evict_credential_entries(webhook_secret_id(name))


def _read_secret(tenant_id: str, name: str) -> str:
    from motet_sdk.vault_ids import webhook_secret_id

    data, failure = _vault().read_as_runtime(webhook_secret_id(name), tenant_id=tenant_id)
    if failure:
        logger.error("webhook_secret_read_failed", tenant_id=tenant_id, source=name, failure=failure)
        raise WebhookSourceError("the source's signing secret could not be read", status=503)
    return str((data or {}).get("secret") or "")


def _delete_secret(tenant_id: str, name: str) -> None:
    from motet_sdk.vault_ids import webhook_secret_id

    from motet.core.security.system_principals import SYSTEM_PRINCIPAL_VAULT_CLIENT

    client = _vault()
    client.vault_service.delete_credential(webhook_secret_id(name), SYSTEM_PRINCIPAL_VAULT_CLIENT, tenant_id=tenant_id)
    client._evict_credential_entries(webhook_secret_id(name))


def _new_secret(supplied: Optional[str]) -> Tuple[str, bool]:
    """(the secret, whether the platform generated it)."""
    text = str(supplied or "").strip()
    if text:
        if len(text) < 16:
            raise WebhookSourceError("a signing secret is at least 16 characters")
        return text, False
    return "whsec_" + secrets.token_urlsafe(32), True


def create_source(redis: Any, tenant_id: str, name: str, *, kind: str, description: str = "", secret: str = "",
                  project_id: str = DEFAULT_PROJECT_ID, by: str = "") -> Tuple[Dict[str, Any], Optional[str]]:
    """Register a source; (its record, the secret when the platform generated it).

    ``project_id`` is where its deliveries' handlers run; the caller checks
    that the tenant has it (the API refuses one that is not active).
    """
    from motet_sdk.webhooks import SOURCE_KINDS, source_name_problem
    from motet.core.tenancy.tenant_registry import TenantValidationError, validate_catalog_id

    problem = source_name_problem(name)
    if problem:
        raise WebhookSourceError(problem)
    if kind not in SOURCE_KINDS:
        raise WebhookSourceError(f"kind is one of {', '.join(SOURCE_KINDS)}")
    try:
        project = validate_catalog_id(project_id or DEFAULT_PROJECT_ID, field_name="project_id")
    except TenantValidationError as exc:
        raise WebhookSourceError(str(exc)) from None
    if get_source(redis, tenant_id, name) is not None:
        raise WebhookSourceError(f"the tenant already has a webhook source {name!r}", status=409)
    value, generated = _new_secret(secret)
    _store_secret(tenant_id, name, value)
    now = time.time()
    record = {"name": name, "kind": kind, "project_id": project, "description": str(description or "")[:500],
              "enabled": True, "created_at": now, "created_by": by, "secret_set_at": now}
    _write_source(redis, tenant_id, record)
    logger.info("webhook_source_created", tenant_id=tenant_id, source=name, kind=kind, project_id=project, by=by,
                generated=generated)
    return record, value if generated else None


def rotate_secret(redis: Any, tenant_id: str, name: str, *, secret: str = "", by: str = "") -> Tuple[Dict[str, Any], Optional[str]]:
    """Set a new signing secret; (the record, the secret when generated). The old one stops verifying at once."""
    record = get_source(redis, tenant_id, name)
    if record is None:
        raise WebhookSourceError(f"no webhook source {name!r}", status=404)
    value, generated = _new_secret(secret)
    _store_secret(tenant_id, name, value)
    record = {**record, "secret_set_at": time.time(), "secret_set_by": by}
    _write_source(redis, tenant_id, record)
    logger.info("webhook_secret_rotated", tenant_id=tenant_id, source=name, by=by, generated=generated)
    return record, value if generated else None


def set_enabled(redis: Any, tenant_id: str, name: str, enabled: bool, *, by: str = "") -> Dict[str, Any]:
    record = get_source(redis, tenant_id, name)
    if record is None:
        raise WebhookSourceError(f"no webhook source {name!r}", status=404)
    record = {**record, "enabled": bool(enabled), "changed_at": time.time(), "changed_by": by}
    _write_source(redis, tenant_id, record)
    logger.info("webhook_source_enabled" if enabled else "webhook_source_disabled", tenant_id=tenant_id,
                source=name, by=by)
    return record


def delete_source(redis: Any, tenant_id: str, name: str, *, by: str = "") -> bool:
    from motet.core.records import change_log

    if get_source(redis, tenant_id, name) is None:
        return False
    _delete_secret(tenant_id, name)
    pipe = redis.pipeline()
    pipe.hdel(sources_key(tenant_id), name)
    change_log.delete(pipe, tenant_id, SOURCES_LOGICAL, family=CHANGE_FAMILY, member=name, kind=change_log.KIND_FIELD)
    pipe.delete(stats_key(tenant_id, name))
    pipe.execute()
    logger.info("webhook_source_deleted", tenant_id=tenant_id, source=name, by=by)
    return True


# --- receiving ---


def _count(redis: Any, tenant_id: str, name: str, field: str, **fields: Any) -> None:
    pipe = redis.pipeline()
    pipe.hincrby(stats_key(tenant_id, name), field, 1)
    if fields:
        pipe.hset(stats_key(tenant_id, name), mapping={k: v for k, v in fields.items() if v is not None})
    pipe.execute()


def _payload(body: bytes) -> Any:
    try:
        return json.loads(body.decode("utf-8")) if body else None
    except (UnicodeDecodeError, ValueError):
        return body.decode("utf-8", errors="replace")


def receive(redis: Any, tenant_id: str, name: str, headers: Mapping[str, Any], body: bytes, *,
            authenticated_by: str = "", now: Optional[float] = None) -> Dict[str, Any]:
    """Check one request for source ``name`` and append it to the tenant's stream; what was done.

    ``authenticated_by`` names the service account or tenant admin whose
    token the API verified; such a request carries no signature. Raises
    ``WebhookRefused`` (with the HTTP status) for a request it does not take.
    """
    from motet_sdk.events import stamp_provenance
    from motet_sdk.webhooks import WebhookRefused, unsigned, verify, webhook_kind

    moment = time.time() if now is None else float(now)
    record = get_source(redis, tenant_id, name)
    if record is None or not record.get("enabled", True):
        raise WebhookRefused("no such webhook source", status=404)
    if len(body) > max_bytes():
        _count(redis, tenant_id, name, "refused", last_refusal="too large")
        raise WebhookRefused(f"the body is over {max_bytes()} bytes", status=413)
    minute = rate_key(tenant_id, name, int(moment // 60))
    if int(redis.incr(minute) or 0) > per_minute():
        _count(redis, tenant_id, name, "refused", last_refusal="rate")
        raise WebhookRefused(f"the source is past {per_minute()} requests a minute", status=429)
    redis.expire(minute, 120)
    kind = str(record.get("kind") or "generic")
    try:
        verified = unsigned(kind, headers, body) if authenticated_by else verify(
            kind, _read_secret(tenant_id, name), headers, body, now=moment)
    except WebhookRefused as exc:
        _count(redis, tenant_id, name, "refused", last_refusal=exc.reason[:200], last_refused_at=moment)
        logger.warning("webhook_refused", tenant_id=tenant_id, source=name, reason=exc.reason, status=exc.status)
        raise
    if not redis.set(seen_key(tenant_id, name, verified.delivery_id), "1", nx=True, ex=SEEN_SECONDS):
        _count(redis, tenant_id, name, "duplicates")
        return {"accepted": False, "duplicate": True, "delivery_id": verified.delivery_id}
    kind_name = webhook_kind(name, verified.event_type)
    event = stamp_provenance(
        {"kind": kind_name, "source": "webhook", "timestamp": datetime.fromtimestamp(moment, timezone.utc).isoformat(),
         "data": {"source": name, "type": verified.event_type, "delivery_id": verified.delivery_id,
                  "received_at": datetime.fromtimestamp(moment, timezone.utc).isoformat(), "payload": _payload(body),
                  "tenant_id": tenant_id},
         "tags": ["webhook"], "metadata": {}},
        publisher="webhook", principal_id=authenticated_by, tenant_id=tenant_id,
        project_id=source_project(record), depth=0,
    )
    # The same delivery is the same event, however often the sender retries it.
    event["event_id"] = uuid.uuid5(uuid.NAMESPACE_URL, f"motet:webhook:{tenant_id}:{name}:{verified.delivery_id}").hex
    redis.xadd(keys.stream_key(tenant_id), {"tenant_id": tenant_id, "event": json.dumps(event, default=str)},
               maxlen=keys.stream_maxlen(), approximate=True)
    _count(redis, tenant_id, name, "accepted", last_received_at=moment, last_type=verified.event_type)
    logger.info("webhook_received", tenant_id=tenant_id, source=name, kind=kind_name, delivery_id=verified.delivery_id,
                bytes=len(body), authenticated_by=authenticated_by or None)
    return {"accepted": True, "kind": kind_name, "event_id": event["event_id"], "delivery_id": verified.delivery_id}


__all__ = [
    "WebhookSourceError",
    "create_source",
    "delete_source",
    "get_source",
    "list_sources",
    "max_bytes",
    "per_minute",
    "receive",
    "rotate_secret",
    "set_enabled",
    "source_project",
]
