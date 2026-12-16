"""
Motet - Projection reconcile throttle tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-04

Description:
    ``reconcile_projection`` runs a full pass at most every
    ``FULL_PASS_SECONDS`` per family across all platform members. The clock
    is the time stamp in the family's shared sentinel key, so a member that
    has never run a pass still skips when another member ran one recently.

Dependencies:
    - tests.fixtures.memory_redis.MemoryRedis: in-process Valkey stand-in
    - motet.core.records.cache: reconcile under test

Usage:
    pytest tests/unit/core/test_records_projection_reconcile.py -q

Notes:
    - A "member" here is just a fresh call; the shared state is the sentinel.
"""

import time
from typing import List, Tuple

from motet.core.records import cache
from tests.fixtures.memory_redis import MemoryRedis


def _reconcile(redis: MemoryRedis, calls: List[str], label: str = "fam") -> dict:
    def revisions() -> List[Tuple[str, int]]:
        calls.append("revisions")
        return []

    return cache.reconcile_projection(
        redis,
        label=label,
        sentinel_key=f"sentinel:{label}",
        revisions=revisions,
        revision_key=lambda owner: f"rev:{owner}",
        rebuild=lambda owner: True,
    )


def test_a_pass_by_another_member_is_honoured() -> None:
    redis = MemoryRedis()
    # Another platform member finished a pass a few seconds ago.
    redis.set("sentinel:fam-a", str(int(time.time()) - 5))
    calls: List[str] = []
    assert _reconcile(redis, calls, "fam-a") == {"status": "skipped"}
    assert calls == []


def test_a_stale_sentinel_runs_a_pass_and_restamps_it() -> None:
    redis = MemoryRedis()
    redis.set("sentinel:fam-b", str(int(time.time()) - int(cache.FULL_PASS_SECONDS) - 5))
    calls: List[str] = []
    assert _reconcile(redis, calls, "fam-b")["status"] == "ok"
    assert calls == ["revisions"]
    assert int(redis.get("sentinel:fam-b")) >= int(time.time()) - 1
    # The pass it just wrote throttles the next caller.
    assert _reconcile(redis, calls, "fam-b") == {"status": "skipped"}


def test_a_missing_or_unreadable_sentinel_runs_a_pass() -> None:
    redis = MemoryRedis()
    calls: List[str] = []
    report = _reconcile(redis, calls, "fam-c")
    assert report["status"] == "ok" and report["after_flush"] is True
    redis.set("sentinel:fam-d", "not-a-time")
    assert _reconcile(redis, calls, "fam-d")["status"] == "ok"


def test_an_owner_with_no_tenant_valkey_is_not_projected(monkeypatch) -> None:
    """A record that still names a tenant that no longer exists: its owner has no Valkey and is left out."""
    from motet.core.distributed import plane_router

    monkeypatch.setattr(plane_router, "tenants_with_valkeys", lambda: {"acme"})
    rebuilt: List[str] = []
    report = cache.reconcile_projection(
        MemoryRedis(), label="fam-orphan", sentinel_key="sentinel:fam-orphan",
        revisions=lambda: [("acme", 1), ("gone", 1), ("platform", 1)],
        revision_key=lambda owner: f"{owner}:bundle_registry:gen",  # the platform's own is on the platform plane
        rebuild=lambda owner: rebuilt.append(owner) or True,
    )
    assert sorted(rebuilt) == ["acme", "platform"] and report["owners"] == 2
