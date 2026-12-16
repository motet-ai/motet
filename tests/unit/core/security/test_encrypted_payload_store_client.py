"""
Motet - Encrypted Payload Store Client Binding Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-01

Description:
    A payload store that was not handed a Redis client asks the Redis manager
    for one on every use, so a seat restored from a snapshot and claimed under
    a new identity never authenticates with the identity the snapshot was cut
    with. An injected client is kept. The per-service store caches are dropped
    at a snapshot.

Dependencies:
    - motet.core.security.encrypted_payload_store: the stores and their caches
    - motet.core.distributed.redis_manager: the client getters, patched
    - motet.core.distributed.snapshot_state: the reset registry

Usage:
    pytest tests/unit/core/security/test_encrypted_payload_store_client.py -q
"""

from __future__ import annotations

from typing import Any, List

import pytest

from motet.core.distributed import redis_manager
from motet.core.distributed import snapshot_state as ss
from motet.core.security import encrypted_payload_store as eps


class _Client:
    def __init__(self, identity: str) -> None:
        self.identity = identity


def test_sync_store_asks_the_manager_on_every_use(monkeypatch: pytest.MonkeyPatch) -> None:
    """The client follows the manager: a rebuilt manager means a new client, same store."""
    current: List[_Client] = [_Client("blank-seat")]
    asked: List[str] = []

    def _get(service: str = "default") -> Any:
        asked.append(service)
        return current[0]

    monkeypatch.setattr(redis_manager, "get_sync_redis_client", _get)
    store = eps.SyncEncryptedPayloadStore("artifact_store", encryption_service=object())
    assert store._redis.identity == "blank-seat"

    current[0] = _Client("claimed-seat")  # the claim rebuilt the manager
    assert store._redis.identity == "claimed-seat"
    assert asked == ["artifact_store", "artifact_store"]


def test_injected_client_is_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    def _never(service: str = "default") -> Any:
        raise AssertionError("an injected client must not be replaced by the manager's")

    monkeypatch.setattr(redis_manager, "get_sync_redis_client", _never)
    mine = _Client("portal-facade")
    store = eps.SyncEncryptedPayloadStore("memory_store", redis_client=mine, encryption_service=object())
    assert store._redis is mine

    other = _Client("swapped-in-a-test")
    store._redis = other
    assert store._redis is other


def test_store_caches_are_dropped_for_a_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(eps, "_sync_stores", {"artifact_store": object()})
    assert "encrypted_payload_stores" in ss.registered()
    assert eps._drop_for_snapshot() is True
    assert eps._sync_stores == {}
    assert eps._drop_for_snapshot() is False
