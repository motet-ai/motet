"""
Motet - Conversation History Provider Failure Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-11

Description:
    The conversation-history stage of prepare_context fails the turn when
    the conversation's earlier turns cannot be replayed. A store error and a
    record that does not decrypt both propagate; the stage never hands the
    agent the incoming messages alone as if the conversation had no history.
    A conversation with no stored turns still passes through unchanged.

Dependencies:
    - pytest: test framework
    - structlog.testing.capture_logs: the logged failure
    - motet.core.orchestration.context.conversation_history: provider under test

Usage:
    pytest tests/unit/core/test_conversation_history_provider.py -q
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, List

import pytest
import structlog
from structlog.testing import capture_logs

from motet.core.orchestration.context.conversation_history import ConversationHistoryProvider
from motet.core.orchestration.context.types import ContextPipelineState
from motet.core.security.record_errors import RecordUnreadable
from motet.core.types import Message


def _motet(recall: Any) -> Any:
    return SimpleNamespace(
        conversation_id="conv-1",
        task_id="task-1",
        tenant_id="acme",
        principal_id="user-1",
        project_id="default",
        memory=SimpleNamespace(recall_conversation=recall),
        stack=SimpleNamespace(config=SimpleNamespace(model_provider="openai")),
        artifact_store=None,
    )


def _state() -> ContextPipelineState:
    return ContextPipelineState(messages=[Message(role="user", content="make a preview")])


def _apply(motet: Any) -> ContextPipelineState:
    return ConversationHistoryProvider().apply(_state(), data=None, motet=motet, logger=structlog.get_logger("test"))


def test_a_replay_failure_fails_the_turn() -> None:
    def _recall(**_kw: Any) -> List[Any]:
        raise ConnectionError("artifact store unreachable")

    with capture_logs() as logs:
        with pytest.raises(ConnectionError):
            _apply(_motet(_recall))
    failed = [e for e in logs if e["event"] == "canonical_transcript_replay_failed"]
    assert failed and failed[0]["log_level"] == "error" and failed[0]["conversation_id"] == "conv-1"


def test_a_record_that_does_not_decrypt_fails_the_turn() -> None:
    def _recall(**_kw: Any) -> List[Any]:
        raise RecordUnreadable("memory", "acme:mem:default:conv-1", "acme", "authentication failed")

    with pytest.raises(RecordUnreadable):
        _apply(_motet(_recall))


def test_a_conversation_with_no_stored_turns_keeps_the_incoming_messages() -> None:
    state = _apply(_motet(lambda **_kw: []))
    assert [m.content for m in state.messages] == ["make a preview"]
    assert state.context_info["conversation_history_retrieved"] == 0
