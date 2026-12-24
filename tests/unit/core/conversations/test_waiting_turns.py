"""
Motet - Waiting Turns In History Tests

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-24

Description:
    A turn that waits for an approval has stored no row; reading its
    conversation shows its messages from the checkpoint, until the turn is
    resumed or the wait expires.

Dependencies:
    - a Valkey on MOTET_REDIS_URL: the conversation inbox's scripts
    - tests.unit.core.test_conversation_pages: the transcript store stand-ins

Usage:
    pytest tests/unit/core/conversations/test_waiting_turns.py -q
"""

from __future__ import annotations

import os
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, Iterator, List

import pytest
import redis

from motet.core import checkpoints
from motet.core.checkpoints import CheckpointKind, TurnCheckpoint
from motet.core.commands.builtin import conversation as conversation_module
from motet.core.conversations import inbox as inbox_module
from motet.core.conversations.inbox import ConversationInbox
from motet.core.conversations.waiting_turns import with_waiting_turns
from motet.core.types import Message
from tests.unit.core.test_conversation_pages import CID, PROJECT, TENANT, _get, _Memory, _store, _turn


@pytest.fixture
def valkey() -> Iterator[Any]:
    # The inbox's keys are a tenant's, so it reads them on the tenants' Valkey where the stack has one.
    url = os.environ.get("MOTET_TENANT_VALKEY_TEST_INSTANCE") or os.environ["MOTET_REDIS_URL"]
    client = redis.Redis.from_url(url, decode_responses=True)
    try:
        client.ping()
    except redis.exceptions.ConnectionError:
        pytest.skip("no Valkey on MOTET_REDIS_URL")

    def clear() -> None:
        for key in client.scan_iter(f"{TENANT}:conversation:{CID}:*"):
            client.delete(key)
        client.srem(inbox_module.waiting_index_key(TENANT), CID)

    clear()
    yield client
    clear()
    client.close()


@pytest.fixture
def saved(valkey: Any, monkeypatch: pytest.MonkeyPatch) -> Dict[str, TurnCheckpoint]:
    """The checkpoints ``load_turn_checkpoint`` answers with."""
    held: Dict[str, TurnCheckpoint] = {}
    monkeypatch.setattr(checkpoints, "load_turn_checkpoint", lambda **k: held.get(k["checkpoint_id"]))
    monkeypatch.setattr(conversation_module, "authorize_conversation_access_sync", lambda **k: "ada")
    return held


def _checkpoint(said: str, *, stopped_at: int, written: List[str], principal: str = "ada",
                conversation: str = CID, **loop_state: Any) -> TurnCheckpoint:
    return TurnCheckpoint(
        checkpoint_kind=CheckpointKind.APPROVAL, tenant_id=TENANT, project_id=PROJECT, principal_id=principal,
        conversation_id=conversation, agent_id="core.default", created_at=1_800_000_000 + stopped_at,
        conversation_history=[{"role": "system", "content": "prompt"},
                              {"role": "user", "content": "an earlier question"},
                              {"role": "assistant", "content": "an earlier answer"},
                              {"role": "user", "content": said}],
        text_before_tools=written,
        **loop_state,
    )


def _wait(valkey: Any, checkpoint_id: str, *, expires_in: float = 60) -> None:
    """A turn takes the conversation and leaves it suspended on ``checkpoint_id``."""
    box, loop = ConversationInbox(TENANT, CID, client=valkey), uuid.uuid4().hex
    box.claim(loop_id=loop, task_id=f"task-{loop}")
    box.release(loop, suspension_id=checkpoint_id, suspended_until=time.time() + expires_in)


def _page(said: str, at: int) -> List[Any]:
    return [(datetime.fromtimestamp(1_800_000_000 + at, tz=timezone.utc), Message(role="user", content=said))]


def _read(page: List[Any]) -> List[str]:
    out = with_waiting_turns(page, tenant_id=TENANT, project_id=PROJECT, principal_id="ada", conversation_id=CID)
    return [message.content for _, message in out]


