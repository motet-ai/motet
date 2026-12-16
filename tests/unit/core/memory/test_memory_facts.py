"""
Motet - Memory facts: the fact record, supersede, recall and forget (unit)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-24

Description:
    The fact record as a person meets it, on the real ``RedisStore`` over
    an in-memory Valkey and a vector index stand-in:

    - a principal fact gets a record (source, kind, subject, evidence);
      a conversation note gets none; ``admin`` is refused to commands;
    - a supersede chain (Boston, then Lisbon, then Porto under one
      subject): the turn injects only Porto, ``core.memory_recall`` with
      superseded facts finds all three with their status, and the vector
      rows carry ``current`` / ``superseded``;
    - a duplicate writes nothing new and a stated duplicate confirms an
      inferred one;
    - supersede never crosses a person, a project or a tenant;
    - forget cascades to the facts a fact superseded, and only those;
    - the turn's block: inferred facts are unconfirmed, stated profile
      facts are pinned automatically, pinned facts come every turn (one
      pinned long ago too, after 150 newer facts), safety-critical ones
      first, then explicit pins, then automatic ones, project facts
      reach every person in the project and no other project, and the
      budget holds; unpin, supersede and forget
      take a fact out of the pinned index; a duplicate that pins or marks
      a fact pins the stored one and never undoes an unpin;
    - editing a fact supersedes it, confirm makes it user_confirmed, and a
      superseded fact cannot be edited;
    - the summary counts facts per person without text;
    - a forget subject names a stored subject by its words, English cues
      mark a question about the past, and replaced facts render as
      "previously" lines under their successor within their budget.

Dependencies:
    - tests.unit.core.memory.test_memory_recall_experience: the stack stand-in (_World, _VectorIndex)
    - motet.core.tools.builtin: memory_store, memory_recall, memory_forget tools
    - motet.core.memory.manager: MemoryManager

Usage:
    pytest tests/unit/core/memory/test_memory_facts.py -q

Notes:
    - The integration test ``tests/integration/memory/test_memory_facts.py``
      runs the supersede chain, cascade and isolation on real Valkey Search.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional
from unittest.mock import patch

import pytest
import structlog

from motet.core.commands.command_data_classes import MemoryStoreData
from motet.core.orchestration.context.memory_context import MemoryRecallProvider
from motet.core.orchestration.context.types import ContextPipelineState
from motet.core.tools.builtin import memory_forget as memory_forget_tool
from motet.core.tools.builtin import memory_recall as memory_recall_tool
from motet.core.tools.builtin import memory_store as memory_store_tool
from motet.core.types import FactKind, FactSource, MemoryScopeType, Message
from tests.unit.core.memory.test_memory_recall_experience import _World

from types import SimpleNamespace


@pytest.fixture
def world() -> _World:
    return _World()


def _remember(world: _World, ctx: Any, content: str, *, source: str = "user_stated", kind: str = "knowledge",
              subject: Optional[str] = None, pinned: bool = False, safety_critical: bool = False) -> Dict[str, Any]:
    params: Dict[str, Any] = {"content": content, "source": source, "kind": kind}
    if subject:
        params["subject"] = subject
    if pinned:
        params["pinned"] = True
    if safety_critical:
        params["safety_critical"] = True
    with patch.object(memory_store_tool, "get_motet_context_optional", return_value=ctx):
        result = memory_store_tool.run(params)
    assert result.get("status") == "success", result
    return result


def _recall_tool(world: _World, ctx: Any, query: str) -> List[Dict[str, Any]]:
    """``core.memory_recall`` through ``motet.memory`` (the helper), as an agent's turn calls it."""
    from motet.core.commands.context.helpers import MotetMemoryHelper

    ctx._worker_context = {"memory_manager": world.manager}
    ctx.memory = MotetMemoryHelper(ctx)
    with patch.object(memory_recall_tool, "get_motet_context_optional", return_value=ctx), \
            patch("motet.core.bundles.permissions.require"):
        result = memory_recall_tool.run({"query": query})
    assert result.get("status") == "success", result
    return result["items"]


