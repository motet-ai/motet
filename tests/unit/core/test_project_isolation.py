"""
Motet - Project isolation tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-14

Description:
    One person, one tenant, two projects. What is written in project
    ``alpha`` is not visible from project ``beta``, and the same name
    written in each holds two values:

    - memory (``RedisStore`` keys ``mem:{project_id}:…``)
    - the conversation registry (``conv:{project_id}:{principal_id}``)
    - MCP OAuth tokens (``oauth:tokens:{server}:{tenant}:{project}:{principal}``
      through ``OAuthManager.store_tokens`` / ``get_tokens``)
    - bundle state at the ``project`` and ``user`` scopes (``motet.state``);
      the ``bundle`` scope is shared by every project in the tenant

Dependencies:
    - tests.fixtures.memory_redis: in-memory Valkey for every store
    - motet.core.memory.redis_store, motet.core.conversations.registry,
      motet.core.security.oauth_manager, motet.core.commands.context

Usage:
    pytest tests/unit/core/test_project_isolation.py -q

Notes:
    - Unit level: each store over in-memory Valkey. The end-to-end check of
      the same rule on a stack is a deploy step, not this file.
"""

from __future__ import annotations

import asyncio
from typing import Any, Dict, Optional

import pytest

from motet.core.commands.context import MotetContext
from motet.core.conversations import registry
from motet.core.memory.redis_store import RedisStore
from motet.core.security.oauth_manager import OAuthManager
from motet.core.types import MemoryItem
from tests.fixtures.memory_redis import MemoryRedis

TENANT = "acme"
PERSON = "ada"


def _memory(redis: MemoryRedis, project_id: str) -> RedisStore:
    store = RedisStore(redis, project_id=project_id, tenant_id=TENANT)
    store._r = redis
    return store


def test_memory_written_in_one_project_is_not_visible_in_another() -> None:
    redis = MemoryRedis()
    alpha, beta = _memory(redis, "alpha"), _memory(redis, "beta")
    alpha.upsert(MemoryItem(id="m1", content="alpha plan", type="note", tenant_id=TENANT, principal_id=PERSON,
                            conversation_id="c1"))

    assert alpha.get("m1").content == "alpha plan"
    assert beta.get("m1") is None
    assert [m.id for m in alpha.all()] == ["m1"] and beta.all() == []
    assert beta.by_principal(PERSON) == [] and beta.by_conversation("c1") == []

    beta.upsert(MemoryItem(id="m1", content="beta plan", type="note", tenant_id=TENANT, principal_id=PERSON,
                           conversation_id="c1"))
    assert (alpha.get("m1").content, beta.get("m1").content) == ("alpha plan", "beta plan")


def test_conversations_registered_in_one_project_are_not_listed_in_another(monkeypatch: pytest.MonkeyPatch) -> None:
    redis = MemoryRedis()
    monkeypatch.setattr(registry, "get_portal_redis_client", lambda *_a, **_k: redis)
    registry.register_or_touch_conversation_sync(
        project_id="alpha", tenant_id=TENANT, principal_id=PERSON, conversation_id="c-alpha", title="Alpha",
        agent_id="core.default",
    )

    assert [c["id"] for c in registry.list_conversations_sync("alpha", TENANT, PERSON)] == ["c-alpha"]
    assert registry.list_conversations_sync("beta", TENANT, PERSON) == []
    assert registry.get_conversation_sync("beta", TENANT, PERSON, "c-alpha") is None


class _Vault:
    """The vault client surface ``OAuthManager`` uses: credentials by key."""

    def __init__(self) -> None:
        self.rows: Dict[str, Dict[str, Any]] = {}

    def store_credential(self, *, credential_key: str, credential_data: Dict[str, Any], **_kw: Any) -> None:
        self.rows[credential_key] = dict(credential_data)

    def get_credential(self, *, credential_key: str, **_kw: Any) -> Optional[Dict[str, Any]]:
        return self.rows.get(credential_key)


def test_mcp_oauth_tokens_stored_in_one_project_are_not_found_in_another() -> None:
    manager = OAuthManager.__new__(OAuthManager)
    manager.vault_client = _Vault()

    async def _run() -> None:
        await manager.store_tokens("github", {"access_token": "alpha-token"}, principal_id=PERSON, tenant_id=TENANT,
                                   project_id="alpha")
        stored = await manager.get_tokens("github", principal_id=PERSON, tenant_id=TENANT, project_id="alpha")
        assert stored is not None and stored.pop("_revision")  # the sign-in's revision, written with the tokens
        assert stored == {"access_token": "alpha-token"}
        assert await manager.get_tokens("github", principal_id=PERSON, tenant_id=TENANT, project_id="beta") is None

    asyncio.run(_run())
    assert list(manager.vault_client.rows) == [f"oauth:tokens:github:{TENANT}:alpha:{PERSON}"]


def _state(redis: MemoryRedis, project_id: str) -> Any:
    context = MotetContext(redis=redis, task_id="t1", command_id="c1", tenant_id=TENANT, project_id=project_id,
                           principal_id=PERSON, conversation_id="conv-1", bundle_id="planner",
                           namespace="planner")
    return context.state


def test_bundle_state_is_per_project_except_the_bundle_scope() -> None:
    redis = MemoryRedis()
    alpha, beta = _state(redis, "alpha"), _state(redis, "beta")
    alpha.set("plan", "alpha plan")
    alpha.set("draft", "alpha draft", scope="user")
    alpha.set("shared", "every project", scope="namespace")

    assert beta.get("plan") is None and beta.get("draft", scope="user") is None
    assert beta.keys() == [] and beta.keys(scope="user") == []
    assert beta.get("shared", scope="namespace") == "every project"

    beta.set("plan", "beta plan")
    assert (alpha.get("plan"), beta.get("plan")) == ("alpha plan", "beta plan")