def test_the_conversation_read_shows_a_waiting_turn_until_it_is_resumed(valkey: Any, saved: Dict[str, Any]) -> None:
    store = _store()
    _turn(store, 1, user="an earlier question", reply="an earlier answer")
    saved["cp"] = _checkpoint("Create a schedule", stopped_at=100, written=["I'll create it."])
    _wait(valkey, "cp")

    history = _get(_Memory(store))["history"]
    assert [(h["role"], h["content"]) for h in history] == [
        ("user", "an earlier question"), ("assistant", "an earlier answer"),
        ("user", "Create a schedule"), ("assistant", "I'll create it.")]
    assert history[-1]["agent_id"] == "core.default"

    loop = uuid.uuid4().hex  # the resumed turn claims the conversation for the same checkpoint
    ConversationInbox(TENANT, CID, client=valkey).claim(loop_id=loop, task_id=f"task-{loop}", suspension_id="cp")
    assert [h["content"] for h in _get(_Memory(store))["history"]] == ["an earlier question", "an earlier answer"]


def test_the_read_carries_the_steps_taken_so_far_with_or_without_text(valkey: Any, saved: Dict[str, Any]) -> None:
    store = _store()
    saved["cp"] = _checkpoint(
        "Create a schedule", stopped_at=100, written=[],
        model_calls=[{"label": "Calling the model", "status": "done", "step": 1, "duration_ms": 1500}],
        tool_summaries=[{"tool_name": "core.web_search", "status": "failed", "preview": "a stack trace"}],
    )
    _wait(valkey, "cp")

    reply = _get(_Memory(store))["history"][-1]
    assert (reply["role"], reply["content"]) == ("assistant", "")
    assert [row["label"] for row in reply["model_calls"]] == ["Calling the model"]
    assert reply["tool_summaries"][0]["tool_name"] == "core.web_search"
    assert "stack trace" not in reply["tool_summaries"][0]["preview"]  # a failure never shows its error text


def test_only_the_newest_page_carries_it(valkey: Any, saved: Dict[str, Any]) -> None:
    store = _store()
    for n in range(1, 4):
        _turn(store, n, user=f"q{n}", reply=f"a{n}")
    saved["cp"] = _checkpoint("waiting", stopped_at=100, written=[])
    _wait(valkey, "cp")

    newest = _get(_Memory(store), page_size=2)
    assert [h["content"] for h in newest["history"]] == ["q2", "a2", "q3", "a3", "waiting"]
    older = _get(_Memory(store), cursor=newest["next_cursor"], page_size=2)
    assert [h["content"] for h in older["history"]] == ["q1", "a1"]


def test_a_turn_stored_while_it_waited_reads_after_it(valkey: Any, saved: Dict[str, Any]) -> None:
    saved["cp"] = _checkpoint("waiting", stopped_at=100, written=[])
    _wait(valkey, "cp")
    assert _read(_page("before", 50) + _page("meanwhile", 150)) == ["before", "waiting", "meanwhile"]


def test_two_waiting_turns_read_in_the_order_they_stopped(valkey: Any, saved: Dict[str, Any]) -> None:
    saved["later"] = _checkpoint("second", stopped_at=200, written=[])
    saved["sooner"] = _checkpoint("first", stopped_at=100, written=[])
    _wait(valkey, "later")
    _wait(valkey, "sooner")
    assert _read([]) == ["first", "second"]


def test_an_expired_wait_and_another_persons_or_conversations_checkpoint_are_left_out(
        valkey: Any, saved: Dict[str, Any]) -> None:
    saved["expired"] = _checkpoint("expired", stopped_at=1, written=[])
    saved["theirs"] = _checkpoint("theirs", stopped_at=2, written=[], principal="bob")
    saved["elsewhere"] = _checkpoint("elsewhere", stopped_at=3, written=[], conversation="c2")
    _wait(valkey, "expired", expires_in=-1)
    for checkpoint_id in ("theirs", "elsewhere", "gone"):
        _wait(valkey, checkpoint_id)
    assert _read(_page("stored", 0)) == ["stored"]


def test_a_checkpoint_that_cannot_be_read_leaves_the_stored_turns_readable(
        valkey: Any, saved: Dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    def unreadable(**_k: Any) -> None:
        raise ValueError("does not open")

    monkeypatch.setattr(checkpoints, "load_turn_checkpoint", unreadable)
    _wait(valkey, "cp")
    assert _read(_page("stored", 0)) == ["stored"]