def _forget(ctx: Any, **params: Any) -> Dict[str, Any]:
    with patch.object(memory_forget_tool, "get_motet_context_optional", return_value=ctx):
        result = memory_forget_tool.run(params)
    assert result.get("status") == "success", result
    return result


def _turn(ctx: Any, question: str) -> Dict[str, Any]:
    state = ContextPipelineState(messages=[Message(role="user", content=question)])
    out = MemoryRecallProvider().apply(state, data=SimpleNamespace(include_memory_recall=True), motet=ctx,
                                       logger=structlog.get_logger("test"))
    assert "memory_error" not in out.context_info, out.context_info
    block = next((m.content for m in out.messages if (m.metadata or {}).get("source") == "memory_recall"), "")
    return {"ids": [i["id"] for i in out.context_info["memory_items"]], "block": block, "info": out.context_info}


def _row(world: _World, ctx: Any, memory_id: str) -> Any:
    return world.manager._scoped_kv_store(ctx).get(memory_id)


# --- the record ---


def test_a_remembered_fact_has_its_record_and_a_note_has_none(world: _World) -> None:
    ctx = world.context("conv-a")
    ctx.task_id = "turn-1"
    fact_id = _remember(world, ctx, "The user lives in Boston", kind="profile", subject="The user's home city")["memory_id"]
    note = world.manager.store_memory(content="scratch", type="note", motet_context=ctx)

    fact = _row(world, ctx, fact_id)
    assert fact.type == "fact" and fact.scope_type == "principal"
    record = fact.fact
    assert record.source == FactSource.USER_STATED and record.kind == FactKind.PROFILE
    assert record.subject == "home city" and record.current and record.pinned  # a stated profile fact is pinned
    assert not record.pinned_explicitly and not record.safety_critical  # automatically, not on request
    assert record.evidence.conversation_id == "conv-a" and record.evidence.turn_id == "turn-1"
    assert record.created_by == "core.memory_store" and record.confidence == 1.0  # the turn's task: delegated
    note_row = _row(world, ctx, note["id"])
    assert note_row.fact is None and note_row.scope_type == "conversation"
    assert world.vector.rows[fact_id].fact.current


def test_commands_and_bundles_cannot_write_an_admin_fact(world: _World) -> None:
    with pytest.raises(ValueError, match="admin"):
        MemoryStoreData(content="x", source="admin")
    from motet.core.commands.context.helpers import MotetMemoryHelper

    ctx = world.context("conv-a")
    ctx._worker_context = {"memory_manager": world.manager}
    helper = MotetMemoryHelper(ctx)
    with patch("motet.core.bundles.permissions.require"):
        with pytest.raises(ValueError, match="admin"):
            helper.store("x", source="admin")


def test_a_store_without_a_source_is_inferred(world: _World) -> None:
    ctx = world.context("conv-a")
    stored = world.manager.store_memory(content="The user may like jazz", type="note", long_term=True,
                                        scope=MemoryScopeType.PRINCIPAL, motet_context=ctx)
    record = _row(world, ctx, stored["id"]).fact
    assert record.source == FactSource.INFERRED and record.confidence == 0.6 and not record.pinned


# --- supersede ---


