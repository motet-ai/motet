"""
Motet - motet.memory's and conversation search's public contract (unit)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-13

Description:
    ``motet.memory`` returns the SDK's public models and nothing else, on
    every path: the runtime helper with a task id (the ``core.memory_*``
    command), without one (the memory manager), and the bundle process
    upcalls ``memory.store`` / ``memory.recall`` / ``memory.forget`` served
    by the seat's ``CallServicer``. A result that carries a member outside
    the public schema (a tenant, project or principal id, scope, tags,
    metadata, evidence, the writer, an index count) fails here. The models
    and ``interface_v1.json``'s result definitions name the same fields and
    vocabularies, and the memories API's fact view uses the same names.
    Recall is ordered: best match first with a query (``relevance`` set),
    newest first without one (``relevance`` None).
    ``motet.conversations.search`` is held the same way: on both of its
    paths and through the ``conversations.search`` upcall it returns the
    SDK's ``ConversationSearchResult`` (matches best first, the window
    applied), never a row id, the raw similarity, how a match was found,
    candidate counts or timing.

Dependencies:
    - motet_sdk.models: Fact, FactRef, StoreResult, ForgetResult,
      ConversationSearchResult and its parts
    - motet_sdk.process.interface: the result schemas and their validator
    - motet.core.commands.context.helpers.MotetMemoryHelper: both paths
    - motet.core.bundles.process.servicer.CallServicer: the upcalls
    - tests.unit.core.memory.test_memory_recall_experience._World: a real
      MemoryManager over the in-memory Redis stand-in and vector index

Usage:
    PYTHONPATH=motet-sdk/src pytest tests/unit/core/memory/test_memory_public_contract.py -q
"""

from __future__ import annotations

import typing
from typing import Any, Dict, List

import pytest
from motet_sdk.models import (
    ConversationMatch,
    ConversationPassage,
    ConversationSearchResult,
    OlderSearch,
    DateRange,
    Fact,
    FactRef,
    ForgetResult,
    StoreResult,
)
from motet_sdk.process.interface import interface, validate_result

from motet.core.bundles.process.servicer import CallServicer
from motet.core.memory.public import public_store_result
from motet.core.types import FactSource, MemoryScopeType
from motet.interfaces.api.shared.memory_facts import FactView
from tests.unit.core.memory.test_conversation_search import NOW, _exchange, _title
from tests.unit.core.memory.test_memory_recall_experience import _World

MODELS = {
    "memory_fact": Fact,
    "memory_fact_ref": FactRef,
    "memory_store_result": StoreResult,
    "memory_forget_result": ForgetResult,
    "conversation_passage": ConversationPassage,
    "conversation_match": ConversationMatch,
    "conversation_date_range": DateRange,
    "conversation_search_result": ConversationSearchResult,
    "conversation_older_search": OlderSearch,
}
#: Members of the runtime's rows and results that must never reach a public result (unless the definition has it).
INTERNAL = {"tenant_id", "project_id", "principal_id", "scope_type", "scope_id", "tags", "metadata", "fact",
            "evidence", "sensitivity", "created_by", "conversation_id", "content", "memory_id", "deleted", "ids",
            "vector_deleted", "stored_in", "match", "score", "hybrid_score", "recall_signals", "similarity", "via",
            "searched", "elapsed_ms"}


def _definition(name: str) -> Dict[str, Any]:
    return interface().definitions[name]


def _assert_public(value: Any, definition: str) -> None:
    """``value`` (JSON) has exactly the members of ``definition``, recursively, and none of the runtime's."""
    schema = _definition(definition)
    assert set(value) == set(schema["properties"]), (definition, sorted(value))
    leaked = (INTERNAL - set(schema["properties"])) & set(value)
    assert not leaked, (definition, sorted(leaked))
    for key, member in schema["properties"].items():
        ref = (member.get("items") or {}).get("$ref", "")
        if ref:
            for row in value[key]:
                _assert_public(row, ref.rsplit("/", 1)[1])
        one = next((o["$ref"] for o in member.get("anyOf") or [] if "$ref" in o), "")
        if one and value[key] is not None:
            _assert_public(value[key], one.rsplit("/", 1)[1])


