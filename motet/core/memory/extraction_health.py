"""
Motet - Memory extraction health: model failures in a row, per organization

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-12

Description:
    Background extraction and summaries fail quietly from a person's point
    of view: the reply is already sent. This keeps one small hash per
    organization so the failure is visible without reading logs:
    ``{tenant}:memory:extraction_health`` with

    - ``consecutive_failures``: model calls that failed since the last one
      that answered (reset to 0 by an answer, even a refusal);
    - ``failures_total``: failed calls while the hash lived;
    - ``last_failure_at`` / ``last_error_code`` (``provider_billing``,
      ``provider_auth``, ``model_call_failed`` ...);
    - ``last_success_at``.

    Only codes and times are stored, never the provider's message (it can
    echo request text); the message is in the ``memory_extraction_failed``
    log line. ``extraction_health`` reads it back with ``failing`` true
    from ``FAILING_AFTER`` failures in a row.

Dependencies:
    - motet.core.distributed.tenant_keys: the tenant's key
    - motet.core.distributed.redis_manager: the portal Valkey client (seat or platform)

Usage:
    from motet.core.memory.extraction_health import (
        extraction_health, record_model_failure, record_model_success,
    )

    streak = record_model_failure("acme", "provider_billing")
    record_model_success("acme")
    extraction_health("acme")   # {"consecutive_failures": 0, "failing": False, ...}

Notes:
    - The hash expires ``HEALTH_TTL_SECONDS`` (30 days) after its last
      write, so an organization that stopped using memory reads as healthy.
    - ``record_model_failure`` logs ``memory_extraction_failing`` once per
      streak, when it reaches ``FAILING_AFTER``.
    - Callers treat a Valkey error here as a warning: health is a signal,
      never a reason to fail the extraction command.
"""

from __future__ import annotations

import time
from typing import Any, Dict, Optional

import structlog

from motet.core.distributed.tenant_keys import tenant_key

logger = structlog.get_logger(__name__)

FAILING_AFTER = 3
HEALTH_TTL_SECONDS = 30 * 24 * 3600


def health_key(tenant_id: str) -> str:
    """``{tenant}:memory:extraction_health``."""
    return tenant_key(tenant_id, "memory:extraction_health")


def _redis() -> Any:
    from motet.core.distributed.redis_manager import get_portal_redis_client, get_sync_redis_client

    return get_portal_redis_client("memory_extraction_health",
                                   sync_client=get_sync_redis_client("memory_extraction_health"))


def record_model_failure(tenant_id: str, code: str, *, redis: Any = None) -> int:
    """Count one failed extraction or summary model call; the failures in a row, this one included."""
    client = redis or _redis()
    key = health_key(tenant_id)
    pipe = client.pipeline()
    pipe.hincrby(key, "consecutive_failures", 1)
    pipe.hincrby(key, "failures_total", 1)
    pipe.hset(key, mapping={"last_failure_at": f"{time.time():.3f}", "last_error_code": str(code or "")})
    pipe.expire(key, HEALTH_TTL_SECONDS)
    streak = int(pipe.execute()[0])
    if streak == FAILING_AFTER:
        logger.warning("memory_extraction_failing", tenant_id=tenant_id, consecutive_failures=streak,
                       error_code=code)
    return streak


def record_model_success(tenant_id: str, *, redis: Any = None) -> None:
    """The model answered: the streak ends."""
    client = redis or _redis()
    key = health_key(tenant_id)
    pipe = client.pipeline()
    pipe.hset(key, mapping={"consecutive_failures": 0, "last_success_at": f"{time.time():.3f}"})
    pipe.expire(key, HEALTH_TTL_SECONDS)
    pipe.execute()


def _text(raw: Any) -> Optional[str]:
    if raw is None:
        return None
    return raw.decode() if isinstance(raw, (bytes, bytearray)) else str(raw)


def _number(raw: Any) -> Optional[float]:
    try:
        return float(_text(raw)) if raw is not None else None
    except ValueError:
        return None


def extraction_health(tenant_id: str, *, redis: Any = None) -> Dict[str, Any]:
    """The organization's extraction health: the streak, totals, last failure and success, and ``failing``."""
    raw = (redis or _redis()).hgetall(health_key(tenant_id)) or {}
    row = {_text(k): v for k, v in raw.items()}
    streak = int(_number(row.get("consecutive_failures")) or 0)
    return {
        "consecutive_failures": streak,
        "failures_total": int(_number(row.get("failures_total")) or 0),
        "last_failure_at": _number(row.get("last_failure_at")),
        "last_error_code": _text(row.get("last_error_code")) or None,
        "last_success_at": _number(row.get("last_success_at")),
        "failing": streak >= FAILING_AFTER,
    }


__all__ = [
    "FAILING_AFTER", "HEALTH_TTL_SECONDS", "extraction_health", "health_key", "record_model_failure",
    "record_model_success",
]
