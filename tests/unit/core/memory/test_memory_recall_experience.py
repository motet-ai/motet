"""
Motet - Memory recall, as the person experiences it (unit)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-02

Description:
    One person, one tenant, projects ``default`` and ``staging``:

    1. In conversation A the agent stores "The user is vegetarian" with
       ``core.memory_store`` and replies repeating it (the turn's
       ``assistant_response`` row).
    2. In a new conversation B in the same project, the turn's recall stage
       injects the fact, with its text, and nothing the agent said.
    3. In project ``staging`` nothing is injected.
    4. After ``forget`` the fact is gone from injection, from hybrid
       recall and from ``core.memory_recall``, and the agent's reply never
       appears in any of them. conversation A's reply row stays an episode of A.
    5. "Please forget that my favourite fruit is the persimmon": one
       ``core.memory_forget`` call with ``description`` deletes the fact the
       turn injected (no recall for ids first) and says what it forgot;
       another person's and another project's facts and a sibling fact
       ("... is mango") stay; a description that matches nothing deletes
       nothing and says so; with no vector store the keyword path forgets.
       After a move (Boston, then Lisbon with the subject "home city"),
       "forget where I live" with the subject forgets both cities; without
       it nothing is deleted and the city is offered by id; a description
       naming one value of a subject keeps the current one; a subject that
       names two stored subjects deletes nothing. "Where did I live
       before?" gets Boston as a "previously" line; "Where do I live?"
       does not.
    6. With a second person (Grace) in the project, the agent's forget
       reaches only the caller's own rows, by id, and Grace's fact is still
       recalled. ``operator_forget`` (the tenant-admin memories routes)
       removes both people's rows and their vectors.

Dependencies:
    - tests.fixtures.memory_redis: in-memory Valkey behind the real RedisStore
    - motet.core.memory.manager: MemoryManager
    - motet.core.commands.context.helpers: MotetMemoryHelper (``motet.memory``),
      MotetConversationsHelper (``motet.conversations``)
    - motet.core.tools.builtin.memory_store: the agent's store tool
    - motet.core.commands.builtin.memory: memory_vector_index, memory_recall
    - motet.core.orchestration.context.memory_context: the turn's recall stage

Usage:
    pytest tests/unit/core/memory/test_memory_recall_experience.py -q

Notes:
    - The vector store is a stand-in for Valkey Search: rows hold no text,
      identity TAG filters as the real index applies them, and a
      bag-of-words cosine for similarity (``search_score`` is cosine
      similarity, as the real store reports). ``delete_ids`` applies the
      real store's ownership check (tenant, and principal / project when
      set). The integration test
      ``tests/integration/memory/test_memory_recall_experience.py`` runs
      the same story on real Valkey Search.
    - Dispatching ``core.memory_vector_index`` runs the command body inline.
    - ``motet.memory`` is the runtime ``MotetMemoryHelper`` bound to each
      context: on its inner path (no task id) it calls the manager; with a
      task id ``motet.do`` runs the memory command's body inline.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from types import SimpleNamespace
from typing import Any, Dict, List, Optional
from unittest.mock import patch

import pytest
import structlog

from motet.core.commands.builtin import memory as memory_commands
from motet.core.commands.context.helpers import MotetConversationsHelper, MotetMemoryHelper
from motet.core.memory.manager import MemoryManager
from motet.core.memory.redis_store import RedisStore
from motet.core.orchestration.context.memory_context import MemoryRecallProvider
from motet.core.orchestration.context.types import ContextPipelineState
from motet.core.tools.builtin import memory_forget as memory_forget_tool
from motet.core.tools.builtin import memory_store as memory_store_tool
from motet.core.types import MemoryItem, Message
from tests.fixtures.memory_redis import MemoryRedis

TENANT = "acme"
PERSON = "ada"
FACT = "You are vegetarian and never eat meat"
REPLY = "Got it! I'll remember that you are vegetarian and never eat meat."

_WORD = re.compile(r"[a-z]+")
_STOP = {"a", "am", "and", "any", "do", "i", "is", "it", "my", "of", "or", "that", "the", "to", "you", "your"}


def _bag(text: str) -> Counter:
    """A coarse embedding: content words, plural/verb ``s`` stripped."""
    words = (w[:-1] if w.endswith("s") and len(w) > 3 else w for w in _WORD.findall(text.lower()))
    return Counter(w for w in words if w not in _STOP)


class _VectorIndex:
    """Valkey Search stand-in: rows without text, TAG identity filters, cosine similarity."""

    def __init__(self) -> None:
        self.rows: Dict[str, MemoryItem] = {}

    def add(self, items: List[MemoryItem]) -> None:
        for item in items:
            self.rows[item.id] = item

    def query(self, text: str, top_k: int = 3, *,
              tenant_id: Optional[str] = None, principal_id: Optional[str] = None,
              conversation_id: Optional[str] = None, project_id: Optional[str] = None,
              agent_id: Optional[str] = None, fact_state: Any = None,
              with_project_facts: bool = False, memory_types: Optional[List[str]] = None,
              at_from: Optional[float] = None, at_to: Optional[float] = None) -> List[MemoryItem]:
        from motet.core.memory.facts import fact_state as state_of
        from motet.core.memory.valkey_vector_store import row_time

        q = _bag(text)
        states = None if not fact_state else ({fact_state} if isinstance(fact_state, str) else set(fact_state))
        hits = []
        for row in self.rows.values():
            if memory_types and row.type not in memory_types:
                continue
            at = row_time(row)
            if (at_from is not None and at < at_from) or (at_to is not None and at > at_to):
                continue
            wanted = {"tenant_id": tenant_id, "conversation_id": conversation_id, "project_id": project_id}
            if any(v and getattr(row, k) != v for k, v in wanted.items()):
                continue
            if principal_id and row.principal_id != principal_id and not (
                    with_project_facts and row.scope_type == "global"):
                continue
            state = "none" if row.fact is None else state_of(row.fact)
            if states and state not in states:
                continue
            project_fact = with_project_facts and row.scope_type == "global"
            if agent_id and not project_fact and (row.metadata or {}).get("agent_id") != agent_id:
                continue
            d = _bag(row.content)
            dot = sum(q[w] * d[w] for w in q)
            norm = math.sqrt(sum(v * v for v in q.values())) * math.sqrt(sum(v * v for v in d.values()))
            similarity = dot / norm if norm else 0.0
            hits.append(MemoryItem(id=row.id, type=row.type, content="", tags=[],
                                   metadata={"search_score": similarity, "vector_distance": 1 - similarity},
                                   tenant_id=row.tenant_id, principal_id=row.principal_id,
                                   project_id=row.project_id, conversation_id=row.conversation_id,
                                   scope_type=row.scope_type))
        hits.sort(key=lambda h: h.metadata["search_score"], reverse=True)
        return hits[:top_k]

    def similarities(self, text: str, memory_ids: List[str], *, tenant_id: Optional[str] = None) -> Dict[str, float]:
        """The store's cosine for rows another index named (here: the same bag-of-words similarity)."""
        q = _bag(text)
        out: Dict[str, float] = {}
        for mid in memory_ids:
            row = self.rows.get(mid)
            if row is None or row.tenant_id != tenant_id:
                continue
            d = _bag(row.content)
            norm = math.sqrt(sum(v * v for v in q.values())) * math.sqrt(sum(v * v for v in d.values()))
            out[mid] = (sum(q[w] * d[w] for w in q) / norm) if norm else 0.0
        return out

    def refresh_fact_fields(self, items: List[MemoryItem], *, tenant_id: Optional[str] = None,
                            project_id: Optional[str] = None) -> int:
        updated = 0
        for item in items:
            if item.id in self.rows and self.rows[item.id].tenant_id == tenant_id:
                self.rows[item.id] = item.model_copy(deep=True)
                updated += 1
        return updated

    def _owned(self, mid: str, tenant_id: Optional[str], principal_id: Optional[str],
               project_id: Optional[str]) -> bool:
        """The real store's ownership check: a set filter must match the row."""
        row = self.rows.get(mid)
        if row is None or row.tenant_id != tenant_id:
            return False
        if principal_id and row.principal_id not in (principal_id, None, ""):
            return False
        return not (project_id and row.project_id not in (project_id, None, ""))

    def delete_ids(self, ids: List[str], *, tenant_id: Optional[str] = None,
                   principal_id: Optional[str] = None, project_id: Optional[str] = None,
                   **_filters: Any) -> int:
        owned = [mid for mid in ids if self._owned(mid, tenant_id, principal_id, project_id)]
        for mid in owned:
            del self.rows[mid]
        return len(owned)

