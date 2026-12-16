"""
Motet - A vault service on an in-memory Valkey, for unit tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-03

Description:
    Builds a ``DistributedVaultService`` whose Valkey is a ``MemoryRedis``
    (sync client, portal facade and the redis manager all pinned to it) and
    whose record is the test's (the unit conftest installs a fresh
    ``MemoryVaultRecord`` per test). One place for the setup every vault
    unit test needs.

Dependencies:
    - tests.fixtures.memory_redis: MemoryRedis, pin_redis_manager
    - motet.core.security.vault_service: DistributedVaultService

Usage:
    from tests.fixtures.memory_vault import memory_vault
    service, redis = memory_vault(monkeypatch)

Notes:
    - Sets ``MOTET_VAULT_MASTER_KEY`` to a fixed test key.
"""

from __future__ import annotations

from typing import Any, Optional, Tuple

from tests.fixtures.memory_redis import MemoryRedis, pin_redis_manager

TEST_MASTER_KEY = "test-master-key-for-unit-tests"


def memory_vault(monkeypatch: Any, record: Optional[Any] = None) -> Tuple[Any, MemoryRedis]:
    """A vault service on a fresh MemoryRedis; (service, redis)."""
    from motet.core.security import vault_service as vault_module

    redis = MemoryRedis()
    pin_redis_manager(monkeypatch, redis)
    monkeypatch.setattr(vault_module, "get_sync_redis_client", lambda client_id="default": redis)
    monkeypatch.setattr(vault_module, "get_portal_redis_client", lambda client_id="default", sync_client=None: redis)
    monkeypatch.setenv("MOTET_VAULT_MASTER_KEY", TEST_MASTER_KEY)
    return vault_module.DistributedVaultService(record=record), redis


__all__ = ["TEST_MASTER_KEY", "memory_vault"]
