"""
Motet - Agent Memory Tool Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-24

Description:
    Unit tests for the agent memory tools and ``motet.memory``: the store
    tool writes the person's fact through ``motet.memory.store`` (source,
    kind, subject, entities), query-based recall through
    ``motet.memory.recall``, and targeted forget (vectors before KV rows;
    any failure raises and a retry finds the same targets). Forget by
    description forwards the text, refuses it with ids, and reports what
    was forgotten or that nothing was; a subject is forwarded with it, each
    forgotten fact is named once, and a forget without a match lists the
    closest facts with their ids. Forget reaches only the caller's rows,
    while operator_forget reaches every principal's rows and vectors. The
    helper's store / recall / forget refuse keywords they do not take, and
    return the SDK's public models on the command path.

Dependencies:
    - unittest.mock: MotetContext and MemoryManager stubs
    - motet.core.tools.builtin.memory_store / memory_recall / memory_forget

Usage:
    pytest tests/unit/core/tools/test_memory_tools.py
"""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, Dict, List, Optional
from unittest.mock import MagicMock, patch

import pytest
from motet_sdk.models import Fact, FactRef, ForgetResult, StoreResult

from motet.core.commands.command_data_classes import (
    MemoryForgetData,
    MemoryRecallData,
    MemoryStoreData,
)
from motet.core.commands.decorator import MotetContext
from motet.core.memory.inmemory import InMemoryStore
from motet.core.memory.manager import MemoryManager
from motet.core.tools.builtin import memory_forget, memory_recall, memory_store
from motet.core.tools.builtin import register_all_builtin_tools
from motet.core.tools.registry import ToolRegistry
from motet.core.types import FactRecord, FactSource, MemoryItem, serialize_memory_items


WHEN = datetime(2026, 5, 1, tzinfo=timezone.utc)


def _fact(fid: str, text: str, **fields: Any) -> Fact:
    """A public fact as ``motet.memory`` returns it."""
    base: Dict[str, Any] = {"kind": "knowledge", "source": "user_stated", "owner": "you", "status": "current",
                            "valid_from": WHEN}
    return Fact(id=fid, text=text, **{**base, **fields})


def _motet(
    *,
    conversation_id: Optional[str] = "conv-1",
    agent_id: Optional[str] = "core.default",
) -> SimpleNamespace:
    memory = MagicMock()
    memory.store.return_value = StoreResult(id="mem-1", stored=True, status="current")
    memory.recall.return_value = [_fact("mem-1", "kids like soccer")]
    memory.forget.return_value = ForgetResult(forgotten=[FactRef(id="mem-1", text="kids like soccer")])
    return SimpleNamespace(
        conversation_id=conversation_id,
        agent_id=agent_id,
        tenant_id="t1",
        project_id="m1",
        principal_id="p1",
        memory=memory,
    )


def test_memory_store_persists_a_principal_fact() -> None:
    """A remembered note is the person's fact (principal scope, long-term), never turn scratch."""
    motet = _motet()
    with patch.object(memory_store, "get_motet_context_optional", return_value=motet):
        result = memory_store.run(
            {"content": "The user's kids like soccer", "source": "user_stated", "kind": "profile",
             "subject": "kids' sport", "entities": ["Soccer"]}
        )

    assert result["status"] == "success"
    assert result["memory_id"] == "mem-1"
    assert result["conversation_id"] == "conv-1"
    call = motet.memory.store.call_args
    # The memory manager turns the text to the person; the tool passes it as given.
    assert call.args == ("The user's kids like soccer",)
    assert call.kwargs == {"kind": "profile", "subject": "kids' sport", "source": "user_stated",
                           "entities": ["Soccer"]}


def test_memory_store_requires_a_source() -> None:
    """The model must say whether the user stated the fact or it inferred it."""
    motet = _motet()
    with patch.object(memory_store, "get_motet_context_optional", return_value=motet):
        result = memory_store.run({"content": "The user likes jazz"})

    assert "source" in result["error"]
    motet.memory.store.assert_not_called()