# --- the models and the interface agree ---


@pytest.mark.parametrize("definition", sorted(MODELS))
def test_each_model_names_the_interface_definitions_fields(definition: str) -> None:
    schema = _definition(definition)
    model = MODELS[definition]
    assert set(model.model_fields) == set(schema["properties"]) == set(schema["required"])
    assert schema["additionalProperties"] is False
    for name, field in model.model_fields.items():
        literals = [a for a in typing.get_args(field.annotation) if isinstance(a, str)] \
            if typing.get_origin(field.annotation) is typing.Literal else None
        if literals:
            assert sorted(schema["properties"][name]["enum"]) == sorted(literals), name


@pytest.mark.parametrize("method,member,definition", [
    ("memory.store", "result", "memory_store_result"),
    ("memory.forget", "result", "memory_forget_result"),
    ("conversations.search", "result", "conversation_search_result"),
])
def test_store_and_forget_results_are_their_definitions(method: str, member: str, definition: str) -> None:
    result = interface().methods[method]["result"]
    assert result["properties"] == {member: {"$ref": f"#/definitions/{definition}"}}
    assert result["additionalProperties"] is False


def test_recall_result_is_a_list_of_facts() -> None:
    result = interface().methods["memory.recall"]["result"]
    assert result["properties"] == {"facts": {"type": "array", "items": {"$ref": "#/definitions/memory_fact"}}}
    assert result["additionalProperties"] is False


def test_the_memories_api_fact_view_uses_the_public_names() -> None:
    """The same names, except the writing bundle: ``bundle`` in the SDK, ``bundle_id`` in the API."""
    assert set(Fact.model_fields) - {"relevance", "bundle"} <= set(FactView.model_fields)
    assert "bundle_id" in FactView.model_fields


def test_a_fact_refuses_a_member_outside_the_model() -> None:
    row = Fact(id="f1", text="x", kind="knowledge", source="inferred", owner="you", status="current",
               valid_from="2026-05-01T00:00:00Z").model_dump(mode="json")
    with pytest.raises(ValueError):
        Fact.model_validate({**row, "tenant_id": "acme"})
    assert validate_result("memory.recall", {"facts": [{**row, "tenant_id": "acme"}]})


# --- every path returns only the public shape ---


@pytest.fixture
def world() -> _World:
    return _World()


def _ctx(world: _World, path: str) -> Any:
    ctx = world.context("conv-a")
    if path == "command":
        ctx.task_id = "task-1"  # motet.memory delegates to the core.memory_* command (run inline by _World)
    return ctx


def _seed(world: _World, path: str) -> Dict[str, str]:
    """Boston then Lisbon on one subject, a diet fact, and a project fact."""
    admin = world.context("conv-admin", principal_id="tenant-admin")
    project = world.manager.store_memory(content="Our fiscal year starts in April", type="fact", long_term=True,
                                         scope=MemoryScopeType.GLOBAL, source=FactSource.ADMIN,
                                         subject="fiscal year start", motet_context=admin)
    memory = _ctx(world, path).memory
    boston = memory.store("The user lives in Boston", kind="profile", subject="home city", source="user_stated")
    lisbon = memory.store("The user lives in Lisbon", kind="profile", subject="home city", source="user_stated")
    diet = memory.store("The user is vegetarian", kind="preference", source="inferred",
                        entities=["meat"], confidence=0.4, evidence_span="I don't eat meat")
    return {"project": project["id"], "boston": boston.id, "lisbon": lisbon.id, "diet": diet.id,
            "lisbon_superseded": [r.id for r in lisbon.superseded]}


