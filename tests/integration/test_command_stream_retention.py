"""
Motet - Command Stream Retention Integration Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-09-25

Description:
    On real Valkey, trimming a worker's command stream by age removes the
    entries older than the retention window and keeps every recent one,
    including a recent entry still pending (delivered, not acknowledged)
    in the consumer group.

Dependencies:
    - Valkey at MOTET_REDIS_URL (the Docker test stack)
    - motet.core.workers.stream_retention

Usage:
    docker-compose -f tests/docker-compose.test.yml run --rm test-runner \\
        python -m pytest tests/integration/test_command_stream_retention.py -q

Notes:
    - Trimming is approximate, so the test writes hundreds of old entries
      (whole macro-nodes) and checks most are gone, all recent ones stay.
"""

from __future__ import annotations

import time
import uuid

import pytest

pytestmark = [pytest.mark.integration, pytest.mark.requires_redis]


def test_old_entries_go_and_recent_and_pending_ones_stay() -> None:
    from motet.core.distributed.redis_manager import get_sync_redis_client
    from motet.core.workers.stream_retention import trim_command_streams

    redis = get_sync_redis_client("stream_retention_it")
    key = f"worker.it-{uuid.uuid4().hex[:8]}"
    now_ms = int(time.time() * 1000)
    old_ms = now_ms - 3 * 86400 * 1000
    try:
        for i in range(400):
            redis.xadd(key, {"data": "old"}, id=f"{old_ms}-{i}")
        redis.xgroup_create(key, "motet", id="0")
        recent_ids = [redis.xadd(key, {"data": f"new{i}"}) for i in range(5)]
        delivered = redis.xreadgroup("motet", "w1", {key: ">"}, count=1000)  # all delivered, none acknowledged
        assert len(delivered[0][1]) == 405

        report = trim_command_streams(redis=redis, require_audit=False)
        assert report["removed"].get(key, 0) >= 300

        remaining = [entry_id.decode() if isinstance(entry_id, bytes) else entry_id
                     for entry_id, _ in redis.xrange(key)]
        for recent in recent_ids:
            assert (recent.decode() if isinstance(recent, bytes) else recent) in remaining
        assert redis.xpending(key, "motet")["pending"] >= 5  # the group and its recent pending entries survive
    finally:
        redis.delete(key)
