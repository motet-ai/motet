"""
Motet - Standing instructions in every turn (unit)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-02

Description:
    A person's standing instructions ("short answers with bullet points",
    "no emojis") and the project's reach every turn, whatever the question,
    on the real ``RedisStore`` over an in-memory Valkey:

    - a stated instruction is in the block for an unrelated question, in
      its own part before the facts, and takes no pinned slot;
    - one written long ago comes after 150 newer facts and six newer pins,
      and the pins keep their five slots;
    - the project's come first and reach another member, the header saying
      the organization sets them;
    - an inferred instruction, a superseded one, a forgotten one and a
      policy that keeps no instructions inject none;
    - at most 20 fit, the oldest is skipped and the skip is logged with
      counts only;
    - the store files a current trusted instruction in its owner's
      instruction index and takes it out on supersede or delete.
    - the Memory panel's mark (``instruction_states``) names exactly the
      instructions a turn applies, and says why another is not: over the
      limit, unconfirmed (confirming it applies it) or off by policy.

Dependencies:
    - tests.unit.core.memory.test_memory_recall_experience: the stack stand-in (_World)
    - tests.unit.core.memory.test_memory_facts: the store tool and turn helpers
    - motet.core.memory.facts: the block's instruction part

Usage:
    pytest tests/unit/core/memory/test_standing_instructions.py -q
"""

from __future__ import annotations

from typing import Any, Dict

import pytest
from structlog.testing import capture_logs

from motet.core.memory.facts import INSTRUCTION_BLOCK_HEADER, INSTRUCTION_BLOCK_PROJECT_NOTE, InstructionState
from motet.core.memory.policy import MemoryPolicyDocument, resolve
from motet.core.types import FactSource, MemoryScopeType
from tests.unit.core.memory.test_memory_facts import _forget, _newer_facts, _remember, _turn
from tests.unit.core.memory.test_memory_recall_experience import _World

SHORT = "You want short answers with bullet points"


@pytest.fixture
def world() -> _World:
    return _World()


def _instruction(world: _World, ctx: Any, content: str, **kwargs: Any) -> str:
    return str(_remember(world, ctx, content, kind="instruction", **kwargs)["memory_id"])


def _project_instruction(world: _World, content: str, subject: str) -> str:
    admin = world.context("conv-admin", principal_id="tenant-admin")
    return str(world.manager.store_memory(content=content, type="fact", long_term=True, scope=MemoryScopeType.GLOBAL,
                                          source=FactSource.ADMIN, kind="instruction", subject=subject,
                                          motet_context=admin)["id"])


def _part(turn: Dict[str, Any]) -> str:
    """The block's instruction part ("" when it has none)."""
    block = turn["block"]
    return block.split("\n\n", 1)[0] if block.startswith(INSTRUCTION_BLOCK_HEADER) else ""


def test_a_stated_instruction_reaches_an_unrelated_question_before_the_facts(world: _World) -> None:
    a = world.context("conv-a")
    rule = _instruction(world, a, SHORT)
    _remember(world, a, "Your name is Ada Lovelace", kind="profile", subject="name")

    turn = _turn(world.context("conv-b"), "How do I keep basil alive indoors?")

    assert SHORT in _part(turn) and "- [stated " in _part(turn)
    assert INSTRUCTION_BLOCK_PROJECT_NOTE not in turn["block"]
    assert turn["block"].split("\n\n", 1)[1].startswith("What you know about this user")
    assert turn["ids"][0] == rule and turn["info"]["memory_instructions"] == 1
    assert turn["info"]["memory_pinned"] == 1  # the name; the instruction takes no pinned slot


def test_an_old_instruction_comes_after_150_newer_facts_and_the_pins_keep_their_slots(world: _World) -> None:
    a = world.context("conv-a")
    rule = _instruction(world, a, SHORT)
    pins = [_remember(world, a, f"Your cousin number {i} lives in Porto", subject=f"cousin {i}",
                      pinned=True)["memory_id"] for i in range(6)]
    _newer_facts(world, a, 150)

    turn = _turn(world.context("conv-b"), "What should I cook for dinner tonight?")

    assert rule in turn["ids"] and SHORT in _part(turn)
    assert turn["info"]["memory_pinned"] == 5 and set(turn["ids"]) >= set(pins[1:])


def test_a_pinned_instruction_is_shown_once_among_the_instructions(world: _World) -> None:
    a = world.context("conv-a")
    rule = _instruction(world, a, SHORT, pinned=True)

    turn = _turn(world.context("conv-b"), "How do I keep basil alive indoors?")

    assert turn["ids"] == [rule] and turn["block"].count(SHORT) == 1 and turn["info"]["memory_pinned"] == 0


