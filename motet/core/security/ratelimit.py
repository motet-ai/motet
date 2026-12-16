"""
Motet - Rate Limiting Security

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-12

Description:
    API-boundary rate limiting with memory and Redis backends. Two tiers:

    - Per-client windows keyed by principal id / api key / client host
      (``motet:ratelimit:{client_id}:{window}``).
    - Tenant-aggregate windows keyed
      ``motet:ratelimit:tenant:{tenant_id}:{window}`` with the budget read
      from the tenant compute-domain record (``requests_per_minute``); a
      tenant with many principals is capped as a tenant. Domains without a
      request budget (or tenants without a domain) skip the aggregate check.

    Rate limiting protects the control plane; per-tenant throughput capacity
    is the tenant's worker pool (slots × workers), not this limiter.

Dependencies:
    - collections: Defaultdict and deque for the in-memory backend
    - fastapi: HTTP 429 exception type
    - redis: distributed window counters (connection reused per limiter)
    - motet.core.tenancy.tenant_domains: cached tenant budget lookups

Usage:
    from motet.core.security.ratelimit import RateLimiter

    limiter = RateLimiter(
        backend="redis",
        redis_url=DEFAULT_REDIS_URL,  # from motet.core.constants
        limit_per_minute=100,
    )

    limiter.check("client_id")          # per-principal / api-key window
    limiter.check_tenant("acme")        # tenant-aggregate window

Notes:
    - The Redis client is created once per limiter and reused across checks.
    - Redis errors fail open to the in-memory window and are logged
      (``ratelimit_redis_fallback``), never silently.
"""

from __future__ import annotations

from motet.core.distributed.tenant_keys import normalize_tenant_id
import time
from collections import defaultdict, deque
from typing import Any, Optional, cast

import structlog
from fastapi import HTTPException

logger = structlog.get_logger(__name__)


class RateLimiter:
    def __init__(self, *, backend: str = "memory", redis_url: Optional[str] = None, limit_per_minute: Optional[int] = None, window_seconds: int = 60) -> None:
        self.backend = backend
        self.redis_url = redis_url
        self.limit = limit_per_minute
        self.window = window_seconds
        self._request_log = defaultdict(deque)
        self._redis: Optional[Any] = None

    def _redis_client(self) -> Optional[Any]:
        """One reused connection pool per limiter (not one per request)."""
        if self.backend != "redis" or not self.redis_url:
            return None
        if self._redis is None:
            import redis

            self._redis = redis.Redis.from_url(self.redis_url)
        return self._redis

    def _check_window(self, key_suffix: str, limit: int, memory_key: str) -> None:
        """Enforce one fixed-window counter; Redis first, memory fallback."""
        now = time.time()
        r = None
        try:
            r = self._redis_client()
        except Exception as e:
            logger.warning("ratelimit_redis_fallback", error=str(e), key=key_suffix)
        if r is not None:
            try:
                from motet.core.distributed.tenant_keys import product_key

                key = product_key(f"ratelimit:{key_suffix}:{int(now // self.window)}")
                count = cast(int, r.incr(key))
                r.expire(key, self.window)
                if count > limit:
                    raise HTTPException(status_code=429, detail="rate limit exceeded")
                return
            except HTTPException:
                raise
            except Exception as e:
                # Fail open to the per-process window, loudly (a billed tenant
                # quota must not degrade silently).
                logger.warning("ratelimit_redis_fallback", error=str(e), key=key_suffix)
                self._redis = None
        dq = self._request_log[memory_key]
        while dq and now - dq[0] > self.window:
            dq.popleft()
        if len(dq) >= limit:
            raise HTTPException(status_code=429, detail="rate limit exceeded")
        dq.append(now)

    def check(self, client_id: str) -> None:
        """Per-client window (principal id, api key, or client host)."""
        if not self.limit:
            return
        self._check_window(client_id, int(self.limit), client_id)

    def check_tenant(self, tenant_id: Optional[str]) -> None:
        """
        Tenant-aggregate window.

        The budget comes from the tenant compute-domain record
        (``requests_per_minute``); tenants without a domain or without a
        budget are not aggregate-limited. Lookups are cached by the domain
        registry, so this is not a Redis round-trip per request.
        """
        tid = normalize_tenant_id(tenant_id)
        if not tid:
            return
        try:
            from motet.core.tenancy.tenant_domains import get_tenant_domain

            domain = get_tenant_domain(tid)
        except Exception as e:
            logger.warning("ratelimit_tenant_lookup_failed", tenant_id=tid, error=str(e))
            return
        budget = int(getattr(domain, "requests_per_minute", 0) or 0) if domain else 0
        if budget <= 0:
            return
        self._check_window(f"tenant:{tid}", budget, f"tenant:{tid}")


__all__ = ["RateLimiter"]