def test_memory_store_names_what_it_superseded_and_a_duplicate() -> None:
    motet = _motet()
    motet.memory.store.return_value = StoreResult(
        id="new", stored=True, status="current", superseded=[FactRef(id="old", text="The user lives in Boston")])
    with patch.object(memory_store, "get_motet_context_optional", return_value=motet):
        result = memory_store.run({"content": "The user lives in Lisbon", "source": "user_stated",
                                   "subject": "home city"})
    assert result["superseded"] == [{"id": "old", "text": "The user lives in Boston"}]
    assert "replaces: The user lives in Boston" in result["message"]

    motet.memory.store.return_value = StoreResult(id="old", stored=False, status="current", duplicate_of="old")
    with patch.object(memory_store, "get_motet_context_optional", return_value=motet):
        result = memory_store.run({"content": "The user lives in Lisbon", "source": "user_stated"})
    assert result["duplicate_of"] == "old" and "Already remembered" in result["message"]

    motet.memory.store.return_value = StoreResult(id="held", stored=True, status="held")
    with patch.object(memory_store, "get_motet_context_optional", return_value=motet):
        result = memory_store.run({"content": "The user lives in Porto", "source": "inferred"})
    assert result["fact_status"] == "held" and "held for the user to confirm" in result["message"]


def test_memory_store_requires_motet_context() -> None:
    with patch.object(memory_store, "get_motet_context_optional", return_value=None):
        result = memory_store.run({"content": "no context"})
    assert "error" in result


def test_memory_recall_queries_long_term_memory_without_a_conversation() -> None:
    motet = _motet()
    with patch.object(memory_recall, "get_motet_context_optional", return_value=motet):
        result = memory_recall.run({"query": "what about the kids?", "conversation_id": "conv-9"})

    assert result["status"] == "success"
    assert result["count"] == 1
    assert result["items"][0]["text"] == "kids like soccer"
    call = motet.memory.recall.call_args
    assert call.args == ("what about the kids?", 5)
    assert call.kwargs == {"include_superseded": True}


def test_memory_recall_requires_query() -> None:
    motet = _motet()
    with patch.object(memory_recall, "get_motet_context_optional", return_value=motet):
        result = memory_recall.run({"query": "   "})
    assert result["error"] == "query is required and cannot be empty"
    motet.memory.recall.assert_not_called()


def test_memory_tools_are_registered_for_agents() -> None:
    registry = ToolRegistry()
    register_all_builtin_tools(registry, strict=True)
    items = registry.list_items()
    assert "core.memory_recall" in items
    assert "core.memory_store" in items
    assert "core.memory_forget" in items
    assert "core.memory_tag" not in items
    assert items["core.memory_recall"].expose_to_agents is True
    assert items["core.memory_forget"].expose_to_agents is True


def test_memory_helper_recall_delegates_query_limit_and_superseded() -> None:
    manager = MagicMock()
    motet = MotetContext(task_id="task-1", worker_context={"memory_manager": manager})
    row = MemoryItem(id="m1", type="fact", content="Your kids like soccer", scope_type="principal",
                     principal_id="p1", fact=FactRecord(source=FactSource.USER_STATED, valid_from=WHEN),
                     metadata={"hybrid_score": 0.81234, "recall_signals": {"keyword": 1.0}})
    motet.do = MagicMock(return_value={"items": serialize_memory_items([row]), "count": 1})

    assert motet.memory.recall("kids", 3, include_superseded=True) == [
        _fact("m1", "Your kids like soccer", relevance=0.812)]

    data = motet.do.call_args.kwargs.get("data") or motet.do.call_args[0][1]
    assert isinstance(data, MemoryRecallData)
    assert (data.query, data.limit, data.include_superseded) == ("kids", 3, True)