def test_a_supersede_chain_keeps_history_and_injects_only_the_current_fact(world: _World) -> None:
    a = world.context("conv-a")
    boston = _remember(world, a, "The user lives in Boston", kind="profile", subject="home city")["memory_id"]
    lisbon_result = _remember(world, world.context("conv-b"), "The user moved to Lisbon and lives there now",
                              kind="profile", subject="Home City")
    lisbon = lisbon_result["memory_id"]
    # The tool writes facts to the person: "The user lives in Boston" is stored as "You live in Boston".
    assert lisbon_result["superseded"] == [{"id": boston, "text": "You live in Boston"}]
    porto = _remember(world, world.context("conv-c"), "The user lives in Porto", kind="profile",
                      subject="the user's home city")["memory_id"]

    rows = {mid: _row(world, a, mid).fact for mid in (boston, lisbon, porto)}
    assert rows[boston].superseded_by == lisbon and rows[boston].valid_to is not None
    assert rows[lisbon].superseded_by == porto and rows[lisbon].supersedes == [boston]
    assert rows[porto].current and rows[porto].supersedes == [lisbon]
    assert [world.vector.rows[m].fact.current for m in (boston, lisbon, porto)] == [False, False, True]

    turn = _turn(world.context("conv-d"), "Which city does the user live in?")
    assert boston not in turn["ids"] and lisbon not in turn["ids"]
    assert porto in turn["ids"]  # pinned profile fact, and the only current one

    history = _recall_tool(world, world.context("conv-d"), "where does the user live, Boston Lisbon Porto")
    assert {i["id"] for i in history} == {boston, lisbon, porto}
    assert "replaced" in memory_recall_tool._fmt({"items": history})


def test_a_duplicate_writes_nothing_new_and_a_stated_one_confirms_an_inferred_one(world: _World) -> None:
    ctx = world.context("conv-a")
    first = _remember(world, ctx, "The user is vegetarian", source="inferred", kind="preference")["memory_id"]
    again = _remember(world, world.context("conv-b"), "the user is vegetarian.", source="user_stated",
                      kind="preference")

    assert again["memory_id"] == first and again["duplicate_of"] == first
    record = _row(world, ctx, first).fact
    assert record.source == FactSource.USER_STATED and record.confidence == 1.0
    assert len(world.manager.list_facts(motet_context=ctx)) == 1


def test_supersede_stays_with_its_person_project_and_tenant(world: _World) -> None:
    ada = world.context("conv-a")
    ada_city = _remember(world, ada, "The user lives in Boston", subject="home city")["memory_id"]
    staging_city = _remember(world, world.context("conv-s", project_id="staging"), "The user lives in Oslo",
                             subject="home city")["memory_id"]
    grace = world.context("conv-g", principal_id="grace")
    grace_city = _remember(world, grace, "The user lives in Lisbon", subject="home city")

    assert grace_city["superseded"] == []
    assert _row(world, ada, ada_city).fact.current
    assert _row(world, world.context("conv-s", project_id="staging"), staging_city).fact.current


# --- forget ---


def test_forget_cascades_to_the_facts_a_fact_superseded_and_no_further(world: _World) -> None:
    a = world.context("conv-a")
    boston = _remember(world, a, "The user lives in Boston", subject="home city")["memory_id"]
    lisbon = _remember(world, a, "The user lives in Lisbon", subject="home city")["memory_id"]
    porto = _remember(world, a, "The user lives in Porto", subject="home city")["memory_id"]
    diet = _remember(world, a, "The user is vegetarian")["memory_id"]
    grace = world.context("conv-g", principal_id="grace")
    grace_city = _remember(world, grace, "The user lives in Rome", subject="home city")["memory_id"]

    result = _forget(world.context("conv-b"), memory_ids=[lisbon])
    assert [f["id"] for f in result["forgotten"]] == [lisbon]
    assert [c["id"] for c in result["cascaded"]] == [boston]
    assert "older facts they replaced" in result["message"]
    kv = world.manager._scoped_kv_store(a)
    assert kv.get(lisbon) is None and kv.get(boston) is None and lisbon not in world.vector.rows
    assert kv.get(porto) is not None and kv.get(diet) is not None and kv.get(grace_city) is not None

    result = _forget(world.context("conv-b"), description="the user lives in Porto")
    assert {f["id"] for f in result["forgotten"]} == {porto}
    assert kv.get(porto) is None and kv.get(grace_city) is not None


