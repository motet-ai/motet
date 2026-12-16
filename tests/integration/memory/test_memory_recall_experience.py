"""
Motet - Memory recall, as the person experiences it (integration)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-10

Description:
    The unit story of ``tests/unit/core/memory/test_memory_recall_experience.py``
    on the Docker test stack's Valkey (with Valkey Search): one person, one
    fresh tenant, projects ``default`` and ``staging``.

    1. In conversation A the agent's ``core.memory_store`` stores "You
       are vegetarian and never eat meat" (a sealed ``RedisStore`` row, then
       ``core.memory_vector_index`` into the tenant's index), and the turn's
       reply repeating it is stored as ``assistant_response``.
    2. In conversation B of ``default`` the turn's recall stage injects the
       fact with its text; the reply is never injected or searched.
    3. In ``staging`` nothing is injected and search finds nothing.
    4. After ``forget`` the fact is gone from injection, hybrid recall and
       search (its vector deleted in Valkey Search);
       conversation A's reply row.
    5. "Please forget that my favourite fruit is the persimmon": one
       ``core.memory_forget`` call with ``description`` deletes the fact
       (row and vector), says what it forgot, and the next turn recalls
       only the sibling fact ("... is mango"); another person's and another
       project's persimmon facts stay; a description that matches nothing
       deletes nothing.
    6. With a second person (Grace) in the project, Ada's forget by Grace's
       id leaves Grace's row and vector; an operator forget removes both
       people's rows and vectors.

Dependencies:
    - motet.core.memory: RedisStore and ValkeyVectorStore on the stack's Valkey
    - motet.core.memory.manager: MemoryManager
    - motet.core.commands.builtin.memory: memory_vector_index (search is ``hybrid_retrieve``)
    - motet.core.orchestration.context.memory_context: the turn's recall stage

Usage:
    docker-compose -f tests/docker-compose.test.yml run --rm test-runner \\
        pytest tests/integration/memory/test_memory_recall_experience.py -q

Notes:
    - Vectors come from a hashed bag of content words (64 dimensions,
      normalized), so no embedding server is needed and cosine similarity
      is meaningful: the fact and a question about it share words; an
      unrelated question shares none.
    - ``core.memory_vector_index`` runs inline when the manager dispatches it.
    - Each run uses a fresh tenant; its rows stay, as a provisioned tenant's would.
"""

from __future__ import annotations

import hashlib
import math
import re
import uuid
from types import SimpleNamespace
from typing import Any, Dict, List, Optional
from unittest.mock import patch

import pytest
import structlog

from motet.core.commands.builtin import memory as memory_commands
from motet.core.memory.manager import MemoryManager
from motet.core.orchestration.context.memory_context import MemoryRecallProvider
from motet.core.orchestration.context.types import ContextPipelineState
from motet.core.tools.builtin import memory_forget as memory_forget_tool
from motet.core.tools.builtin import memory_store as memory_store_tool
from motet.core.types import Message

pytestmark = [pytest.mark.integration, pytest.mark.requires_redis]

DIM = 64
PERSON = "ada"
FACT = "You are vegetarian and never eat meat"
REPLY = "Got it! I'll remember that you are vegetarian and never eat meat."
QUESTION = "Am I vegetarian, or do I eat meat?"
_WORD = re.compile(r"[a-z]+")
_STOP = {"a", "am", "and", "do", "i", "is", "it", "my", "of", "or", "the", "to", "you"}


def _embed(text: str) -> List[float]:
    vec = [0.0] * DIM
    for word in _WORD.findall(text.lower()):
        word = word[:-1] if word.endswith("s") and len(word) > 3 else word
        if word not in _STOP:
            vec[int(hashlib.sha256(word.encode()).hexdigest(), 16) % DIM] += 1.0
    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    return [v / norm for v in vec]