def test_memory_helper_store_delegates_a_principal_fact() -> None:
    manager = MagicMock()
    motet = MotetContext(task_id="task-1", worker_context={"memory_manager": manager})
    motet.do = MagicMock(return_value={"memory_id": "m1", "stored": True, "superseded": [], "duplicate_of": None,
                                       "status": "current"})

    result = motet.memory.store("You live in Lisbon", kind="profile", subject="home city", source="user_stated")

    assert result == StoreResult(id="m1", stored=True, status="current")

    data = motet.do.call_args.kwargs.get("data") or motet.do.call_args[0][1]
    assert isinstance(data, MemoryStoreData)
    assert (data.type, data.long_term, data.scope_type) == ("fact", True, "principal")
    assert (data.kind, data.subject, data.source) == ("profile", "home city", "user_stated")


@pytest.mark.parametrize("call", [
    lambda memory: memory.store("x", tags=["family"]),
    lambda memory: memory.store("x", type="note"),
    lambda memory: memory.recall("x", tags=["family"]),
    lambda memory: memory.recall("x", conversation_id="conv-1"),
    lambda memory: memory.forget(conversation_id="conv-1"),
    lambda memory: memory.forget(filter_tag="family"),
])
def test_the_memory_helper_refuses_keywords_it_does_not_take(call) -> None:
    manager = MagicMock()
    motet = MotetContext(task_id="task-1", worker_context={"memory_manager": manager})
    motet.do = MagicMock()

    with pytest.raises(TypeError):
        call(motet.memory)
    motet.do.assert_not_called()


def test_the_memory_helper_has_no_tag() -> None:
    motet = MotetContext(worker_context={"memory_manager": MemoryManager(SimpleNamespace(memory=InMemoryStore()))})
    with pytest.raises(AttributeError):
        motet.memory.tag


def test_serialize_memory_items_accepts_models_and_dicts() -> None:
    item = MemoryItem(id="m1", type="note", content="hello")
    rows = serialize_memory_items([item, {"id": "m2", "content": "world"}])
    assert rows[0]["id"] == "m1"
    assert rows[0]["content"] == "hello"
    assert rows[1]["id"] == "m2"


def test_memory_forget_refuses_unscoped() -> None:
    motet = _motet()
    with patch.object(memory_forget, "get_motet_context_optional", return_value=motet):
        result = memory_forget.run({})

    assert "error" in result
    assert "memory_ids" in result["error"]
    motet.memory.forget.assert_not_called()


def test_memory_forget_requires_motet_context() -> None:
    with patch.object(memory_forget, "get_motet_context_optional", return_value=None):
        result = memory_forget.run({"memory_ids": ["mem-1"]})
    assert "error" in result


def test_memory_forget_with_ids_delegates_to_manager() -> None:
    motet = _motet()
    with patch.object(memory_forget, "get_motet_context_optional", return_value=motet):
        result = memory_forget.run({"memory_ids": ["mem-1"]})

    assert result["status"] == "success"
    assert result["forgotten"] == [{"id": "mem-1", "text": "kids like soccer"}]
    assert result["message"] == "Forgot 1 stored fact(s): kids like soccer"
    call = motet.memory.forget.call_args
    assert call.args == (["mem-1"],)
    assert call.kwargs == {"description": None, "subject": None}


def test_memory_forget_with_description_reports_what_was_forgotten() -> None:
    motet = _motet()
    motet.memory.forget.return_value = ForgetResult(
        forgotten=[FactRef(id="mem-1", text="Favourite fruit is the persimmon")])
    with patch.object(memory_forget, "get_motet_context_optional", return_value=motet):
        result = memory_forget.run({"description": "  my favourite fruit is the persimmon "})

    assert result["status"] == "success"
    assert result["forgotten"][0]["text"] == "Favourite fruit is the persimmon"
    assert "persimmon" in result["message"]
    call = motet.memory.forget.call_args
    assert call.kwargs["description"] == "my favourite fruit is the persimmon"
    assert call.args == (None,)