def test_the_projects_instructions_come_first_and_reach_another_member(world: _World) -> None:
    mine = _instruction(world, world.context("conv-a"), SHORT)
    house = _project_instruction(world, "Reply in British English", "spelling")

    grace = _turn(world.context("conv-g", principal_id="grace"), "Explain how a heat pump works.")
    assert house in grace["ids"] and mine not in grace["ids"]
    assert INSTRUCTION_BLOCK_PROJECT_NOTE in _part(grace) and "- [project " in _part(grace)

    ada = _turn(world.context("conv-b"), "Explain how a heat pump works.")
    assert ada["ids"][:2] == [house, mine]
    staging = _turn(world.context("conv-s", project_id="staging"), "Explain how a heat pump works.")
    assert house not in staging["ids"]


def test_inferred_superseded_and_forgotten_instructions_are_not_injected(world: _World) -> None:
    a = world.context("conv-a")
    kv = world.manager._scoped_kv_store(a)
    _remember(world, a, "You probably want formal replies", source="inferred", kind="instruction")
    assert kv.instruction_facts(a.principal_id) == []
    assert _part(_turn(world.context("conv-b"), "How do I keep basil alive indoors?")) == ""

    old = _instruction(world, a, "You want answers in Fahrenheit", subject="temperature units")
    new = _instruction(world, a, "You want answers in Celsius", subject="temperature units")
    assert [f.id for f in kv.instruction_facts(a.principal_id)] == [new]
    turn = _turn(world.context("conv-b"), "How tall is Mount Everest?")
    assert new in turn["ids"] and old not in turn["ids"] and "Fahrenheit" not in turn["block"]

    _forget(world.context("conv-b"), memory_ids=[new])
    assert kv.instruction_facts(a.principal_id) == []
    assert _part(_turn(world.context("conv-b"), "How tall is Mount Everest?")) == ""


def test_a_policy_that_keeps_no_instructions_injects_none(world: _World) -> None:
    _instruction(world, world.context("conv-a"), SHORT)
    world.manager.policy_resolver = lambda identity: resolve(
        MemoryPolicyDocument(kinds=["profile"]), project_id=None, agent_id=None, agent_extraction_default=True)

    assert SHORT not in _turn(world.context("conv-b"), "How do I keep basil alive indoors?")["block"]


def test_at_most_twenty_instructions_the_oldest_skipped_and_logged_by_count(world: _World) -> None:
    a = world.context("conv-a")
    rules = [_instruction(world, a, f"You want rule number {i} followed", subject=f"rule {i}") for i in range(21)]

    with capture_logs() as logs:
        turn = _turn(world.context("conv-b"), "How do I keep basil alive indoors?")

    assert turn["info"]["memory_instructions"] == 20 and rules[0] not in turn["ids"]
    assert turn["ids"][:20] == list(reversed(rules))[:20]  # newest first
    skipped = [entry for entry in logs if entry["event"] == "memory_instructions_over_budget"]
    assert len(skipped) == 1 and skipped[0]["instructions"] == 21 and skipped[0]["injected"] == 20
    assert "rule number" not in str(skipped[0])  # counts, never text


def _states(world: _World, ctx: Any) -> Dict[str, InstructionState]:
    """The Memory panel's marks: the caller's facts and the project's, as ``GET /facts`` lists them."""
    rows = [*world.manager.list_facts(motet_context=ctx), *world.manager.list_project_facts(motet_context=ctx)]
    return world.manager.instruction_states(rows, motet_context=ctx)


def test_the_panel_marks_what_every_turn_applies_and_why_not(world: _World) -> None:
    a = world.context("conv-a")
    house = _project_instruction(world, "Reply in British English", "spelling")
    rules = [_instruction(world, a, f"You want rule number {i} followed", subject=f"rule {i}") for i in range(20)]
    guess = _instruction(world, a, "You probably want formal replies", source="inferred")
    name = _remember(world, a, "Your name is Ada Lovelace", kind="profile", subject="name")["memory_id"]

    states = _states(world, world.context("conv-b"))

    turn = _turn(world.context("conv-b"), "How do I keep basil alive indoors?")
    applied = {fid for fid, state in states.items() if state is InstructionState.APPLIED}
    assert applied == set(turn["ids"][:turn["info"]["memory_instructions"]])
    assert house in applied and rules[0] not in applied  # the project's first; 20 in all, the oldest left out
    assert states[rules[0]] is InstructionState.OVER_LIMIT
    assert states[guess] is InstructionState.UNCONFIRMED and name not in states


def test_confirming_an_inferred_instruction_applies_it_every_turn(world: _World) -> None:
    a = world.context("conv-a")
    guess = _instruction(world, a, "You probably want formal replies", source="inferred")
    assert _states(world, a)[guess] is InstructionState.UNCONFIRMED

    world.manager.update_fact(guess, confirm=True, motet_context=a)

    assert _states(world, a)[guess] is InstructionState.APPLIED
    assert guess in _turn(world.context("conv-b"), "How do I keep basil alive indoors?")["ids"]


def test_a_policy_that_keeps_no_instructions_marks_them_off(world: _World) -> None:
    a = world.context("conv-a")
    rule = _instruction(world, a, SHORT)
    world.manager.policy_resolver = lambda identity: resolve(
        MemoryPolicyDocument(kinds=["profile"]), project_id=None, agent_id=None, agent_extraction_default=True)

    assert _states(world, a) == {rule: InstructionState.OFF}
