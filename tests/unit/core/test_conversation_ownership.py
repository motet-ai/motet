"""
Motet - Conversation Ownership Unit Tests (issue #139)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-14

Description:
    Unit tests for conversation ownership binding and cross-principal rejection.
    Verifies first-use bind, owner continuation, foreign-principal denial,
    registry lazy-migration, and ownership cleanup. Two callers claiming
    one new conversation at once both get it when they are the same
    principal: the one that finds the claim lock held waits for the claim.

Usage:
    pytest tests/unit/core/test_conversation_ownership.py -q
"""

from __future__ import annotations

import json
from typing import Any, Dict, Optional
from unittest.mock import MagicMock

import pytest

from motet.core.conversations import ownership, registry
from tests.fixtures.memory_redis import MemoryRedis


class _FakeLock:
    def release_sync(self) -> None:
        return None


@pytest.fixture
def fake_ownership_store(monkeypatch: pytest.MonkeyPatch) -> MemoryRedis:
    """One in-memory Valkey behind ownership and the registry; locks always granted."""
    fake = MemoryRedis()

    def fake_retrieve(client_id: str, key: str, format_type: str = "json_string") -> Optional[Dict[str, Any]]:
        assert format_type == "json_string"
        raw = fake.get(key)
        return json.loads(raw) if raw else None

    def fake_acquire(client_id: str, lock_key: str, lock_value: Any = None, ttl_seconds: int = 90) -> _FakeLock:
        return _FakeLock()

    monkeypatch.setattr(ownership, "retrieve_structured_data_sync", fake_retrieve)
    monkeypatch.setattr(ownership, "acquire_distributed_lock_sync", fake_acquire)
    monkeypatch.setattr(ownership, "get_portal_redis_client", lambda *_a, **_k: fake)
    monkeypatch.setattr(registry, "get_portal_redis_client", lambda *_a, **_k: fake)
    return fake


def test_bind_on_first_use_and_owner_continues(
    fake_ownership_store: MemoryRedis,
) -> None:
    owner = ownership.authorize_conversation_access_sync(
        project_id="default",
        tenant_id="acme",
        principal_id="service-account:victim",
        conversation_id="native-conv-1",
        bind_if_unclaimed=True,
    )
    assert owner == "service-account:victim"
    again = ownership.authorize_conversation_access_sync(
        project_id="default",
        tenant_id="acme",
        principal_id="service-account:victim",
        conversation_id="native-conv-1",
        bind_if_unclaimed=True,
    )
    assert again == "service-account:victim"


def test_cross_principal_access_denied(
    fake_ownership_store: MemoryRedis,
) -> None:
    ownership.authorize_conversation_access_sync(
        project_id="default",
        tenant_id="acme",
        principal_id="service-account:victim",
        conversation_id="native-conv-1",
        bind_if_unclaimed=True,
    )
    with pytest.raises(ownership.ConversationAccessDenied) as exc_info:
        ownership.authorize_conversation_access_sync(
            project_id="default",
            tenant_id="acme",
            principal_id="service-account:attacker",
            conversation_id="native-conv-1",
            bind_if_unclaimed=True,
        )
    assert ownership.is_conversation_access_denied(exc_info.value)
    assert exc_info.value.owner_principal_id == "service-account:victim"


def test_cross_tenant_ids_are_independent(
    fake_ownership_store: MemoryRedis,
) -> None:
    """Same conversation_id in another tenant is a separate ownership record."""
    ownership.authorize_conversation_access_sync(
        project_id="default",
        tenant_id="acme",
        principal_id="service-account:victim",
        conversation_id="shared-looking-id",
        bind_if_unclaimed=True,
    )
    owner = ownership.authorize_conversation_access_sync(
        project_id="default",
        tenant_id="globex",
        principal_id="service-account:other",
        conversation_id="shared-looking-id",
        bind_if_unclaimed=True,
    )
    assert owner == "service-account:other"


def test_read_path_denies_unclaimed_without_registry(
    fake_ownership_store: MemoryRedis,
) -> None:
    with pytest.raises(ownership.ConversationAccessDenied):
        ownership.authorize_conversation_access_sync(
            project_id="default",
            tenant_id="acme",
            principal_id="service-account:attacker",
            conversation_id="never-seen",
            bind_if_unclaimed=False,
        )


def test_read_path_does_not_claim_an_unowned_conversation(
    fake_ownership_store: MemoryRedis,
) -> None:
    """Registry membership alone is not ownership: the read path denies an unclaimed id."""
    registry.register_or_touch_conversation_sync(
        project_id="default",
        tenant_id="acme",
        principal_id="service-account:victim",
        conversation_id="unowned-conv",
        title="Unowned",
        agent_id="core.default",
    )
    with pytest.raises(Exception):
        ownership.authorize_conversation_access_sync(
            project_id="default",
            tenant_id="acme",
            principal_id="service-account:victim",
            conversation_id="unowned-conv",
            bind_if_unclaimed=False,
        )
    assert ownership.get_conversation_owner_sync("default", "acme", "unowned-conv") is None


