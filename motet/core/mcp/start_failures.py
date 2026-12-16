"""
Motet - MCP servers that could not start

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-16

Description:
    The organization's record of MCP server instances that did not start or
    stopped for good: what a server's status reads when nobody is waiting on
    the call that failed. One hash per server in the tenant's Valkey
    (``{tenant}:mcp:start_failed:{server}``), one field per instance (an
    instance key), each ``{"at": <Unix seconds>, "error": <short text>}``.

    A worker writes it where it learns of the failure: the ensure of the
    server's seat or the seat's answer to ``spawn`` failed
    (``stream_link_client.ensure_stream_link``), or the seat appended an
    ``error`` event to the instance's event stream (its server stopped and
    was not restarted). The same worker clears an instance's field when the
    instance starts or restarts. ``server_control.server_statuses`` reads it
    for Manage and the health check.

Dependencies:
    - motet.core.distributed.redis_manager: the tenant's Valkey client, portal-aware (it awaits the worker's
      loop inside a command)
    - motet.core.distributed.tenant_keys: the tenant's key prefix

Usage:
    record_failed_start("acme", "weather", "weather:acme", "weather did not start: exit 1")
    failed_starts("acme", ["weather"])   # {"weather": [{"instance_key": ..., "at": ..., "error": ...}]}
    clear_failed_start("acme", "weather", "weather:acme")

Notes:
    - The error is the seat's text, which can carry the end of a third
      party's error output: it is cut to ``ERROR_MAX_CHARS`` here and shown
      to the organization's admins only.
    - Writing and clearing never raise into the call that noticed: a record
      that could not be written is logged at warning level.
    - A server's hash expires ``RECORD_TTL_SECONDS`` after its last write,
      so a failure nobody cleared does not mark a server for ever.
"""

from __future__ import annotations

import json
import time
from typing import Any, Dict, Iterable, List, Optional

import structlog

from motet.core.distributed.tenant_keys import tenant_key

logger = structlog.get_logger(__name__)

_CLIENT_ID = "mcp_start_failures"
ERROR_MAX_CHARS = 500
RECORD_TTL_SECONDS = 7 * 86400


def start_failed_key(tenant_id: str, service_id: str) -> str:
    """The tenant's hash of ``service_id``'s instances that did not start."""
    return tenant_key(tenant_id, f"mcp:start_failed:{service_id}")


def _client(redis_client: Any = None) -> Any:
    if redis_client is not None:
        return redis_client
    # Portal-aware: a worker calls this inside a command, where a sync client would stall its loop.
    from motet.core.distributed.redis_manager import get_portal_redis_client

    return get_portal_redis_client(_CLIENT_ID)


def record_failed_start(tenant_id: str, service_id: str, instance_key: str, error: Any, *,
                        redis_client: Any = None) -> None:
    """Record that one instance of ``service_id`` did not start (or stopped for good), with a short reason."""
    text = " ".join(str(error or "").split())[:ERROR_MAX_CHARS]
    try:
        key = start_failed_key(tenant_id, service_id)
        pipe = _client(redis_client).pipeline(transaction=False)
        pipe.hset(key, instance_key, json.dumps({"at": time.time(), "error": text}))
        pipe.expire(key, RECORD_TTL_SECONDS)
        pipe.execute()
    except Exception as exc:
        logger.warning("mcp_start_failure_not_recorded", tenant_id=tenant_id, service_id=service_id,
                       instance_key=instance_key, error=str(exc), error_type=type(exc).__name__)


def clear_failed_start(tenant_id: str, service_id: str, instance_key: Optional[str] = None, *,
                       redis_client: Any = None) -> None:
    """Forget one instance's failure (it serves again), or every instance's when none is named."""
    try:
        key = start_failed_key(tenant_id, service_id)
        if instance_key is None:
            _client(redis_client).delete(key)
        else:
            _client(redis_client).hdel(key, instance_key)
    except Exception as exc:
        logger.warning("mcp_start_failure_not_cleared", tenant_id=tenant_id, service_id=service_id,
                       instance_key=instance_key, error=str(exc), error_type=type(exc).__name__)


def failed_starts(tenant_id: str, service_ids: Iterable[str], *,
                  redis_client: Any = None) -> Dict[str, List[Dict[str, Any]]]:
    """Each named server's instances that did not start, newest first; a server with none is left out."""
    ids = list(service_ids)
    if not ids:
        return {}
    pipe = _client(redis_client).pipeline(transaction=False)
    for service_id in ids:
        pipe.hgetall(start_failed_key(tenant_id, service_id))
    found: Dict[str, List[Dict[str, Any]]] = {}
    for service_id, raw in zip(ids, pipe.execute()):
        rows: List[Dict[str, Any]] = []
        for field, value in (raw or {}).items():
            try:
                record = json.loads(value)
            except (TypeError, ValueError):
                continue
            rows.append({"instance_key": field.decode() if isinstance(field, bytes) else str(field),
                         "at": float(record.get("at") or 0.0), "error": str(record.get("error") or "")})
        if rows:
            found[service_id] = sorted(rows, key=lambda row: row["at"], reverse=True)
    return found


__all__ = ["ERROR_MAX_CHARS", "RECORD_TTL_SECONDS", "clear_failed_start", "failed_starts", "record_failed_start",
           "start_failed_key"]
