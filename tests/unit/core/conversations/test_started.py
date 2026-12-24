"""
Motet - Conversations Started From Another Conversation Unit Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-22

Description:
    One card makes one conversation: top level, the original's agent, the
    original recorded in ``started_from``; the brief is stored as notes an
    agent wrote; "don't remember this chat" carries over; a deleted chat is
    not made again. And ``core.start_conversation``: where it offers a card,
    where it refuses, and where the card's fields go.

Dependencies:
    - pytest: test framework
    - tests.fixtures.memory_redis: the registry and ownership records

Usage:
    pytest tests/unit/core/conversations/test_started.py -q
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from motet.core.commands.builtin.memory import _trusted_store_conversation_id
from motet.core.conversations import registry, started
from motet.core.tools.builtin import start_conversation as tool
from motet.core.valkey_gateway.rules import WRITE, Identity, RuleEngine
from tests.fixtures.memory_redis import MemoryRedis

WHO = {"project_id": "default", "tenant_id": "t1", "principal_id": "p1"}


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Dict[str, Any]:
    """A registry with one conversation, and what creating another writes."""
    fake = MemoryRedis()
    monkeypatch.setattr(registry, "get_portal_redis_client", lambda *_a, **_k: fake)
    claimed: List[str] = []
    locked: List[str] = []
    briefs: List[Dict[str, Any]] = []
    monkeypatch.setattr("motet.core.conversations.ownership.authorize_conversation_access_sync",
                        lambda **kwargs: claimed.append(kwargs["conversation_id"]))
    monkeypatch.setattr("motet.core.conversations.transcript_storage.store_turn_transcript",
                        lambda motet, messages, reply, **kwargs: briefs.append(
                            {"messages": messages, "reply": reply, **kwargs}) or {"canonical_transcript_stored": True})
    monkeypatch.setattr("motet.core.distributed.redis_manager.acquire_distributed_lock_sync",
                        lambda _client, key, **_k: locked.append(key) or SimpleNamespace(release_sync=lambda: None))
    registry.register_or_touch_conversation_sync(
        conversation_id="c1", title="Boats", agent_id="core.default", surface_id="chat", **WHO)
    return {"claimed": claimed, "briefs": briefs, "locked": locked}


def _start(mode: str = "discuss", offer_id: str = "o1", brief: str = "Goal: insure the boat.") -> Dict[str, Any]:
    return started.start_from(object(), original_id="c1", offer_id=offer_id, title="  Boat   insurance ",
                              brief=brief, mode=mode, **WHO)


def test_a_click_creates_one_top_level_chat_that_records_the_original(world) -> None:
    made = _start()
    again = _start()

    assert made["created"] is True and again == {**made, "created": False}
    row = registry.get_conversation_sync(conversation_id=made["conversation_id"], **WHO)
    assert row["title"] == "Boat insurance" and row["agent_id"] == "core.default"
    assert row["started_from"] == "c1" and not row.get("parent_conversation_id")
    assert world["claimed"] == [made["conversation_id"]]
    original = registry.get_conversation_sync(conversation_id="c1", **WHO)
    assert started.started_chats(row=original, **WHO) == [
        {"offer_id": "o1", "conversation_id": made["conversation_id"], "exists": True}]


def test_the_brief_may_be_written_from_the_original_and_from_nowhere_else(world) -> None:
    made = _start()["conversation_id"]

    def command(conversation_id: str) -> Any:
        return SimpleNamespace(conversation_id=conversation_id, **WHO)

    assert _trusted_store_conversation_id(command("c1"), made) == made
    assert _trusted_store_conversation_id(command("another"), made) is None


def test_the_row_is_there_when_the_brief_is_written(world, monkeypatch) -> None:
    seen: List[bool] = []
    monkeypatch.setattr(
        "motet.core.conversations.transcript_storage.store_turn_transcript",
        lambda motet, messages, reply, **kwargs: seen.append(started.was_started_from(
            conversation_id=kwargs["conversation_id"], original_id="c1", **WHO)) or
        {"canonical_transcript_stored": True})
    _start()
    assert seen == [True]


def test_a_tenants_seat_may_take_the_lock(world) -> None:
    _start()
    seat = Identity(seat_id="core_1", tenant_id="t1")
    assert world["locked"] and all(
        RuleEngine().key_decision(seat, key, WRITE, "set").allowed for key in world["locked"])


def test_discuss_stores_the_brief_as_an_agents_notes_and_do_stores_nothing(world) -> None:
    _start()
    assert len(world["briefs"]) == 1
    message = world["briefs"][0]["messages"][0]
    assert message.content.startswith(started.BRIEF_NOTE)
    assert started.without_note(message.content) == "Goal: insure the boat."
    assert message.metadata == {started.BRIEF_METADATA_KEY: {"from_conversation_id": "c1"}}
    assert world["briefs"][0]["reply"] == ""

    _start(mode="do", offer_id="o2", brief="")
    assert len(world["briefs"]) == 1


def test_dont_remember_carries_over(world) -> None:
    registry.set_memory_extraction_sync(conversation_id="c1", enabled=False, **WHO)
    made = _start()
    assert registry.memory_extraction_enabled_sync(conversation_id=made["conversation_id"], **WHO) is False


def test_a_deleted_chat_is_not_made_again(world) -> None:
    made = _start()
    registry.remove_conversation_sync(conversation_id=made["conversation_id"], **WHO)
    with pytest.raises(started.CannotStart, match="deleted"):
        _start()


def test_no_row_is_listed_when_the_brief_cannot_be_stored(world, monkeypatch) -> None:
    monkeypatch.setattr("motet.core.conversations.transcript_storage.store_turn_transcript",
                        lambda *_a, **_k: {"canonical_transcript_stored": False})
    with pytest.raises(RuntimeError):
        _start()
    assert [c["id"] for c in registry.list_conversations_sync(**WHO)] == ["c1"]


def test_a_started_chat_is_told_where_to_look() -> None:
    assert started.with_started_from_section("Be helpful.", None) == "Be helpful."
    told = started.with_started_from_section("Be helpful.", {"started_from": "c1"})
    assert told.startswith("Be helpful.\n\n") and "c1" in told and "core.conversation_search" in told


class _Sets:
    """The set commands the per-turn count uses."""

    def __init__(self) -> None:
        self.sets: Dict[str, set] = {}

    def sadd(self, key: str, member: str) -> None:
        self.sets.setdefault(key, set()).add(member)

    def scard(self, key: str) -> int:
        return len(self.sets.get(key, ()))

    def srem(self, key: str, member: str) -> None:
        self.sets.get(key, set()).discard(member)

    def expire(self, key: str, seconds: int) -> None:
        pass


class _Motet:
    """What the tool reads of its context."""

    project_id, tenant_id, principal_id = "default", "t1", "p1"
    conversation_id, command_id, task_id = "c1", "cmd-1", "task-1"
    cancel_scopes: List[str] = []

    def __init__(self) -> None:
        self.redis = _Sets()
        self.metadata = {"background_loop": {"loop_id": "l1", "work_id": "w1"}, "agent_id": "core.default"}


@pytest.fixture
def motet(monkeypatch: pytest.MonkeyPatch) -> _Motet:
    fake = _Motet()
    monkeypatch.setattr(tool, "get_motet_context_optional", lambda: fake)
    monkeypatch.setattr(tool, "_searchable", lambda _motet: True)
    return fake


def _offer(**params: Any) -> Dict[str, Any]:
    return tool.run({"title": "Boat insurance", "brief": "Goal: insure the boat.", **params})


def test_the_tool_offers_a_card_and_tells_the_model_nothing_exists_yet(motet) -> None:
    answer = _offer()
    offer = answer["conversation_offer"]
    assert offer["mode"] == "discuss" and offer["conversation_id"] == "c1" and offer["title"] == "Boat insurance"
    assert "Nothing is created until" in answer["text"] and "cannot search" not in answer["text"]
    assert _offer()["conversation_offer"]["offer_id"] == offer["offer_id"]  # a replay of the call
    # The envelope a command wraps the answer in.
    assert tool.find_conversation_offer({"data": {"result": answer}}) == offer
    assert tool.find_conversation_offer({"result": {"status": "success"}}) is None


def test_the_tool_says_when_the_new_chat_cannot_search_this_one(motet, monkeypatch) -> None:
    monkeypatch.setattr(tool, "_searchable", lambda _motet: False)
    assert "cannot search this conversation" in _offer()["text"]


@pytest.mark.parametrize("change", [
    {"metadata": {}},
    {"principal_id": "service:t1"},
    {"cancel_scopes": ["schedule_fire:s1"]},
])
def test_the_tool_refuses_where_nobody_can_click(motet, monkeypatch, change) -> None:
    for name, value in change.items():
        setattr(motet, name, value)
    if "cancel_scopes" in change:
        monkeypatch.setattr("motet.core.distributed.task_control.fire_of", lambda _motet: "s1")
    assert _offer()["error"] == tool.NOWHERE_TO_CLICK


def test_a_turn_offers_at_most_three_chats(motet) -> None:
    for number in range(3):
        motet.command_id = f"cmd-{number}"
        assert "conversation_offer" in _offer()
    motet.command_id = "cmd-4"
    assert "at most 3" in _offer()["error"]


def test_the_card_is_kept_with_the_stored_tool_row() -> None:
    from motet.core.conversations.transcript_storage import coerce_tool_summaries
    from motet.core.reasoning.react.loop_results import summarize_tool_results

    offer = {"offer_id": "o1", "conversation_id": "c1", "title": "T", "brief": "B", "mode": "discuss"}
    rows = summarize_tool_results([{"tool_name": tool.TOOL_NAME, "status": "success", "tool_call_id": "a",
                                    "result": {"status": "success", "conversation_offer": offer, "text": "shown"}}])
    stored = coerce_tool_summaries(rows)
    assert stored[0]["conversation_offer"] == {"offer_id": "o1", "title": "T", "brief": "B", "mode": "discuss"}


def test_history_shows_the_brief_without_the_models_note() -> None:
    from motet.core.conversations.transcript_replay import message_to_history_item

    item = message_to_history_item(started.brief_message("Goal: insure the boat.", "c1"), None)
    assert item["content"] == "Goal: insure the boat."
    assert item["brief"] == {"from_conversation_id": "c1"}


def test_wording_about_a_new_chat_pins_the_tool() -> None:
    from motet.core.reasoning.react.loop_discovery import _keyword_pinned_tool_names

    assert tool.TOOL_NAME in _keyword_pinned_tool_names("Let's discuss that in a new chat")
    assert tool.TOOL_NAME not in _keyword_pinned_tool_names("what is new in the chat protocol?")