class _World:
    """The stack every conversation of the person runs against."""

    def __init__(self, *, with_vector: bool = True) -> None:
        self.redis = MemoryRedis()
        self.vector = _VectorIndex() if with_vector else None
        template = RedisStore(self.redis, project_id="default", tenant_id="_stack")
        template._r = self.redis
        self.stack = SimpleNamespace(config=None, memory=template, vector=self.vector)
        self.manager = MemoryManager(self.stack)
        self.current: Any = None
        self.manager._get_motet_context_best_effort = lambda: self.current

    def context(self, conversation_id: str, project_id: str = "default",
                principal_id: str = PERSON) -> SimpleNamespace:
        ctx = SimpleNamespace(
            tenant_id=TENANT, project_id=project_id, principal_id=principal_id,
            conversation_id=conversation_id, agent_id=None, metadata={},
            stack=self.stack, _worker_context={"memory_manager": self.manager},
            task_id="", command_id="cmd",
        )
        # motet.memory: the runtime helper on its inner path (no task id), bound to this context.
        ctx.memory = MotetMemoryHelper(ctx)
        ctx.conversations = MotetConversationsHelper(ctx)
        ctx.dispatch = lambda pairs, ctx=ctx: self._run_index(ctx, pairs)
        ctx.do = lambda cmd, data=None, ctx=ctx: self._run_command(ctx, cmd, data)
        self.current = ctx
        return ctx

    def _run_command(self, ctx: SimpleNamespace, cmd: Any, data: Any) -> Any:
        """``motet.do`` with a task id: the memory command's body inline."""
        with patch.object(memory_commands, "get_motet_context", return_value=ctx):
            return cmd.__wrapped__(data)

    def _run_index(self, ctx: SimpleNamespace, pairs: List[Any]) -> List[str]:
        with patch.object(memory_commands, "get_motet_context", return_value=ctx):
            for _cmd, data in pairs:
                memory_commands.memory_vector_index.__wrapped__(data)
        return ["queued"]

    def remember(self, ctx: SimpleNamespace, content: str, *,
                 subject: Optional[str] = None, kind: str = "preference") -> str:
        """The agent's core.memory_store call, through the manager like the in-process path."""
        params: Dict[str, Any] = {"content": content, "source": "user_stated", "kind": kind}
        if subject:
            params["subject"] = subject
        with patch.object(memory_store_tool, "get_motet_context_optional", return_value=ctx):
            result = memory_store_tool.run(params)
        assert result.get("status") == "success", result
        return result["memory_id"]

    def forget(self, ctx: SimpleNamespace, description: Optional[str] = None, *,
               subject: Optional[str] = None, memory_ids: Optional[List[str]] = None) -> Dict[str, Any]:
        """The agent's core.memory_forget call with a description, a subject, or ids."""
        params: Dict[str, Any] = {k: v for k, v in (("description", description), ("subject", subject),
                                                     ("memory_ids", memory_ids)) if v}
        with patch.object(memory_forget_tool, "get_motet_context_optional", return_value=ctx):
            result = memory_forget_tool.run(params)
        assert result.get("status") == "success", result
        return result

    def finish_turn(self, ctx: SimpleNamespace, reply: str) -> str:
        """What finalize_turn stores for the agent's reply."""
        return self.manager.store_memory(content=reply, type="assistant_response",
                                         metadata={"conversation_id": ctx.conversation_id},
                                         motet_context=ctx)["id"]

    def injected(self, ctx: SimpleNamespace, question: str) -> Optional[str]:
        state = ContextPipelineState(messages=[Message(role="user", content=question)])
        out = MemoryRecallProvider().apply(state, data=SimpleNamespace(include_memory_recall=True),
                                           motet=ctx, logger=structlog.get_logger("test"))
        assert "memory_error" not in out.context_info, out.context_info
        memory_messages = [m for m in out.messages if (m.metadata or {}).get("source") == "memory_recall"]
        return memory_messages[0].content if memory_messages else None

    def search(self, ctx: SimpleNamespace, query: str) -> List[Dict[str, Any]]:
        """``core.memory_recall`` for ``query``."""
        from motet.core.commands.command_data_classes import MemoryRecallData

        with patch.object(memory_commands, "get_motet_context", return_value=ctx):
            return memory_commands.memory_recall.__wrapped__(MemoryRecallData(query=query, limit=10))["items"]


