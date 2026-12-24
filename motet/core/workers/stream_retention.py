"""
Motet - Command stream retention: transport forgets what it carried

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-21

Description:
    Taskiq keeps every command envelope on its streams (``worker.{id}``
    and ``command_processing``) after it is acknowledged, in plaintext and
    readable by anything holding the Redis credential. The command audit
    record is the history now, so transport keeps only a recent window:
    ``trim_command_streams`` removes entries older than
    ``MOTET_COMMAND_STREAM_RETENTION_SECONDS`` (default 24 hours, never
    below one hour) with ``XTRIM MINID``. Age, not length, decides: a
    worker's backlog of recent commands is never cut, while anything past
    the window is long dead (the broker reclaims an unacknowledged entry
    after ten minutes).

    The platform worker runs it every ten minutes (``imf.streams.trim``),
    and only where it also ingests the audit record: a stack without the
    audit record keeps its streams, which are then its only history.

Dependencies:
    - motet.core.distributed.redis_manager: the sync client (SCAN, XTRIM)
    - motet.core.audit.ingest: whether this worker ingests the audit record

Usage:
    from motet.core.workers.stream_retention import trim_command_streams
    report = trim_command_streams()

Notes:
    - Trimming is approximate (``~``): Valkey removes whole macro-nodes,
      so a few entries just past the window may stay until the next run,
      and at most ~10,000 entries per call, so a stream far behind is
      trimmed in batches (up to 200 a run).
    - Streams are found with SCAN (type stream, ``worker.*`` and a tenant's ``*:worker.*``) plus
      ``command_processing``; empty streams keep their consumer groups.
    - A tenant whose Valkey sleeps, or falls asleep during the run, is passed
      over: its streams are trimmed by a run that finds it awake.
"""

from __future__ import annotations

from motet.core.utils.redis_decode import redis_text
import time
from typing import Any, Dict, Optional

import structlog

from motet.core.utils.env import env_int

logger = structlog.get_logger(__name__)

DEFAULT_RETENTION_SECONDS = 86400
MIN_RETENTION_SECONDS = 3600
SHARED_QUEUES = ("command_processing",)
# A batch this large means the per-call limit was hit and more may be past the window.
BATCH_FULL = 5000
MAX_BATCHES_PER_STREAM = 200
# A blank or platform worker's stream (a tenant's seat's is ``{tenant}:worker.*``, per tenant).
PLATFORM_WORKER_QUEUE_PATTERN = "worker.*"


def retention_seconds() -> int:
    return max(MIN_RETENTION_SECONDS, env_int("MOTET_COMMAND_STREAM_RETENTION_SECONDS", DEFAULT_RETENTION_SECONDS))


def trim_command_streams(*, redis: Any = None, now: Optional[float] = None,
                         require_audit: bool = True) -> Dict[str, Any]:
    """Drop command stream entries older than the retention window; what was removed, by stream."""
    if require_audit:
        from motet.core.audit.ingest import audit_database_url

        if not audit_database_url():
            return {"status": "skipped", "reason": "this worker does not ingest the audit record"}
    if redis is None:
        from motet.core.distributed.redis_manager import get_sync_redis_client

        redis = get_sync_redis_client("stream_retention")
    window = retention_seconds()
    cutoff_ms = int(((time.time() if now is None else now) - window) * 1000)
    from motet.core.distributed.tenant_valkey_sleep import skipped_tenant
    from motet.core.tenancy.tenant_projection import scan_each_tenant

    keys = {redis_text(k) for k in redis.scan_iter(match=PLATFORM_WORKER_QUEUE_PATTERN, _type="stream", count=500)}
    keys.update(redis_text(k) for k in scan_each_tenant(redis, "worker.*", count=500, _type="stream"))
    keys.update(k for k in SHARED_QUEUES if redis.exists(k))
    removed: Dict[str, int] = {}
    for key in sorted(keys):
        # An approximate XTRIM removes at most ~10,000 entries per call
        # (100 x stream-node-max-entries), so a stream far behind the
        # window is caught up in batches; each call stays short.
        count = 0
        try:
            for _ in range(MAX_BATCHES_PER_STREAM):
                batch = int(redis.xtrim(key, minid=f"{cutoff_ms}-0", approximate=True) or 0)
                count += batch
                if batch < BATCH_FULL:
                    break
        except Exception as exc:
            # A tenant that fell asleep since the scan is trimmed on a later run; the others go on.
            if not skipped_tenant(exc, what="command stream trim", tenant_id=key.split(":", 1)[0]):
                raise
        if count:
            removed[key] = count
    total = sum(removed.values())
    if total:
        logger.info("command_streams_trimmed", streams=len(removed), entries=total, retention_seconds=window)
    return {"status": "success", "streams": len(keys), "removed": removed, "total": total, "retention_seconds": window}


__all__ = ["DEFAULT_RETENTION_SECONDS", "MIN_RETENTION_SECONDS", "retention_seconds", "trim_command_streams"]