class _World:
    def __init__(self, tenant: str) -> None:
        from motet.core.distributed.redis_manager import get_redis_manager
        from motet.core.memory.redis_store import RedisStore
        from motet.core.memory.valkey_vector_store import ValkeyVectorStore

        self.tenant = tenant
        client = get_redis_manager().get_sync_binary_client("memory_store")
        # One hashed-bag embedding serves stored text and questions alike.
        self.vector = ValkeyVectorStore(embedding_fn=_embed, query_embedding_fn=_embed, embedding_dim=DIM)
        self.vector._ensure_tenant_index(tenant)
        self.stack = SimpleNamespace(config=None, vector=self.vector,
                                     memory=RedisStore(redis_client=client, project_id="default", tenant_id="_stack"))
        self.manager = MemoryManager(self.stack)
        self.current: Any = None
        self.manager._get_motet_context_best_effort = lambda: self.current

    def context(self, conversation_id: str, project_id: str = "default",
                principal_id: str = PERSON) -> SimpleNamespace:
        from motet.core.commands.context.helpers import MotetMemoryHelper

        ctx = SimpleNamespace(tenant_id=self.tenant, project_id=project_id, principal_id=principal_id,
                              conversation_id=conversation_id, agent_id=None, metadata={},
                              stack=self.stack, _worker_context={"memory_manager": self.manager},
                              task_id="", command_id="cmd")
        # motet.memory: the runtime helper on its inner path (no task id), bound to this context.
        ctx.memory = MotetMemoryHelper(ctx)
        ctx.dispatch = lambda pairs, ctx=ctx: self._index(ctx, pairs)
        self.current = ctx
        return ctx

    def _index(self, ctx: SimpleNamespace, pairs: List[Any]) -> List[str]:
        with patch.object(memory_commands, "get_motet_context", return_value=ctx):
            for _cmd, data in pairs:
                memory_commands.memory_vector_index.__wrapped__(data)
        return ["queued"]

    def remember(self, ctx: SimpleNamespace, content: str) -> str:
        with patch.object(memory_store_tool, "get_motet_context_optional", return_value=ctx):
            result = memory_store_tool.run({"content": content, "source": "user_stated", "kind": "preference"})
        assert result.get("status") == "success", result
        return result["memory_id"]

    def forget(self, ctx: SimpleNamespace, description: str) -> Dict[str, Any]:
        with patch.object(memory_forget_tool, "get_motet_context_optional", return_value=ctx):
            result = memory_forget_tool.run({"description": description})
        assert result.get("status") == "success", result
        return result

    def finish_turn(self, ctx: SimpleNamespace, reply: str) -> str:
        return self.manager.store_memory(content=reply, type="assistant_response",
                                         metadata={"conversation_id": ctx.conversation_id},
                                         motet_context=ctx)["id"]

    def injected(self, ctx: SimpleNamespace, question: str) -> Optional[str]:
        state = ContextPipelineState(messages=[Message(role="user", content=question)])
        out = MemoryRecallProvider().apply(state, data=SimpleNamespace(include_memory_recall=True),
                                           motet=ctx, logger=structlog.get_logger("test"))
        assert "memory_error" not in out.context_info, out.context_info
        found = [m for m in out.messages if (m.metadata or {}).get("source") == "memory_recall"]
        return found[0].content if found else None

    def search(self, ctx: SimpleNamespace, query: str) -> List[Dict[str, Any]]:
        return [{"id": item.id} for item in self.manager.hybrid_retrieve(query, limit=10, motet_context=ctx)]


@pytest.mark.integration
def test_a_fact_is_recalled_in_a_new_conversation_of_its_project_and_forgotten_everywhere() -> None:
    world = _World(f"recall-{uuid.uuid4().hex[:8]}")

    conv_a = world.context("conv-a")
    fact_id = world.remember(conv_a, FACT)
    world.finish_turn(conv_a, REPLY)

    conv_b = world.context("conv-b")
    injected = world.injected(conv_b, QUESTION)
    assert injected is not None and FACT in injected and REPLY not in injected
    assert [hit["id"] for hit in world.search(conv_b, "vegetarian meat")] == [fact_id]
    assert world.injected(conv_b, "Write a python function to sort a list") is None

    staging = world.context("conv-s", project_id="staging")
    assert world.injected(staging, QUESTION) is None
    assert world.search(staging, "vegetarian meat") == []

    conv_b = world.context("conv-b")
    forgot = world.manager.forget(memory_ids=[fact_id], motet_context=conv_b)
    assert (forgot["deleted"], forgot["vector_deleted"]) == (1, 1)
    assert world.injected(conv_b, QUESTION) is None
    assert world.manager.hybrid_retrieve("vegetarian meat", motet_context=conv_b) == []
    assert world.search(conv_b, "vegetarian meat") == []