@pytest.fixture
def world() -> _World:
    return _World()


def test_a_fact_from_one_conversation_is_recalled_in_the_next_and_forgotten_everywhere(world: _World) -> None:
    conv_a = world.context("conv-a")
    fact_id = world.remember(conv_a, FACT)
    reply_id = world.finish_turn(conv_a, REPLY)
    assert fact_id in world.vector.rows and reply_id not in world.vector.rows

    # A new conversation in the same project: the fact is injected with its text.
    conv_b = world.context("conv-b")
    injected = world.injected(conv_b, "Am I vegetarian, or do I eat meat?")
    assert injected is not None and FACT in injected
    assert REPLY not in injected and "[Relevance: 0.00]" not in injected
    assert [h["id"] for h in world.search(conv_b, "vegetarian meat")] == [fact_id]

    # Another project: nothing.
    staging = world.context("conv-s", project_id="staging")
    assert world.injected(staging, "Am I vegetarian, or do I eat meat?") is None
    assert world.search(staging, "vegetarian meat") == []

    # Forget from conversation B: gone from injection, recall and search.
    conv_b = world.context("conv-b")
    assert world.manager.forget(memory_ids=[fact_id], motet_context=conv_b)["deleted"] == 1
    assert world.injected(conv_b, "Am I vegetarian, or do I eat meat?") is None
    assert world.manager.hybrid_retrieve("vegetarian meat", motet_context=conv_b) == []
    assert world.search(conv_b, "vegetarian meat") == []