def test_memory_forget_with_description_and_no_match_says_so() -> None:
    motet = _motet()
    motet.memory.forget.return_value = ForgetResult()
    with patch.object(memory_forget, "get_motet_context_optional", return_value=motet):
        result = memory_forget.run({"description": "my favourite colour"})

    assert result["status"] == "success"
    assert (result["forgotten"], result["cascaded"]) == ([], [])
    assert result["message"] == "No stored fact matched the request; nothing was forgotten"
    assert "candidates" not in result


def test_memory_forget_with_subject_forwards_it_and_names_the_facts_once() -> None:
    motet = _motet()
    motet.memory.forget.return_value = ForgetResult(
        forgotten=[FactRef(id="lisbon", text="The user moved to Lisbon last month")],
        cascaded=[FactRef(id="boston", text="The user lives in Boston")],
    )
    with patch.object(memory_forget, "get_motet_context_optional", return_value=motet):
        result = memory_forget.run({"description": "where I live", "subject": " home city "})

    kwargs = motet.memory.forget.call_args.kwargs
    assert (kwargs["description"], kwargs["subject"]) == ("where I live", "home city")
    assert result["message"] == (
        "Forgot 1 stored fact(s): The user moved to Lisbon last month; "
        "with the older facts they replaced: The user lives in Boston"
    )


def test_memory_forget_without_a_match_offers_the_closest_facts_by_id() -> None:
    motet = _motet()
    motet.memory.forget.return_value = ForgetResult(candidates=[
        _fact("lisbon", "The user moved to Lisbon last month", subject="home city", relevance=0.24)])
    with patch.object(memory_forget, "get_motet_context_optional", return_value=motet):
        result = memory_forget.run({"description": "where I live"})

    assert result["forgotten"] == []
    assert result["candidates"][0]["id"] == "lisbon"
    assert "nothing was forgotten" in result["message"]
    assert "The user moved to Lisbon last month (id lisbon, subject home city)" in result["message"]
    assert "memory_ids" in result["message"]


def test_memory_forget_takes_a_subject_alone() -> None:
    motet = _motet()
    motet.memory.forget.return_value = ForgetResult()
    with patch.object(memory_forget, "get_motet_context_optional", return_value=motet):
        result = memory_forget.run({"subject": "job"})

    assert result["status"] == "success"
    kwargs = motet.memory.forget.call_args.kwargs
    assert (kwargs["description"], kwargs["subject"]) == (None, "job")


def test_memory_forget_refuses_description_with_other_selectors() -> None:
    motet = _motet()
    with patch.object(memory_forget, "get_motet_context_optional", return_value=motet):
        result = memory_forget.run({"description": "the persimmon", "memory_ids": ["mem-1"]})
        by_subject = memory_forget.run({"subject": "home city", "memory_ids": ["mem-1"]})

    assert "alone" in result["error"] and "alone" in by_subject["error"]
    motet.memory.forget.assert_not_called()


def test_memory_forget_schema_offers_description_first() -> None:
    registry = ToolRegistry()
    memory_forget.register(registry)
    tool = registry.get("core.memory_forget")
    assert "description" in tool.description
    assert next(iter(memory_forget.Params.model_fields)) == "description"


def test_memory_helper_forget_forwards_description() -> None:
    manager = MagicMock()
    motet = MotetContext(task_id="task-1", worker_context={"memory_manager": manager})
    motet.do = MagicMock(return_value={
        "deleted": 2, "ids": ["mem-1", "mem-0"], "vector_deleted": 2,
        "forgotten": [{"id": "mem-1", "content": "x", "subject": None, "match": "text"}],
        "cascaded": [{"id": "mem-0", "content": "w"}],
    })

    result = motet.memory.forget(description="the persimmon")

    data = motet.do.call_args.kwargs.get("data") or motet.do.call_args[0][1]
    assert isinstance(data, MemoryForgetData)
    assert data.description == "the persimmon"
    assert result == ForgetResult(forgotten=[FactRef(id="mem-1", text="x")], cascaded=[FactRef(id="mem-0", text="w")])