def test_operator_forget_cascades_too(world: _World) -> None:
    a = world.context("conv-a")
    old = _remember(world, a, "The user works as a nurse", subject="job")["memory_id"]
    new = _remember(world, a, "The user teaches chemistry", subject="job")["memory_id"]
    admin = world.context("conv-admin", principal_id="tenant-admin")

    result = world.manager.operator_forget(memory_ids=[new], motet_context=admin)

    assert set(result["ids"]) == {new, old} and [c["id"] for c in result["cascaded"]] == [old]
    assert old not in world.vector.rows and new not in world.vector.rows


# --- the turn's block ---


def test_the_block_marks_inferred_facts_and_pins_profile_and_safety_facts(world: _World) -> None:
    a = world.context("conv-a")
    allergy = _remember(world, a, "The user is allergic to peanuts", kind="profile", subject="allergy",
                        safety_critical=True)["memory_id"]
    name = _remember(world, a, "The user's name is Ada Lovelace", kind="profile", subject="name")["memory_id"]
    _remember(world, a, "The user probably enjoys mathematics puzzles", source="inferred", kind="preference")

    unrelated = _turn(world.context("conv-b"), "Recommend a film for tonight.")
    assert "- [stated " in unrelated["block"] and "peanuts" in unrelated["block"] and "Ada Lovelace" in unrelated["block"]
    assert unrelated["info"]["memory_pinned"] == 2
    assert unrelated["ids"] == [allergy, name]  # the safety-critical pin first, though older

    puzzles = _turn(world.context("conv-b"), "Do I enjoy mathematics puzzles?")
    assert "[inferred, unconfirmed " in puzzles["block"]
    assert puzzles["block"].startswith("What you know about this user and project")


def test_project_facts_reach_every_person_in_the_project_and_no_other(world: _World) -> None:
    admin = world.context("conv-admin", principal_id="tenant-admin")
    stored = world.manager.store_memory(content="Our fiscal year starts in April", type="fact", long_term=True,
                                        scope=MemoryScopeType.GLOBAL, source=FactSource.ADMIN,
                                        subject="fiscal year start", motet_context=admin)
    assert _row(world, admin, stored["id"]).scope_type == "global"

    grace = _turn(world.context("conv-g", principal_id="grace"), "When does our fiscal year start?")
    assert stored["id"] in grace["ids"] and "- [project " in grace["block"]
    staging = _turn(world.context("conv-s", project_id="staging", principal_id="grace"),
                    "When does our fiscal year start?")
    assert stored["id"] not in staging["ids"]

    newer = world.manager.store_memory(content="Our fiscal year starts in July", type="fact", long_term=True,
                                       scope=MemoryScopeType.GLOBAL, source=FactSource.ADMIN,
                                       subject="fiscal year start", motet_context=admin)
    assert newer["superseded"] == [{"id": stored["id"], "content": "Our fiscal year starts in April"}]
    assert [f.id for f in world.manager.list_project_facts(motet_context=admin, include_superseded=False)] == [
        newer["id"]
    ]


def test_the_turn_injects_at_most_eight_facts(world: _World) -> None:
    a = world.context("conv-a")
    for i in range(12):
        _remember(world, a, f"The user owns garden tool number {i} for the garden")
    turn = _turn(world.context("conv-b"), "Which garden tools does the user own for the garden?")
    assert len(turn["ids"]) == 8
    assert turn["info"]["memory_injected_tokens"] <= 600 + 200


def _newer_facts(world: _World, ctx: Any, count: int) -> None:
    """``count`` facts written after everything else, straight into the store (no recall-time cost)."""
    from datetime import datetime, timedelta, timezone

    from motet.core.memory.facts import new_fact_record
    from motet.core.types import MemoryItem

    kv = world.manager._scoped_kv_store(ctx)
    start = datetime.now(timezone.utc) + timedelta(minutes=1)
    for i in range(count):
        kv.upsert(MemoryItem(id=f"newer-{i}", type="fact", content=f"You visited museum number {i}",
                             created_at=start + timedelta(seconds=i), tenant_id=ctx.tenant_id,
                             project_id=ctx.project_id, principal_id=ctx.principal_id, scope_type="principal",
                             fact=new_fact_record(source="user_stated", kind="event", created_by="test")))