def test_an_identifier_said_once_is_recalled_through_the_term_index(world: _World) -> None:
    """The embedding sees no words in "55-310-9927"; the sealed term index names the fact by it."""
    ctx = world.context("c1")
    broadband = world.remember(ctx, "Your broadband account number is 55-310-9927.", subject="broadband account",
                               kind="knowledge")
    world.remember(ctx, "Your electricity account number is 55-310-4471.", subject="electricity account",
                   kind="knowledge")
    items = world.search(world.context("c2"), "Which of my accounts is 55-310-9927?")
    assert [i["id"] for i in items][:1] == [broadband]
    assert "55-310-9927" in (world.injected(world.context("c3"), "Which account is 55-310-9927?") or "")
    # Forgetting it removes its postings: the identifier names nothing afterwards.
    world.forget(world.context("c4"), memory_ids=[broadband])
    assert all(i["id"] != broadband for i in world.search(world.context("c5"), "Which account is 55-310-9927?"))


def test_an_unrelated_question_injects_nothing(world: _World) -> None:
    world.remember(world.context("conv-a"), FACT)
    assert world.injected(world.context("conv-b"), "Write a python function to sort a list") is None


def test_another_persons_fact_is_never_recalled(world: _World) -> None:
    world.remember(world.context("conv-a"), FACT)
    other = world.context("conv-x")
    other.principal_id = "grace"
    assert world.injected(other, "Am I vegetarian, or do I eat meat?") is None


def _person(world: _World, conversation_id: str, principal_id: str, project_id: str = "default") -> SimpleNamespace:
    ctx = world.context(conversation_id, project_id=project_id)
    ctx.principal_id = principal_id
    return ctx