PERSIMMON = "Your favourite fruit is the persimmon"
MANGO = "Your favourite fruit is mango"
FRUIT_QUESTION = "What is my favourite fruit?"


@pytest.mark.integration
def test_forget_by_description_removes_the_recalled_fact_and_nothing_else() -> None:
    world = _World(f"forget-{uuid.uuid4().hex[:8]}")

    persimmon_id = world.remember(world.context("conv-a"), PERSIMMON)
    mango_id = world.remember(world.context("conv-a"), MANGO)
    grace = world.context("conv-g")
    grace.principal_id = "grace"
    grace_id = world.remember(grace, PERSIMMON)
    staging_id = world.remember(world.context("conv-s", project_id="staging"), PERSIMMON)

    injected = world.injected(world.context("conv-b"), FRUIT_QUESTION)
    assert injected is not None and PERSIMMON in injected and persimmon_id not in injected

    nothing = world.forget(world.context("conv-c"), "my favourite colour is blue")
    assert (nothing["forgotten"], nothing["cascaded"]) == ([], [])

    forgot = world.forget(world.context("conv-c"), "my favourite fruit is the persimmon")
    assert [(f["id"], f["text"]) for f in forgot["forgotten"]] == [(persimmon_id, PERSIMMON)]
    assert _vector_row(world, persimmon_id) == {}  # its vector went with it

    conv_d = world.context("conv-d")
    injected = world.injected(conv_d, FRUIT_QUESTION)
    assert injected is not None and MANGO in injected and PERSIMMON not in injected
    assert [hit["id"] for hit in world.search(conv_d, "favourite fruit")] == [mango_id]

    grace = world.context("conv-g2")
    grace.principal_id = "grace"
    assert [hit["id"] for hit in world.search(grace, "persimmon")] == [grace_id]
    staging = world.context("conv-s2", project_id="staging")
    assert [hit["id"] for hit in world.search(staging, "persimmon")] == [staging_id]


GRACE_FACT = "You are allergic to peanuts and carry an epipen"


def _vector_row(world: _World, memory_id: str) -> Dict[str, Any]:
    raw = world.vector._portal_call(lambda c: c.hgetall(world.vector._hash_key(memory_id, world.tenant)))
    return {k.decode() if isinstance(k, bytes) else k: v for k, v in (raw or {}).items()}


@pytest.mark.integration
def test_forget_reaches_only_the_callers_rows_and_operator_forget_reaches_all() -> None:
    world = _World(f"forget-{uuid.uuid4().hex[:8]}")
    ada_id = world.remember(world.context("conv-a"), FACT)
    grace_id = world.remember(world.context("conv-g", principal_id="grace"), GRACE_FACT)

    ada = world.context("conv-b")
    assert world.manager.forget(memory_ids=[grace_id], motet_context=ada)["deleted"] == 0
    forgot = world.manager.forget(memory_ids=[ada_id], motet_context=ada)
    assert (forgot["ids"], forgot["vector_deleted"]) == ([ada_id], 1)

    grace = world.context("conv-g2", principal_id="grace")
    assert world.manager._scoped_kv_store(grace).get(grace_id) is not None
    assert _vector_row(world, grace_id) and not _vector_row(world, ada_id)
    injected = world.injected(grace, "Am I allergic to peanuts?")
    assert injected is not None and GRACE_FACT in injected

    again = world.remember(world.context("conv-a"), FACT)
    admin = world.context("conv-admin", principal_id="tenant-admin")
    cleared = world.manager.operator_forget(memory_ids=[again, grace_id], motet_context=admin)
    assert (cleared["deleted"], cleared["vector_deleted"]) == (2, 2)
    assert not _vector_row(world, grace_id) and not _vector_row(world, again)
    assert world.injected(world.context("conv-g3", principal_id="grace"), "Am I allergic to peanuts?") is None