def test_a_fact_pinned_long_ago_is_injected_after_150_newer_facts(world: _World) -> None:
    a = world.context("conv-a")
    name = _remember(world, a, "Your name is Ada Lovelace", kind="profile", subject="name", pinned=True)["memory_id"]
    admin = world.context("conv-admin", principal_id="tenant-admin")
    rule = world.manager.store_memory(content="Our support hours are 9 to 5 Lisbon time", type="fact",
                                      long_term=True, scope=MemoryScopeType.GLOBAL, source=FactSource.ADMIN,
                                      subject="support hours", pinned=True, motet_context=admin)["id"]
    _newer_facts(world, a, 150)

    turn = _turn(world.context("conv-b"), "What should I cook for dinner tonight?")
    assert name in turn["ids"] and rule in turn["ids"] and "Ada Lovelace" in turn["block"]
    assert turn["info"]["memory_pinned"] == 2


def test_unpinning_superseding_or_forgetting_a_fact_takes_it_out_of_the_pinned_index(world: _World) -> None:
    a = world.context("conv-a")
    kv = world.manager._scoped_kv_store(a)
    city = _remember(world, a, "You live in Boston", kind="profile", subject="home city", pinned=True)["memory_id"]
    name = _remember(world, a, "Your name is Ada", kind="profile", subject="name", pinned=True)["memory_id"]
    guess = _remember(world, a, "You probably like jazz", source="inferred", kind="profile")["memory_id"]
    world.manager.update_fact(guess, motet_context=a, pinned=True)  # pinned but not trusted: never injected as pinned
    assert [f.id for f in kv.pinned_facts(a.principal_id)] == [name, city]

    moved = _remember(world, a, "You live in Lisbon", kind="profile", subject="home city", pinned=True)["memory_id"]
    assert [f.id for f in kv.pinned_facts(a.principal_id)] == [moved, name]
    world.manager.update_fact(name, motet_context=a, pinned=False)
    assert [f.id for f in kv.pinned_facts(a.principal_id)] == [moved]
    _forget(world.context("conv-b"), memory_ids=[moved])
    assert kv.pinned_facts(a.principal_id) == []
    assert kv.pinned_facts("grace") == []


def test_safety_critical_pins_come_before_newer_pins(world: _World) -> None:
    a = world.context("conv-a")
    allergy = _remember(world, a, "You are allergic to peanuts", kind="profile", subject="allergy",
                        safety_critical=True)["memory_id"]
    newer = [_remember(world, a, f"Your cousin number {i} lives in Porto", subject=f"cousin {i}",
                       pinned=True)["memory_id"] for i in range(6)]

    turn = _turn(world.context("conv-b"), "Recommend a film for tonight.")
    assert turn["info"]["memory_pinned"] == 5
    assert turn["ids"][0] == allergy  # first, though the oldest pin
    assert turn["ids"][1:] == list(reversed(newer))[:4]  # then the newest pins


def test_explicit_pins_come_before_automatic_ones(world: _World) -> None:
    a = world.context("conv-a")
    team = _remember(world, a, "You support Benfica", subject="team", pinned=True)["memory_id"]
    newer = [_remember(world, a, f"Your cousin number {i} lives in Porto", kind="profile",
                       subject=f"cousin {i}")["memory_id"] for i in range(5)]

    turn = _turn(world.context("conv-b"), "Recommend a film for tonight.")
    assert turn["ids"] == [team, *list(reversed(newer))[:4]]  # the explicit pin, then the newest automatic ones
    assert _row(world, a, team).fact.pinned_explicitly and not _row(world, a, newer[0]).fact.pinned_explicitly


