"""
Motet - Connection health: which of an organization's connections need reconnecting

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-12

Description:
    A person's OAuth connection to a service (GitHub, Google, ...) is their
    token in the vault, sealed in their own row. When the provider refuses
    to refresh it, or a validation finds it no longer works, the person
    has to sign in to the service again. This module keeps one small,
    organization-wide index of those connections, so the organization's
    admin can see who needs to reconnect without opening anyone's tokens:
    ``{tenant}:connections:needs_reconnect``, a hash with one field per
    connection (service, project, person) and, as its value, when it
    started and why (the kind of failure, never a token or the provider's
    text).

    A person's lockbox token entry is marked in the same index. The field's
    first part is the entry's id (for a sign-in, the server's id), and its
    project part is the project of a project's own entry or
    ``lockbox.ALL_PROJECTS`` for an entry that serves every project.

    The token code writes it: ``mark_needs_reconnect`` when a refresh is
    refused or a validation fails, ``clear`` when new tokens are stored or
    the tokens are deleted. The lockbox marks a token entry whose check
    the provider answers 401 (``check_failed``) and an entry used after
    its expiry (``expired``), and clears it when a new token is saved or
    the entry is removed. ``needs_reconnect`` lists an organization's
    entries for Manage and ``motet``; ``marked`` answers one.

Dependencies:
    - motet.core.distributed.redis_manager: the portal-aware client
    - motet.core.distributed.tenant_keys: the organization's key

Usage:
    from motet.core.security import connection_health as health

    health.mark_needs_reconnect("acme", "github", "default", "ada", reason="refresh_refused")
    health.clear("acme", "github", "default", "ada")
    health.needs_reconnect("acme")   # [{"server_id", "project_id", "principal_id", "since", "reason"}]
    health.marked("acme", "github", "default", "ada")   # {"since", "reason"} or None

Notes:
    - Valkey only: after a Valkey loss the index is empty until a
      connection fails again (at that person's next call). A missed entry
      makes the admin late, never wrong about anyone's token.
    - Writes never raise: a token store or refresh does not fail because
      the index could not be written. Reads raise when Valkey cannot be
      read.
"""

from __future__ import annotations

import json
import time
from typing import Any, Dict, List, Optional

import structlog

from motet.core.distributed.tenant_keys import normalize_tenant_id, tenant_key

logger = structlog.get_logger(__name__)

LOGICAL_KEY = "connections:needs_reconnect"
CLIENT_ID = "connection_health"
_SEP = "\x1f"

#: Why a connection needs reconnecting.
REASON_REFRESH_REFUSED = "refresh_refused"
REASON_VALIDATION_FAILED = "validation_failed"
#: A lockbox token entry's check, which the provider answered 401.
REASON_CHECK_FAILED = "check_failed"
#: An entry used after the expiry its provider reported.
REASON_EXPIRED = "expired"


def _key(tenant_id: str) -> str:
    return tenant_key(tenant_id, LOGICAL_KEY)


def _field(server_id: str, project_id: str, principal_id: str) -> str:
    return _SEP.join((server_id, project_id or "default", principal_id))


def _client(redis: Optional[Any]) -> Any:
    if redis is not None:
        return redis
    from motet.core.distributed.redis_manager import get_portal_redis_client

    return get_portal_redis_client(CLIENT_ID)


def mark_needs_reconnect(tenant_id: Optional[str], server_id: str, project_id: Optional[str],
                         principal_id: Optional[str], *, reason: str, redis: Optional[Any] = None) -> None:
    """Note that a person's connection to ``server_id`` needs reconnecting; keeps the first time. Never raises."""
    tenant = normalize_tenant_id(tenant_id)
    if not tenant or not server_id or not principal_id:
        return
    try:
        client = _client(redis)
        client.hsetnx(_key(tenant), _field(server_id, project_id or "", principal_id),
                      json.dumps({"since": time.time(), "reason": reason}))
    except Exception as exc:
        logger.warning("connection_health_mark_failed", tenant_id=tenant, server_id=server_id, error=str(exc),
                       error_type=type(exc).__name__)


def clear(tenant_id: Optional[str], server_id: str, project_id: Optional[str], principal_id: Optional[str], *,
          redis: Optional[Any] = None) -> None:
    """The connection works again (new tokens) or is gone (deleted). Never raises."""
    tenant = normalize_tenant_id(tenant_id)
    if not tenant or not server_id or not principal_id:
        return
    try:
        _client(redis).hdel(_key(tenant), _field(server_id, project_id or "", principal_id))
    except Exception as exc:
        logger.warning("connection_health_clear_failed", tenant_id=tenant, server_id=server_id, error=str(exc),
                       error_type=type(exc).__name__)


def marked(tenant_id: Optional[str], server_id: str, project_id: Optional[str], principal_id: Optional[str], *,
           redis: Optional[Any] = None) -> Optional[Dict[str, Any]]:
    """One connection's mark (``since``, ``reason``), or None when it is not marked. Raises when Valkey cannot be read."""
    from motet.core.utils.redis_decode import redis_text

    tenant = normalize_tenant_id(tenant_id)
    if not tenant or not server_id or not principal_id:
        return None
    raw = _client(redis).hget(_key(tenant), _field(server_id, project_id or "", principal_id))
    if raw is None:
        return None
    try:
        meta = json.loads(redis_text(raw))
    except (TypeError, ValueError):
        meta = {}
    return {"since": float(meta.get("since") or 0), "reason": str(meta.get("reason") or "")}


def needs_reconnect(tenant_id: str, *, redis: Optional[Any] = None) -> List[Dict[str, Any]]:
    """The organization's connections that need reconnecting, oldest first."""
    from motet.core.utils.redis_decode import redis_text

    tenant = normalize_tenant_id(tenant_id)
    if not tenant:
        return []
    raw = _client(redis).hgetall(_key(tenant)) or {}
    found: List[Dict[str, Any]] = []
    for field, value in raw.items():
        parts = redis_text(field).split(_SEP)
        if len(parts) != 3:
            continue
        try:
            meta = json.loads(redis_text(value))
        except (TypeError, ValueError):
            meta = {}
        found.append({"server_id": parts[0], "project_id": parts[1], "principal_id": parts[2],
                      "since": float(meta.get("since") or 0), "reason": str(meta.get("reason") or "")})
    return sorted(found, key=lambda e: (e["since"], e["server_id"], e["principal_id"]))


__all__ = [
    "LOGICAL_KEY", "REASON_CHECK_FAILED", "REASON_EXPIRED", "REASON_REFRESH_REFUSED", "REASON_VALIDATION_FAILED",
    "clear", "mark_needs_reconnect", "marked", "needs_reconnect",
]