def test_memory_helper_forget_forwards_subject_and_returns_candidates() -> None:
    manager = MagicMock()
    motet = MotetContext(task_id="task-1", worker_context={"memory_manager": manager})
    row = MemoryItem(id="mem-1", type="fact", content="x", scope_type="principal", principal_id="p1",
                     fact=FactRecord(source=FactSource.USER_STATED, subject="home city", valid_from=WHEN),
                     metadata={"forget_score": 0.24})
    motet.do = MagicMock(return_value={
        "deleted": 0, "ids": [], "vector_deleted": 0, "forgotten": [], "cascaded": [],
        "candidates": serialize_memory_items([row]),
    })

    result = motet.memory.forget(description="where I live", subject="home city")

    data = motet.do.call_args.kwargs.get("data") or motet.do.call_args[0][1]
    assert isinstance(data, MemoryForgetData)
    assert (data.description, data.subject) == ("where I live", "home city")
    assert result.candidates == [_fact("mem-1", "x", subject="home city", relevance=0.24)]


def _identity() -> SimpleNamespace:
    return SimpleNamespace(
        tenant_id="t1",
        project_id="m1",
        principal_id="p1",
        conversation_id="conv-1",
        agent_id="core.default",
    )


def test_memory_manager_forget_deletes_kv_and_vector() -> None:
    kv = InMemoryStore()
    kv.upsert(MemoryItem(id="mem-1", type="note", content="kids like soccer", principal_id="p1"))
    vec = MagicMock()
    vec.delete_ids.return_value = 1
    manager = MemoryManager(SimpleNamespace(memory=kv, vector=vec))

    result = manager.forget(memory_ids=["mem-1"], motet_context=_identity())

    assert result["deleted"] == 1
    assert result["ids"] == ["mem-1"]
    assert result["vector_deleted"] == 1
    assert kv.get("mem-1") is None
    vec.delete_ids.assert_called_once()
    assert vec.delete_ids.call_args.args[0] == ["mem-1"]


def test_memory_manager_forget_sends_an_id_without_a_row_to_the_callers_vector_delete() -> None:
    """A vector whose row is gone (a retry, an orphan) is still removed, filtered to the caller."""
    kv = InMemoryStore()
    kv.upsert(MemoryItem(id="theirs", type="note", content="x", principal_id="p2"))
    vec = MagicMock()
    vec.delete_ids.return_value = 1
    manager = MemoryManager(SimpleNamespace(memory=kv, vector=vec))

    result = manager.forget(memory_ids=["gone", "theirs"], motet_context=_identity())

    assert result == {"deleted": 0, "ids": [], "vector_deleted": 1, "forgotten": [], "cascaded": []}
    assert vec.delete_ids.call_args.args[0] == ["gone"]
    assert vec.delete_ids.call_args.kwargs["principal_id"] == "p1"
    assert kv.get("theirs") is not None


def test_memory_manager_operator_forget_deletes_every_principals_rows_and_vectors() -> None:
    kv = InMemoryStore()
    kv.upsert(MemoryItem(id="mine", type="note", content="x", principal_id="p1"))
    kv.upsert(MemoryItem(id="theirs", type="note", content="y", principal_id="p2"))
    vec = MagicMock()
    vec.delete_ids.return_value = 2
    manager = MemoryManager(SimpleNamespace(memory=kv, vector=vec))

    result = manager.operator_forget(memory_ids=["mine", "theirs"], motet_context=_identity())

    assert result["deleted"] == 2 and result["vector_deleted"] == 2
    assert vec.delete_ids.call_args.kwargs["principal_id"] is None
    assert vec.delete_ids.call_args.kwargs["project_id"] == "m1"
    assert kv.get("theirs") is None