def test_a_duplicate_that_pins_or_marks_a_fact_pins_the_stored_one_and_never_undoes_an_unpin(world: _World) -> None:
    a = world.context("conv-a")
    stored = _remember(world, a, "You avoid peanuts", subject="peanuts")["memory_id"]
    assert not _row(world, a, stored).fact.pinned

    again = _remember(world, a, "You avoid peanuts", subject="peanuts", safety_critical=True)
    record = _row(world, a, stored).fact
    assert again["duplicate_of"] == stored and record.pinned and record.safety_critical

    city = _remember(world, a, "You live in Lisbon", kind="profile", subject="home city")["memory_id"]
    world.manager.update_fact(city, motet_context=a, pinned=False)
    _remember(world, a, "You live in Lisbon", kind="profile", subject="home city")
    assert not _row(world, a, city).fact.pinned  # the automatic pin does not override the person's unpin
    _remember(world, a, "You live in Lisbon", kind="profile", subject="home city", pinned=True)
    assert _row(world, a, city).fact.pinned and _row(world, a, city).fact.pinned_explicitly


def test_marking_a_fact_safety_critical_pins_it_and_an_edit_keeps_both(world: _World) -> None:
    a = world.context("conv-a")
    stored = _remember(world, a, "You keep kosher", kind="preference", subject="diet")["memory_id"]
    world.manager.update_fact(stored, motet_context=a, safety_critical=True)
    record = _row(world, a, stored).fact
    assert record.safety_critical and record.pinned and record.updated_at is not None

    edited = world.manager.update_fact(stored, motet_context=a, text="You keep kosher and eat no shellfish")["id"]
    record = _row(world, a, edited).fact
    assert record.safety_critical and record.pinned


# --- the person's edits and the organization's counts ---


def test_editing_a_fact_supersedes_it_and_confirm_and_pin_change_it_in_place(world: _World) -> None:
    a = world.context("conv-a")
    old = _remember(world, a, "The user eats meat", kind="preference", subject="diet")["memory_id"]
    edited = world.manager.update_fact(old, motet_context=a, text="The user eats fish now")
    new = edited["id"]
    assert edited["changed"] == "text" and new != old
    assert _row(world, a, old).fact.superseded_by == new
    new_record = _row(world, a, new).fact
    assert new_record.source == FactSource.USER_STATED and new_record.subject == "diet"
    assert new_record.supersedes == [old]

    with pytest.raises(ValueError, match="superseded"):
        world.manager.update_fact(old, motet_context=a, pinned=True)
    with pytest.raises(KeyError):
        world.manager.update_fact(new, motet_context=world.context("conv-g", principal_id="grace"), pinned=True)

    guess = _remember(world, a, "The user likes jazz", source="inferred", kind="preference")["memory_id"]
    world.manager.update_fact(guess, motet_context=a, confirm=True, pinned=True)
    record = _row(world, a, guess).fact
    assert record.source == FactSource.USER_CONFIRMED and record.pinned and record.confidence == 1.0
    assert world.vector.rows[guess].fact.source == FactSource.USER_CONFIRMED


def test_the_summary_counts_each_persons_facts_without_text(world: _World) -> None:
    a = world.context("conv-a")
    _remember(world, a, "The user lives in Boston", kind="profile", subject="home city")
    _remember(world, a, "The user lives in Lisbon", kind="profile", subject="home city")
    _remember(world, a, "The user likes jazz", source="inferred", kind="preference")
    _remember(world, world.context("conv-g", principal_id="grace"), "The user is vegan", kind="preference")

    summary = world.manager.facts_summary(motet_context=world.context("conv-admin", principal_id="tenant-admin"))

    ada = summary["people"]["ada"]
    assert (ada["total"], ada["current"], ada["superseded"]) == (3, 2, 1)
    assert ada["kinds"] == {"profile": 2, "preference": 1}
    assert ada["sources"] == {"user_stated": 2, "inferred": 1}
    assert summary["people"]["grace"]["total"] == 1 and summary["project"]["total"] == 0
    assert "Boston" not in repr(summary) and "jazz" not in repr(summary)


