"""
Motet - Migration 0022 Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-23

Description:
    Unit tests for migration 0022: artifacts chunked by the text strategy
    before 1.4.0 or the office strategy before 1.2.0 are queued for
    reindex; current ones are not; it runs after 0021.

Dependencies:
    - tests.fixtures.memory_redis.MemoryRedis for the chunk rows and the queue
    - motet.core.data_migrations.m0022_rechunk_page_numbers under test

Usage:
    pytest tests/unit/core/data_migrations/test_m0022_rechunk_page_numbers.py -q

Notes:
    - Rows carry only the fields the scan reads.
"""

from __future__ import annotations

import pytest

from motet.core.data_migrations import REGISTRY
from motet.core.data_migrations import m0022_rechunk_page_numbers as migration
from motet.core.data_migrations.base import MigrationContext
from motet.core.rag.reindex_queue import queue_key
from tests.fixtures.memory_redis import MemoryRedis

pytestmark = pytest.mark.unit


def _row(redis: MemoryRedis, source: str, strategy: str, version: str) -> None:
    redis.hset(f"acme:artifact_chunk:acme:{source}:{strategy}:0", mapping={
        "source_artifact_id": source, "principal_id": "ada", "project_id": "default", "prep_strategy_id": strategy,
        "prep_strategy_version": version, "_envelope": "x", "tenant_id": "acme"})


def test_artifacts_chunked_before_the_page_fix_are_queued() -> None:
    redis = MemoryRedis()
    _row(redis, "pdf", "office_document", "1.1.0")
    _row(redis, "text", "text_default", "1.3.0")
    _row(redis, "new-text", "text_default", "1.4.0")
    _row(redis, "new-pdf", "office_document", "1.2.0")
    ctx = MigrationContext(redis=redis, redis_binary=redis, encryption_service=object())

    [report] = migration.run(ctx, apply=True)

    assert report["queued"] == 2 and report["current"] == 2
    assert set(redis.hkeys(queue_key("acme"))) == {"pdf", "text"}


def test_it_is_registered_after_0021() -> None:
    ids = [m.id for m in REGISTRY]
    assert ids.index(migration.MIGRATION_ID) == ids.index("0021_rechunk_builtin_strategies") + 1