PERSIMMON = "Your favourite fruit is the persimmon"
MANGO = "Your favourite fruit is mango"
FRUIT_QUESTION = "What is my favourite fruit?"


def test_forget_by_description_deletes_the_injected_fact_in_one_call(world: _World) -> None:
    """The dev-ovh sequence of 2026-10-12: remember, recall, forget, recall."""
    fact_id = world.remember(world.context("conv-a"), PERSIMMON)

    injected = world.injected(world.context("conv-b"), FRUIT_QUESTION)
    assert injected is not None and PERSIMMON in injected
    assert fact_id not in injected  # the injected block carries no ids

    result = world.forget(world.context("conv-c"), "my favourite fruit is the persimmon")
    assert [f["id"] for f in result["forgotten"]] == [fact_id]
    assert result["forgotten"][0]["text"] == PERSIMMON
    assert PERSIMMON in result["message"]

    assert world.injected(world.context("conv-d"), FRUIT_QUESTION) is None
    assert fact_id not in world.vector.rows


def test_forget_by_description_leaves_other_people_projects_and_sibling_facts(world: _World) -> None:
    mine = world.remember(world.context("conv-a"), PERSIMMON)
    sibling = world.remember(world.context("conv-a"), MANGO)
    theirs = world.remember(_person(world, "conv-g", "grace"), PERSIMMON)
    staging = world.remember(world.context("conv-s", project_id="staging"), PERSIMMON)

    result = world.forget(world.context("conv-b"), "my favourite fruit is the persimmon")
    assert [f["id"] for f in result["forgotten"]] == [mine]

    default_kv = world.manager._scoped_kv_store(world.context("conv-b"))
    assert default_kv.get(mine) is None
    assert default_kv.get(sibling) is not None and default_kv.get(theirs) is not None
    assert world.manager._scoped_kv_store(world.context("conv-s", project_id="staging")).get(staging) is not None
    assert {sibling, theirs, staging} <= set(world.vector.rows)

    # Grace still has her fact; Ada's sibling fact is still recalled.
    assert PERSIMMON in (world.injected(_person(world, "conv-g2", "grace"), FRUIT_QUESTION) or "")
    assert MANGO in (world.injected(world.context("conv-c"), FRUIT_QUESTION) or "")


def test_forget_by_description_that_matches_nothing_deletes_nothing(world: _World) -> None:
    fact_id = world.remember(world.context("conv-a"), PERSIMMON)

    result = world.forget(world.context("conv-b"), "my favourite colour is blue")
    assert (result["forgotten"], result["cascaded"]) == ([], [])
    assert "nothing was forgotten" in result["message"]
    assert fact_id in world.vector.rows
    assert world.manager._scoped_kv_store(world.context("conv-b")).get(fact_id) is not None


def test_forget_by_description_without_a_vector_store_uses_keywords() -> None:
    world = _World(with_vector=False)
    fact_id = world.remember(world.context("conv-a"), PERSIMMON)
    sibling = world.remember(world.context("conv-a"), MANGO)

    result = world.forget(world.context("conv-b"), "my favourite fruit is the persimmon")
    assert [f["id"] for f in result["forgotten"]] == [fact_id]
    kv = world.manager._scoped_kv_store(world.context("conv-b"))
    assert kv.get(fact_id) is None and kv.get(sibling) is not None


def test_forget_by_description_refuses_other_selectors(world: _World) -> None:
    with pytest.raises(ValueError, match="cannot be combined"):
        world.manager.forget(description="the persimmon", memory_ids=["m1"], motet_context=world.context("conv-a"))
    with pytest.raises(ValueError, match="must not be empty"):
        world.manager.forget(description="  ", motet_context=world.context("conv-a"))


BOSTON = "You live in Boston"
LISBON = "You moved to Lisbon last month."