def test_a_chat_agent_turn_gets_project_facts_beside_its_own_facts(world: _World) -> None:
    """Turns carry an agent id; project facts belong to no agent and are kept in prefer and strict modes."""
    admin = world.context("conv-admin", principal_id="tenant-admin")
    project = world.manager.store_memory(content="Our fiscal year starts in April", type="fact", long_term=True,
                                         scope=MemoryScopeType.GLOBAL, source=FactSource.ADMIN, motet_context=admin)
    for mode in ("prefer", "strict"):
        ctx = world.context(f"conv-{mode}")
        ctx.agent_id = "core.default"
        ctx.metadata = {"memory_agent_scope_mode": mode}
        own = _remember(world, ctx, f"The user's fiscal notes for {mode} are filed in April")["memory_id"]
        ids = _turn(ctx, "When does our fiscal year start in April?")["ids"]
        assert project["id"] in ids and own in ids, (mode, ids)


# --- Subjects named by a forget, questions about the past, history lines ---


@pytest.mark.parametrize("given, stored, expected", [
    ("home city", "home city", True),
    ("The user's Home City", "home city", True),
    ("city", "home city", True),
    ("favorite fruit", "favourite fruit", True),
    ("pet", "pets", True),
    ("sister", "sister's name", True),
    ("job", "occupation", False),
    ("city of residence", "home city", False),
    ("", "home city", False),
])
def test_a_forget_subject_names_a_stored_one_by_its_words(given: str, stored: str, expected: bool) -> None:
    from motet.core.memory.facts import subjects_match

    assert subjects_match(given, stored) is expected


@pytest.mark.parametrize("question, expected", [
    ("Where did I live before?", True),
    ("Where did I live before I moved to Lisbon?", True),
    ("What was my old job?", True),
    ("Which gym did I use to go to?", True),
    ("Do I still drink flat whites?", True),
    ("Where do I live?", False),
    ("What is my favourite fruit?", False),
    ("Which did I do first, the Lisbon 10k or the trip to Sintra?", False),
])
def test_a_question_about_the_past_is_recognized(question: str, expected: bool) -> None:
    from motet.core.memory.facts import asks_about_past

    assert asks_about_past(question) is expected


def _fact_item(item_id: str, text: str, *, superseded_by: Optional[str] = None) -> Any:
    from datetime import datetime, timezone

    from motet.core.memory.facts import new_fact_record
    from motet.core.types import MemoryItem

    record = new_fact_record(source=FactSource.USER_STATED, kind="profile", subject="home city",
                             valid_from=datetime(2026, 9, 1, tzinfo=timezone.utc))
    if superseded_by:
        record.superseded_by = superseded_by
        record.valid_to = datetime(2026, 10, 12, tzinfo=timezone.utc)
    return MemoryItem(id=item_id, type="fact", content=text, scope_type="principal", principal_id="ada", fact=record)


def test_history_lines_sit_under_the_fact_that_replaced_them_within_their_budget() -> None:
    from motet.core.memory.facts import render_fact_block, select_history

    lisbon = _fact_item("lisbon", "The user lives in Lisbon")
    boston = _fact_item("boston", "The user lives in Boston", superseded_by="lisbon")
    paris = _fact_item("paris", "The user lived in Paris", superseded_by="gone")
    long_one = _fact_item("long", "x" * 2000, superseded_by="lisbon")

    history = select_history([(boston, "lisbon"), (long_one, "lisbon"), (paris, None), (boston, None)])

    assert [(item.id, parent) for item, parent in history] == [("boston", "lisbon"), ("paris", None)]
    lines = render_fact_block([lisbon], [], history).splitlines()[1:]
    assert lines == [
        "- [stated 2026-09-01] The user lives in Lisbon",
        "  - [previously, stated, until 2026-10-12] The user lives in Boston",
        "- [previously, stated, until 2026-10-12] The user lived in Paris",
    ]
    assert render_fact_block([lisbon]) == render_fact_block([lisbon], [], [])
