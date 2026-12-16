"""
Motet - Once Cache

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-03

Description:
    Allocate-once string cache keyed by a command id (or command:step).
    A resumable body re-enters from the top; minting a fresh uuid or
    isolated conversation on every slice would fork identity. The first
    allocation is stored under a tenant-prefixed logical key and returned
    unchanged on later slices. Slices of one command never run concurrently,
    so read-then-set is race-free.

Dependencies:
    - motet.core.distributed.tenant_keys: tenant-prefixed key placement
    - structlog: load/store failures

Usage:
    from motet.core.commands.once import (
        get_or_set_once_text, load_once_json, store_once_json,
    )

    run_id = get_or_set_once_text(
        motet.redis,
        f"cmd:wf_run:{motet.command_id}",
        lambda: f"wfrun-{uuid4().hex}",
        getattr(motet, "tenant_id", None),
        error_label="workflow_run_id_once",
    )

Notes:
    - Only bytes / str values count as a hit. Mock clients that return a
      MagicMock are treated as a miss so unit tests mint a fresh value.
    - TTL defaults to seven days (covers the 7200s workflow timeout plus slack).
    - The continuation journal is the replay store for child results. This
      cache is only for identities the same command minted on an earlier slice.
"""

from __future__ import annotations

import json
from typing import Any, Callable, Dict, Optional

import structlog

from motet.core.distributed.tenant_keys import tenant_or_platform_key

logger = structlog.get_logger(__name__)

DEFAULT_ONCE_TTL_SECONDS = 7 * 24 * 3600


def once_redis_key(logical: str, tenant_id: Optional[str] = None) -> str:
    """``logical`` under the command's tenant, the platform tenant's without one, as other command keys are."""
    return tenant_or_platform_key(tenant_id, logical)


def decode_once_text(raw: Any) -> Optional[str]:
    """Decode a Redis string value, or None when missing / not text."""
    if isinstance(raw, (bytes, bytearray)):
        text = raw.decode("utf-8", errors="replace").strip()
        return text or None
    if isinstance(raw, str):
        text = raw.strip()
        return text or None
    return None


def load_once_text(
    redis_client: Any,
    logical: str,
    tenant_id: Optional[str] = None,
    *,
    error_label: str,
) -> Optional[str]:
    """Return the cached string for ``logical``, or None on miss / failure."""
    getter = getattr(redis_client, "get", None)
    if not callable(getter):
        return None
    try:
        raw = getter(once_redis_key(logical, tenant_id))
    except Exception as exc:
        logger.warning(
            f"{error_label}_load_failed",
            logical=logical,
            error=str(exc),
            error_type=type(exc).__name__,
            exc_info=True,
        )
        return None
    return decode_once_text(raw)


def store_once_text(
    redis_client: Any,
    logical: str,
    value: str,
    tenant_id: Optional[str] = None,
    *,
    ttl_seconds: int = DEFAULT_ONCE_TTL_SECONDS,
    error_label: str,
    **log_extra: Any,
) -> None:
    """Persist ``value`` under ``logical``. Failures are logged, not raised."""
    setter = getattr(redis_client, "set", None)
    if not callable(setter):
        return
    try:
        setter(
            once_redis_key(logical, tenant_id),
            value,
            ex=ttl_seconds,
        )
    except Exception as exc:
        logger.warning(
            f"{error_label}_store_failed",
            logical=logical,
            error=str(exc),
            error_type=type(exc).__name__,
            exc_info=True,
            **log_extra,
        )


def get_or_set_once_text(
    redis_client: Any,
    logical: str,
    factory: Callable[[], str],
    tenant_id: Optional[str] = None,
    *,
    ttl_seconds: int = DEFAULT_ONCE_TTL_SECONDS,
    error_label: str,
) -> str:
    """Return the cached string, or ``factory()`` stored for later slices."""
    existing = load_once_text(
        redis_client, logical, tenant_id, error_label=error_label
    )
    if existing is not None:
        return existing
    value = factory()
    store_once_text(
        redis_client,
        logical,
        value,
        tenant_id,
        ttl_seconds=ttl_seconds,
        error_label=error_label,
    )
    return value


def load_once_json(
    redis_client: Any,
    logical: str,
    tenant_id: Optional[str] = None,
    *,
    error_label: str,
) -> Optional[Dict[str, Any]]:
    """Return a cached JSON object, or None on miss / invalid payload."""
    text = load_once_text(
        redis_client, logical, tenant_id, error_label=error_label
    )
    if not text:
        return None
    try:
        payload = json.loads(text)
    except (TypeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    return payload


def store_once_json(
    redis_client: Any,
    logical: str,
    value: Dict[str, Any],
    tenant_id: Optional[str] = None,
    *,
    ttl_seconds: int = DEFAULT_ONCE_TTL_SECONDS,
    error_label: str,
    **log_extra: Any,
) -> None:
    """Persist ``value`` as JSON under ``logical``."""
    store_once_text(
        redis_client,
        logical,
        json.dumps(value, ensure_ascii=True),
        tenant_id,
        ttl_seconds=ttl_seconds,
        error_label=error_label,
        **log_extra,
    )
