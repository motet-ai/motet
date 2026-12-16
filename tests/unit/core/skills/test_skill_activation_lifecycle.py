"""
Motet - Skill Activation Lifecycle Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-06

Description:
    A skill stays active for the rest of a conversation. The model activates
    it in turn 1; the loop records its id; finalize stores the ids on the
    turn's root assistant message; turns 2 and 3 load it again as a
    protected ``agent_skill`` system message, which the token budget keeps.
    A repeat activation answers "already active". Only ``/name`` and
    ``$name`` activate a skill from the user's message, and the activation
    text shows ``compatibility`` but not ``allowed-tools``.

Dependencies:
    - pytest
    - motet.core.orchestration.turn.hooks.run_pre_reasoning_hooks: the turn's skill section
    - motet.core.tools.builtin.activate_skill: the activation tool
    - motet.core.reasoning.react.loop_skills.record_activated_skills: the loop's record
    - motet.core.conversations.transcript_codec: the stored transcript row
    - motet.core.orchestration.context.token_budget: the budget that keeps skill messages

Usage:
    pytest tests/unit/core/skills/test_skill_activation_lifecycle.py -q

Notes:
    - Transcript rows are built with the real codec and served by a fake
      ``recall_conversation``, so the root-turn tail read is the one a turn runs.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, Iterator, List, Tuple

import pytest

from motet.core.conversations.transcript_codec import build_transcript_items_for_turn, serialize_transcript_items
from motet.core.orchestration.turn.hooks import run_pre_reasoning_hooks
from motet.core.reasoning.react.loop_skills import record_activated_skills
from motet.core.skills.registry import RegisteredSkill, get_skill_registry
from motet.core.conversations.transcript_replay import load_root_turn_tail
from motet.core.skills.turn_skills import active_skills_transcript_metadata, stamped_active_skill_ids
from motet.core.tools.builtin import activate_skill
from motet.core.types import Message

BUNDLE_ID = "lifecycle-bundle"
PDF_ID = f"{BUNDLE_ID}.pdf"
PDF_BODY = "## Steps\nAlways check fillable fields with scripts/check.py first."


class _Memory:
    """``recall_conversation`` over transcript rows the test stores."""

    def __init__(self) -> None:
        self.rows: List[Dict[str, Any]] = []

    def recall_conversation(self, *, conversation_id: str, types: List[str], limit: int) -> List[Any]:
        assert types == ["conversation_transcript"]
        return [SimpleNamespace(metadata=row) for row in self.rows[-limit:]]

    def store_turn(self, user_text: str, reply: str, active_skill_ids: List[str]) -> None:
        items = build_transcript_items_for_turn(
            [Message(role="user", content=user_text)],
            [],
            reply,
            assistant_metadata=active_skills_transcript_metadata({"active_skill_ids": active_skill_ids}),
        )
        self.rows.append(
            {"items": serialize_transcript_items(items), "sequence": len(self.rows) + 1, "root_turn": True}
        )


class _TurnMotet:
    tenant_id = "acme"
    project_id = "default"
    conversation_id = "conv-skills"

    def __init__(self, memory: _Memory) -> None:
        self.memory = memory
        self.metadata: Dict[str, Any] = {}

    def stream_event(self, *_a: Any, **_k: Any) -> None:
        return None

    def maybe(self, *_a: Any, **_k: Any) -> Any:
        return ({}, None)


@pytest.fixture
def pdf_skill(tmp_path: Path) -> Iterator[RegisteredSkill]:
    md = tmp_path / "pdf" / "SKILL.md"
    md.parent.mkdir()
    md.write_text(
        "---\nname: pdf\ndescription: Fill and inspect PDF forms.\n"
        "compatibility: Python 3.11 with pypdf\nallowed-tools: Bash(python3:*) Read\n---\n\n" + PDF_BODY + "\n",
        encoding="utf-8",
    )
    rec = RegisteredSkill(
        skill_id=PDF_ID,
        bundle_id=BUNDLE_ID,
        name="pdf",
        description="Fill and inspect PDF forms.",
        skill_md_path=md,
        source="bundle",
        bundle_version="v1",
    )
    reg = get_skill_registry()
    reg.unregister_bundle(BUNDLE_ID)
    reg.register(rec)
    yield rec
    reg.unregister_bundle(BUNDLE_ID)


def _start_turn(motet: _TurnMotet, user_text: str, *, skill_ids: Any = (PDF_ID,)) -> Tuple[Any, List[Message]]:
    """Run the turn hooks as ``agent_turn`` does: one root-turn tail read, then the hooks."""

    class ConversationAnalysisData:
        def __init__(self, **kwargs: Any) -> None:
            self.__dict__.update(kwargs)

    history = [Message(role="user", content=user_text)]
    prep = run_pre_reasoning_hooks(
        motet=motet,
        turn_hooks=None,
        history=history,
        pending=SimpleNamespace(routing_hint=None, marker=None, status=None, reply=None),
        root_turn_tail=load_root_turn_tail(motet, motet.conversation_id),
        effective_context={},
        agent_config=SimpleNamespace(skill_ids=list(skill_ids), skill_mode="allowlist", skill_max_per_turn=3),
        input_text=user_text,
        resolved_tools=None,
        schema_exporter=SimpleNamespace(),
        protected_system_prefix=[],
        conversation_analysis=None,
        ConversationAnalysisData=ConversationAnalysisData,
        prepare_context=None,
        extract_analysis_metadata=None,
        build_pending_action_system_message=lambda *a, **k: "pending",
    )
    return prep, history


def _activate(monkeypatch: pytest.MonkeyPatch, motet: _TurnMotet, call_id: str) -> Dict[str, Any]:
    """One loop iteration's ``core.activate_skill`` call: the tool runs on a copy of the turn's metadata."""
    child = SimpleNamespace(metadata=dict(motet.metadata), tenant_id=motet.tenant_id, project_id=motet.project_id)
    monkeypatch.setattr(activate_skill, "get_motet_context_optional", lambda: child)
    result = activate_skill.run({"name": "pdf"})
    record_activated_skills([{"tool_call_id": call_id, "tool_name": "core.activate_skill", "result": result}], motet)
    return result


def _skill_messages(history: List[Message]) -> List[Message]:
    return [m for m in history if (m.metadata or {}).get("content_kind") == "agent_skill"]


def test_a_skill_activated_in_turn_1_is_in_context_in_turn_3(
    monkeypatch: pytest.MonkeyPatch, pdf_skill: RegisteredSkill
) -> None:
    memory = _Memory()

    turn1 = _TurnMotet(memory)
    _prep1, history1 = _start_turn(turn1, "Can you fill in this form?")
    assert _skill_messages(history1) == []
    first = _activate(monkeypatch, turn1, "call-1")
    assert first["result"]["content_kind"] == "agent_skill"
    assert PDF_BODY in first["result"]["content"]
    assert stamped_active_skill_ids(turn1.metadata) == [PDF_ID]
    memory.store_turn("Can you fill in this form?", "Done.", stamped_active_skill_ids(turn1.metadata))

    turn2 = _TurnMotet(memory)
    _prep2, history2 = _start_turn(turn2, "Thanks, now the second page.")
    assert [m.metadata["skill_id"] for m in _skill_messages(history2)] == [PDF_ID]
    memory.store_turn("Thanks, now the second page.", "Done.", stamped_active_skill_ids(turn2.metadata))

    turn3 = _TurnMotet(memory)
    _prep3, history3 = _start_turn(turn3, "And the last one.")
    skill_messages = _skill_messages(history3)
    assert len(skill_messages) == 1
    assert skill_messages[0].role == "system"
    assert PDF_BODY in skill_messages[0].content
    assert stamped_active_skill_ids(turn3.metadata) == [PDF_ID]

    repeat = _activate(monkeypatch, turn3, "call-3")
    assert repeat["status"] == "success"
    assert repeat["result"]["status"] == "already_active"
    assert "content" not in repeat["result"]


def test_the_token_budget_keeps_a_carried_skill(pdf_skill: RegisteredSkill) -> None:
    from motet.core.orchestration.context.token_budget import TokenBudgetProvider
    from motet.core.orchestration.context.types import ContextPipelineState

    memory = _Memory()
    memory.store_turn("fill it", "Done.", [PDF_ID])
    _prep, history = _start_turn(_TurnMotet(memory), "next")
    long_history = [Message(role="user", content="word " * 500), Message(role="assistant", content="word " * 500)]
    state = ContextPipelineState(messages=_skill_messages(history) + long_history + [Message(role="user", content="next")])

    out = TokenBudgetProvider().apply(
        state,
        data=SimpleNamespace(max_context_tokens=50),
        motet=SimpleNamespace(conversation_id="conv-skills", stack=None),
        logger=SimpleNamespace(warning=lambda *a, **k: None, info=lambda *a, **k: None),
    )

    assert [m.metadata.get("skill_id") for m in _skill_messages(out.messages)] == [PDF_ID]
    assert not any(m.content == "word " * 500 for m in out.messages)


def test_a_carried_skill_outside_the_turns_list_stays_active_but_unloaded(pdf_skill: RegisteredSkill) -> None:
    memory = _Memory()
    memory.store_turn("fill it", "Done.", ["other-bundle.slides", PDF_ID])
    motet = _TurnMotet(memory)

    _prep, history = _start_turn(motet, "next")

    assert stamped_active_skill_ids(motet.metadata) == ["other-bundle.slides", PDF_ID]
    assert [m.metadata["skill_id"] for m in _skill_messages(history)] == [PDF_ID]


def test_a_turn_without_skills_keeps_the_carried_ids(pdf_skill: RegisteredSkill) -> None:
    memory = _Memory()
    memory.store_turn("fill it", "Done.", [PDF_ID])
    motet = _TurnMotet(memory)

    _prep, history = _start_turn(motet, "next", skill_ids=[])

    assert _skill_messages(history) == []
    assert stamped_active_skill_ids(motet.metadata) == [PDF_ID]


def test_naming_a_skill_in_prose_does_not_activate_it(pdf_skill: RegisteredSkill) -> None:
    for text in ("the pdf skill broke last time", "use the pdf skill", "activate pdf skill", "see https://x.test/pdf"):
        motet = _TurnMotet(_Memory())
        _prep, history = _start_turn(motet, text)
        assert _skill_messages(history) == [], text
        assert stamped_active_skill_ids(motet.metadata) == []


@pytest.mark.parametrize("text", ["/pdf fill this form", "please $pdf this", "run /lifecycle-bundle.pdf"])
def test_slash_or_dollar_activates_a_skill(pdf_skill: RegisteredSkill, text: str) -> None:
    motet = _TurnMotet(_Memory())

    _prep, history = _start_turn(motet, text)

    assert [m.metadata["skill_id"] for m in _skill_messages(history)] == [PDF_ID]
    assert stamped_active_skill_ids(motet.metadata) == [PDF_ID]


def test_a_named_skill_already_active_loads_once(pdf_skill: RegisteredSkill) -> None:
    memory = _Memory()
    memory.store_turn("fill it", "Done.", [PDF_ID])

    _prep, history = _start_turn(_TurnMotet(memory), "/pdf again")

    assert len(_skill_messages(history)) == 1


def test_activation_text_shows_compatibility_but_not_allowed_tools(
    monkeypatch: pytest.MonkeyPatch, pdf_skill: RegisteredSkill
) -> None:
    motet = _TurnMotet(_Memory())
    _start_turn(motet, "hello")

    payload = _activate(monkeypatch, motet, "call-1")["result"]

    assert "<compatibility>Python 3.11 with pypdf</compatibility>" in payload["content"]
    assert payload["compatibility"] == "Python 3.11 with pypdf"
    assert "Bash(python3:*)" not in payload["content"]
    assert not any(key.startswith("allowed_tools") for key in payload)


def test_record_activated_skills_reads_the_tool_execution_envelope() -> None:
    motet = SimpleNamespace(metadata={})
    wrapped = {"result": {"status": "success", "result": {"content_kind": "agent_skill", "skill_id": "b.pdf"}}}
    repeat = {"status": "success", "result": {"status": "already_active", "skill_id": "b.other"}}
    failed = {"status": "error", "error": "Skill not activated"}

    record_activated_skills(
        [{"tool_call_id": "a", "result": wrapped}, {"tool_call_id": "b", "result": repeat}, {"tool_call_id": "c", "result": failed}],
        motet,
    )

    assert stamped_active_skill_ids(motet.metadata) == ["b.pdf"]