def _moved(world: _World, principal_id: str = PERSON) -> Dict[str, str]:
    """Boston, then Lisbon with the same subject: Lisbon supersedes Boston."""
    ctx = _person(world, "conv-a", principal_id)
    boston = world.remember(ctx, BOSTON, subject="home city", kind="profile")
    lisbon = world.remember(_person(world, "conv-b", principal_id), LISBON, subject="home city", kind="profile")
    kv = world.manager._scoped_kv_store(ctx)
    assert kv.get(boston).fact.superseded_by == lisbon
    return {"boston": boston, "lisbon": lisbon}


def test_forget_where_i_live_by_subject_takes_the_city_and_the_one_it_replaced(world: _World) -> None:
    """The dev-ovh sequence of 2026-10-12 (G111): Boston, moved to Lisbon, "forget where I live"."""
    ids = _moved(world)
    _moved(world, principal_id="grace")
    world.remember(world.context("conv-a"), MANGO, subject="favourite fruit")

    result = world.forget(world.context("conv-c"), "where I live", subject="home city")

    # Lisbon by its subject; Boston by its text ("live" in "You live in Boston") or as the fact Lisbon replaced.
    assert {f["id"] for f in result["forgotten"] + result["cascaded"]} == {ids["lisbon"], ids["boston"]}
    assert LISBON in result["message"] and BOSTON in result["message"]
    assert world.injected(world.context("conv-d"), "Where do I live?") in (None, "") or \
        LISBON not in world.injected(world.context("conv-d"), "Where do I live?")
    # Grace's cities and Ada's other fact stay.
    assert LISBON in (world.injected(_person(world, "conv-g", "grace"), "Where do I live?") or "")
    assert MANGO in (world.injected(world.context("conv-e"), FRUIT_QUESTION) or "")


def test_forget_where_i_live_without_a_subject_offers_the_city_by_id(world: _World) -> None:
    ids = _moved(world)

    first = world.forget(world.context("conv-c"), "where my home is")
    assert first["forgotten"] == []
    assert ids["lisbon"] in [c["id"] for c in first["candidates"]]
    assert ids["boston"] not in [c["id"] for c in first["candidates"]]  # current facts only
    assert f"{LISBON} (id {ids['lisbon']}, subject home city)" in first["message"]

    second = world.forget(world.context("conv-c"), memory_ids=[ids["lisbon"]])
    assert [f["id"] for f in second["forgotten"]] == [ids["lisbon"]]
    assert [f["id"] for f in second["cascaded"]] == [ids["boston"]]


def test_forget_where_i_live_by_subject_when_the_old_city_also_matches_by_text(world: _World) -> None:
    """Layer 1's case: "where I live" scores 0.40 against "The user lives in Boston" (the old city).

    The description names the subject, not a value, so the current city goes too.
    """
    boston = world.remember(world.context("conv-a"), "Lives in Boston", subject="home city", kind="profile")
    lisbon = world.remember(world.context("conv-b"), LISBON, subject="home city", kind="profile")

    result = world.manager.forget(description="where I live", subject="home city",
                                  motet_context=world.context("conv-c"))

    assert {f["id"]: f.get("match") for f in result["forgotten"]} == {boston: "text", lisbon: "subject"}
    assert set(result["ids"]) == {lisbon, boston}


def test_forget_one_value_of_a_subject_keeps_the_current_one(world: _World) -> None:
    """A description naming the old value keeps the current fact even with the subject passed."""
    old = world.remember(world.context("conv-a"), PERSIMMON, subject="favourite fruit")
    current = world.remember(world.context("conv-b"), MANGO, subject="favourite fruit")

    result = world.forget(world.context("conv-c"), "my favourite fruit is the persimmon", subject="favourite fruit")

    assert [f["id"] for f in result["forgotten"]] == [old] and result["cascaded"] == []
    kv = world.manager._scoped_kv_store(world.context("conv-c"))
    assert kv.get(current) is not None and kv.get(current).fact.current


def test_forget_by_a_subject_that_names_two_subjects_deletes_nothing(world: _World) -> None:
    city = world.remember(world.context("conv-a"), LISBON, subject="home city", kind="profile")
    address = world.remember(world.context("conv-a"), "The user's address is 5 Rua Augusta",
                             subject="home address", kind="profile")

    result = world.forget(world.context("conv-b"), subject="home")

    assert result["forgotten"] == []
    assert {c["id"] for c in result["candidates"]} >= {city, address}
    assert [f["id"] for f in world.forget(world.context("conv-b"), subject="city")["forgotten"]] == [city]