@pytest.mark.parametrize("path", ["command", "manager"])
def test_store_returns_only_the_public_store_result(world: _World, path: str) -> None:
    memory = _ctx(world, path).memory
    first = memory.store("The user lives in Boston", kind="profile", subject="home city", source="user_stated")
    moved = memory.store("The user lives in Lisbon", kind="profile", subject="home city", source="user_stated")
    again = memory.store("you live in lisbon.", source="user_stated")

    assert isinstance(moved, StoreResult)
    assert (first.stored, first.status, first.superseded) == (True, "current", [])
    assert moved.superseded == [FactRef(id=first.id, text="You live in Boston")]
    assert (again.stored, again.id, again.duplicate_of) == (False, moved.id, moved.id)
    for result in (first, moved, again):
        _assert_public(result.model_dump(mode="json"), "memory_store_result")
        assert validate_result("memory.store", {"result": result.model_dump(mode="json")}) == []


@pytest.mark.parametrize("path", ["command", "manager"])
def test_recall_returns_only_public_facts_most_relevant_first(world: _World, path: str) -> None:
    ids = _seed(world, path)
    memory = _ctx(world, path).memory

    found = memory.recall("where do I live, Lisbon?", 5)
    assert found and all(isinstance(f, Fact) for f in found)
    assert found[0].id == ids["lisbon"] and found[0].owner == "you" and found[0].status == "current"
    scores = [f.relevance for f in found]
    assert all(s is not None and 0.0 <= s <= 1.0 for s in scores) and scores == sorted(scores, reverse=True)

    newest = memory.recall()
    assert [f.id for f in newest] == [ids["diet"], ids["lisbon"], ids["project"]]
    assert all(f.relevance is None for f in newest)
    assert {f.id: f.owner for f in newest}[ids["project"]] == "organization"
    assert {f.id: f.source for f in newest}[ids["project"]] == "admin"

    history = memory.recall("Boston Lisbon", 10, include_superseded=True)
    boston = next(f for f in history if f.id == ids["boston"])
    assert (boston.status, boston.superseded_by) == ("superseded", ids["lisbon"]) and boston.valid_to is not None

    for fact in found + newest + history:
        _assert_public(fact.model_dump(mode="json"), "memory_fact")
    assert validate_result("memory.recall", {"facts": [f.model_dump(mode="json") for f in history]}) == []


@pytest.mark.parametrize("path", ["command", "manager"])
def test_forget_returns_only_the_public_forget_result(world: _World, path: str) -> None:
    ids = _seed(world, path)
    memory = _ctx(world, path).memory

    missed = memory.forget(description="my favourite colour is blue")
    assert (missed.forgotten, missed.cascaded) == ([], [])
    assert missed.candidates and all(c.owner == "you" and c.status == "current" for c in missed.candidates)

    gone = memory.forget([ids["lisbon"]])
    assert isinstance(gone, ForgetResult)
    assert gone.forgotten == [FactRef(id=ids["lisbon"], text="You live in Lisbon")]
    assert gone.cascaded == [FactRef(id=ids["boston"], text="You live in Boston")]

    by_subject = memory.forget(subject="the user's diet")
    assert by_subject.forgotten == [] and by_subject.candidates

    for result in (missed, gone, by_subject):
        _assert_public(result.model_dump(mode="json"), "memory_forget_result")
        assert validate_result("memory.forget", {"result": result.model_dump(mode="json")}) == []


@pytest.mark.parametrize("path", ["command", "manager"])
def test_the_bundle_process_upcalls_answer_with_the_public_schema(world: _World, path: str) -> None:
    ids = _seed(world, path)
    serve = CallServicer(_ctx(world, path), object(), "call-1")._serve

    answers: List[Any] = [
        ("memory.store", serve("memory.store", {"call": "c1", "text": "The user lives in Porto",
                                                "subject": "home city", "source": "user_stated"})),
        ("memory.recall", serve("memory.recall", {"call": "c1", "query": "where do I live?", "limit": 5,
                                                  "include_superseded": True})),
        ("memory.recall", serve("memory.recall", {"call": "c1"})),
        ("memory.forget", serve("memory.forget", {"call": "c1", "description": "my favourite colour"})),
        ("memory.forget", serve("memory.forget", {"call": "c1", "memory_ids": [ids["diet"]]})),
    ]
    for method, answer in answers:
        assert validate_result(method, answer) == [], (method, answer)
    # The bundle side parses them into the models, which refuse any other member.
    stored = StoreResult.model_validate(answers[0][1]["result"])
    facts = [Fact.model_validate(row) for row in answers[1][1]["facts"]]
    forgot = ForgetResult.model_validate(answers[4][1]["result"])
    assert stored.superseded == [FactRef(id=ids["lisbon"], text="You live in Lisbon")]
    assert facts[0].text == "You live in Porto"
    assert forgot.forgotten == [FactRef(id=ids["diet"], text="You are vegetarian")]