def test_the_memory_helper_does_not_proxy_operator_forget() -> None:
    manager = MagicMock()
    motet = MotetContext(worker_context={"memory_manager": manager})

    with pytest.raises(AttributeError, match="operator_forget"):
        motet.memory.operator_forget(memory_ids=["mem-1"])
    manager.operator_forget.assert_not_called()


def test_memory_manager_forget_deletes_vectors_before_kv() -> None:
    kv = InMemoryStore()
    kv.upsert(MemoryItem(id="mem-1", type="note", content="x", principal_id="p1"))
    order: List[str] = []
    kv_delete = kv.delete
    kv.delete = lambda mid: order.append("kv") or kv_delete(mid)  # type: ignore[method-assign]
    vec = MagicMock()
    vec.delete_ids.side_effect = lambda *a, **k: order.append("vector") or 1
    manager = MemoryManager(SimpleNamespace(memory=kv, vector=vec))

    manager.forget(memory_ids=["mem-1"], motet_context=_identity())

    assert order == ["vector", "kv"]


def test_memory_manager_forget_vector_failure_keeps_kv_for_a_retry() -> None:
    """A failed vector delete raises before any KV row goes, so a retry finds the same targets."""
    kv = InMemoryStore()
    kv.upsert(MemoryItem(id="mem-1", type="note", content="x", principal_id="p1"))
    vec = MagicMock()
    vec.delete_ids.side_effect = ConnectionError("Connection reset by peer")
    manager = MemoryManager(SimpleNamespace(memory=kv, vector=vec))

    with pytest.raises(ConnectionError):
        manager.forget(memory_ids=["mem-1"], motet_context=_identity())
    assert kv.get("mem-1") is not None

    vec.delete_ids.side_effect = None
    vec.delete_ids.return_value = 1
    result = manager.forget(memory_ids=["mem-1"], motet_context=_identity())
    assert result["ids"] == ["mem-1"]
    assert result["vector_deleted"] == 1
    assert vec.delete_ids.call_args.args[0] == ["mem-1"]
    assert kv.get("mem-1") is None


def test_memory_manager_forget_raises_on_a_kv_delete_failure() -> None:
    kv = MagicMock()
    kv.get.return_value = None
    kv.delete.side_effect = ConnectionError("Connection reset by peer")
    vec = MagicMock()
    vec.delete_ids.return_value = 1
    manager = MemoryManager(SimpleNamespace(memory=kv, vector=vec))
    manager._scoped_kv_store = lambda _ctx: kv  # type: ignore[method-assign]

    with pytest.raises(ConnectionError):
        manager.forget(memory_ids=["mem-1"], motet_context=_identity())
    vec.delete_ids.assert_called_once()


def test_memory_manager_forget_raises_when_the_target_lookup_fails() -> None:
    """A failed owner lookup is an error, not "nothing to forget"."""
    kv = MagicMock()
    kv.get.side_effect = ConnectionError("Connection reset by peer")
    vec = MagicMock()
    manager = MemoryManager(SimpleNamespace(memory=kv, vector=vec))
    manager._scoped_kv_store = lambda _ctx: kv  # type: ignore[method-assign]

    with pytest.raises(ConnectionError):
        manager.forget(memory_ids=["mem-1"], motet_context=_identity())
    vec.delete_ids.assert_not_called()
    kv.delete.assert_not_called()


def test_memory_recall_labels_each_fact_by_its_state() -> None:
    items = [fact.model_dump(mode="json") for fact in (
        _fact("a", "You live in Lisbon"),
        _fact("b", "You live in Porto", status="held", conflicts_with=["a"]),
        _fact("c", "You live in Boston", status="superseded", valid_to=WHEN, superseded_by="a"),
    )]
    observation = memory_recall._fmt({"status": "success", "items": items, "count": 3})
    assert "[current, user_stated, 2026-05-01] You live in Lisbon" in observation
    assert "[held, unconfirmed, user_stated, 2026-05-01] You live in Porto" in observation
    assert "[replaced, user_stated, 2026-05-01] You live in Boston" in observation