def test_a_question_about_the_past_gets_the_replaced_fact_and_others_do_not(world: _World) -> None:
    """G112: "Where did I live before?" after a move; "Where do I live?" stays current only."""
    _moved(world)

    now = world.injected(world.context("conv-c"), "Where do I live?")
    assert now is not None and LISBON in now and BOSTON not in now

    before = world.injected(world.context("conv-d"), "Where did I live before?")
    assert before is not None and LISBON in before
    lines = before.splitlines()
    lisbon_at = next(i for i, line in enumerate(lines) if LISBON in line)
    assert lines[lisbon_at + 1].startswith("  - [previously, stated, until ")
    assert lines[lisbon_at + 1].endswith(BOSTON)


def test_a_question_about_the_past_reaches_a_replaced_fact_that_is_not_pinned(world: _World) -> None:
    old = world.remember(world.context("conv-a"), "My gym is PureGym", subject="gym", kind="knowledge")
    world.remember(world.context("conv-b"), "My gym is the YMCA", subject="gym", kind="knowledge")

    now = world.injected(world.context("conv-c"), "Which gym do I go to?") or ""
    assert "YMCA" in now and "PureGym" not in now
    before = world.injected(world.context("conv-d"), "Which gym did I go to before?") or ""
    assert "YMCA" in before and "previously" in before and "PureGym" in before
    assert old not in before


GRACE_FACT = "You are allergic to peanuts and carry an epipen"


def _two_people(world: _World) -> Dict[str, str]:
    """Ada and Grace, same tenant and project, each with a fact."""
    return {
        "ada": world.remember(world.context("conv-a"), FACT),
        "grace": world.remember(world.context("conv-g", principal_id="grace"), GRACE_FACT),
    }


def _assert_grace_intact(world: _World, grace_id: str) -> None:
    grace = world.context("conv-g2", principal_id="grace")
    row = world.manager._scoped_kv_store(grace).get(grace_id)
    assert row is not None and row.content == GRACE_FACT
    assert grace_id in world.vector.rows
    injected = world.injected(grace, "Am I allergic to peanuts?")
    assert injected is not None and GRACE_FACT in injected


def test_forget_by_another_persons_id_deletes_nothing(world: _World) -> None:
    ids = _two_people(world)

    result = world.manager.forget(memory_ids=[ids["grace"]], motet_context=world.context("conv-b"))

    assert result == {"deleted": 0, "ids": [], "vector_deleted": 0, "forgotten": [], "cascaded": []}
    _assert_grace_intact(world, ids["grace"])


def test_the_agent_forget_tool_only_reaches_the_callers_rows(world: _World) -> None:
    from motet.core.tools.builtin import memory_forget as memory_forget_tool

    ids = _two_people(world)
    ctx = world.context("conv-b")
    with patch.object(memory_forget_tool, "get_motet_context_optional", return_value=ctx):
        result = memory_forget_tool.run({"memory_ids": [ids["ada"], ids["grace"]]})

    assert [f["id"] for f in result["forgotten"]] == [ids["ada"]], result
    _assert_grace_intact(world, ids["grace"])


def test_operator_forget_deletes_every_persons_rows_and_vectors(world: _World) -> None:
    ids = _two_people(world)
    admin = world.context("conv-admin", principal_id="tenant-admin")

    with structlog.testing.capture_logs() as logs:
        result = world.manager.operator_forget(memory_ids=[ids["ada"], ids["grace"]], motet_context=admin)
        grace = world.context("conv-g2", principal_id="grace")
        assert world.injected(grace, "Am I allergic to peanuts?") is None

    assert result["deleted"] == 2 and result["vector_deleted"] == 2
    assert world.vector.rows == {}
    assert world.manager._scoped_kv_store(grace).get(ids["grace"]) is None
    assert not [e for e in logs if e["event"] == "memory_vector_hit_without_row"]