def test_a_held_write_says_so(world: _World) -> None:
    """A fact stored against a current one it contradicts is held: the caller must not take it as live."""
    ctx = world.context("conv-a")
    current = world.manager.store_memory(content="You live in Lisbon", type="fact", long_term=True,
                                         scope=MemoryScopeType.PRINCIPAL, source=FactSource.USER_STATED,
                                         motet_context=ctx)
    held = world.manager.store_memory(content="You live in Porto", type="fact", long_term=True,
                                      scope=MemoryScopeType.PRINCIPAL, source=FactSource.INFERRED,
                                      conflicts_with=[current["id"]], motet_context=ctx)
    assert public_store_result(held) == StoreResult(id=held["id"], stored=True, status="held")
    assert [f.id for f in ctx.memory.recall()] == [current["id"]]


# --- conversation search ---


@pytest.fixture
def searched(world: _World, monkeypatch: pytest.MonkeyPatch) -> _World:
    """Two past conversations of the person, one titled; the search runs from a third."""
    monkeypatch.setattr("motet.core.conversations.registry._client", lambda: world.redis)
    _exchange(world, "conv-boat", "t1", "Should we buy the blue boat or the red sailboat?",
              "The blue boat fits your budget of 9000 euros.", days_ago=2)
    _exchange(world, "conv-visa", "t2", "Do I need a visa for Japan?", "Not for a stay under 90 days.",
              days_ago=40)
    _title("conv-boat", "Boat shopping")
    return world


def _search_ctx(world: _World, path: str) -> Any:
    ctx = world.context("conv-now")
    if path == "command":
        ctx.task_id = "task-1"  # motet.conversations delegates to core.conversation_search (run inline by _World)
    return ctx


@pytest.mark.parametrize("path", ["command", "manager"])
def test_conversation_search_returns_only_the_public_result(searched: _World, path: str) -> None:
    conversations = _search_ctx(searched, path).conversations

    found = conversations.search("what did we decide about the boat?")
    assert isinstance(found, ConversationSearchResult) and found.date_range is None
    first = found.results[0]
    assert (first.conversation_id, first.title) == ("conv-boat", "Boat shopping")
    assert first.date == first.at.date()
    assert {p.speaker for p in first.passages} == {"you", "agent"}
    scores = [m.relevance for m in found.results]
    assert all(0.0 <= s <= 1.0 for s in scores) and scores == sorted(scores, reverse=True)

    windowed = conversations.search("boat", since=NOW.replace(year=2020), until=NOW.replace(year=2030))
    assert windowed.date_range == DateRange(start=NOW.replace(year=2020), end=NOW.replace(year=2030))

    for result in (found, windowed):
        dumped = result.model_dump(mode="json")
        _assert_public(dumped, "conversation_search_result")
        assert validate_result("conversations.search", {"result": dumped}) == []


@pytest.mark.parametrize("path", ["command", "manager"])
def test_the_conversation_search_upcall_answers_with_the_public_schema(searched: _World, path: str) -> None:
    serve = CallServicer(_search_ctx(searched, path), object(), "call-1")._serve

    answer = serve("conversations.search", {"call": "c1", "query": "do I need a visa?", "limit": 3})

    assert validate_result("conversations.search", answer) == [], answer
    found = ConversationSearchResult.model_validate(answer["result"])
    assert [m.conversation_id for m in found.results][:1] == ["conv-visa"]
