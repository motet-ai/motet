"""
Motet - Stored-Data Migration 0021 Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-21

Description:
    Unit tests for migration 0021: an artifact with a chunk from an earlier
    version of any built-in preparation strategy (text, DOCX, office) is
    queued for reindex as its owner; current chunks and chunks of a
    registered strategy are left alone.

Dependencies:
    - tests.fixtures.memory_redis.MemoryRedis as the Valkey stand-in
    - motet.core.data_migrations.m0021_rechunk_builtin_strategies under test

Usage:
    pytest tests/unit/core/data_migrations/test_m0021_rechunk_builtin_strategies.py

Notes:
    - The reindex itself is the platform drain's work and is tested with the queue.
"""

from __future__ import annotations

import pytest

from motet.core.data_migrations import REGISTRY
from motet.core.data_migrations import m0021_rechunk_builtin_strategies as migration
from motet.core.data_migrations.base import MigrationContext
from motet.core.rag.reindex_queue import queue_key
from tests.fixtures.memory_redis import MemoryRedis

pytestmark = pytest.mark.unit


def _row(redis: MemoryRedis, source: str, strategy: str, version: str) -> None:
    redis.hset(f"acme:artifact_chunk:acme:{source}:{strategy}:0", mapping={
        "source_artifact_id": source, "principal_id": "ada", "project_id": "default", "prep_strategy_id": strategy,
        "prep_strategy_version": version, "_envelope": "x", "tenant_id": "acme"})


def test_an_artifact_from_an_earlier_builtin_strategy_is_queued() -> None:
    versions = migration.builtin_strategy_versions()
    redis = MemoryRedis()
    _row(redis, "old-docx", "docx_structured", "1.0.0")
    _row(redis, "old-pdf", "office_document", "1.0.0")
    _row(redis, "old-text", "text_default", "1.2.0")
    _row(redis, "new-docx", "docx_structured", versions["docx_structured"])
    _row(redis, "plugin", "bundle_strategy", "0.1.0")
    ctx = MigrationContext(redis=redis, redis_binary=redis, encryption_service=object())

    [report] = migration.run(ctx, apply=True)

    assert report["status"] == "queued" and report["queued"] == 3 and report["current"] == 2
    assert set(redis.hkeys(queue_key("acme"))) == {"old-docx", "old-pdf", "old-text"}


def test_it_is_registered_after_0020() -> None:
    ids = [m.id for m in REGISTRY]
    assert ids.index(migration.MIGRATION_ID) == ids.index("0020_discovery_catalog_model") + 1