def test_delete_ownership_allows_rebind(
    fake_ownership_store: MemoryRedis,
) -> None:
    ownership.authorize_conversation_access_sync(
        project_id="default",
        tenant_id="acme",
        principal_id="service-account:victim",
        conversation_id="to-clear",
        bind_if_unclaimed=True,
    )
    assert ownership.delete_conversation_owner_sync("default", "acme", "to-clear") is True
    owner = ownership.authorize_conversation_access_sync(
        project_id="default",
        tenant_id="acme",
        principal_id="service-account:new-owner",
        conversation_id="to-clear",
        bind_if_unclaimed=True,
    )
    assert owner == "service-account:new-owner"


def test_require_not_owned_by_other_allows_owner_and_unclaimed(
    fake_ownership_store: MemoryRedis,
) -> None:
    """API-boundary guard passes for the owner and for an unclaimed id."""
    assert (
        ownership.require_not_owned_by_other_sync(
            project_id="default",
            tenant_id="acme",
            principal_id="service-account:victim",
            conversation_id="fresh-id",
        )
        is None
    )
    # Non-binding: probing must not create an ownership record.
    assert ownership.get_conversation_owner_sync("default", "acme", "fresh-id") is None

    ownership.authorize_conversation_access_sync(
        project_id="default",
        tenant_id="acme",
        principal_id="service-account:victim",
        conversation_id="fresh-id",
        bind_if_unclaimed=True,
    )
    assert (
        ownership.require_not_owned_by_other_sync(
            project_id="default",
            tenant_id="acme",
            principal_id="service-account:victim",
            conversation_id="fresh-id",
        )
        == "service-account:victim"
    )


def test_require_not_owned_by_other_denies_foreign_principal(
    fake_ownership_store: MemoryRedis,
) -> None:
    ownership.authorize_conversation_access_sync(
        project_id="default",
        tenant_id="acme",
        principal_id="service-account:victim",
        conversation_id="native-conv-1",
        bind_if_unclaimed=True,
    )
    with pytest.raises(ownership.ConversationAccessDenied):
        ownership.require_not_owned_by_other_sync(
            project_id="default",
            tenant_id="acme",
            principal_id="service-account:attacker",
            conversation_id="native-conv-1",
        )


def test_authorize_motet_conversation_access_noop_without_id() -> None:
    motet = MagicMock()
    motet.conversation_id = ""
    motet.project_id = "default"
    motet.tenant_id = "acme"
    motet.principal_id = "p1"
    assert ownership.authorize_motet_conversation_access(motet) is None


def test_a_caller_that_finds_the_claim_lock_held_waits_for_the_claim(
    fake_ownership_store: MemoryRedis, monkeypatch: pytest.MonkeyPatch
) -> None:
    """dev-ovh 2026-12-14: expert-panel's two parallel agent turns started on a
    new conversation; the one that lost the claim lock re-read before the
    other's claim landed and was denied ("Conversation access denied")."""
    attempts = {"n": 0}

    def held_by_another_caller(client_id: str, lock_key: str, lock_value: Any = None, ttl_seconds: int = 90) -> Any:
        # The other caller holds the lock; its claim lands after our first look.
        attempts["n"] += 1
        if attempts["n"] == 2:
            ownership._write_owner_sync("default", "acme", "workflow-conv", "user:matt")
        return None if attempts["n"] <= 2 else _FakeLock()

    monkeypatch.setattr(ownership, "acquire_distributed_lock_sync", held_by_another_caller)
    monkeypatch.setattr(ownership, "worker_sleep", lambda _s: None, raising=False)

    owner = ownership.authorize_conversation_access_sync(
        project_id="default",
        tenant_id="acme",
        principal_id="user:matt",
        conversation_id="workflow-conv",
        bind_if_unclaimed=True,
    )
    assert owner == "user:matt"


def test_a_claim_that_never_lands_is_denied_after_the_wait(
    fake_ownership_store: MemoryRedis, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ownership, "acquire_distributed_lock_sync", lambda *_a, **_k: None)
    monkeypatch.setattr(ownership, "_CLAIM_WAIT_SECONDS", 0.0)
    monkeypatch.setattr(ownership, "worker_sleep", lambda _s: None, raising=False)
    with pytest.raises(ownership.ConversationAccessDenied):
        ownership.authorize_conversation_access_sync(
            project_id="default",
            tenant_id="acme",
            principal_id="user:matt",
            conversation_id="stuck-conv",
            bind_if_unclaimed=True,
        )
