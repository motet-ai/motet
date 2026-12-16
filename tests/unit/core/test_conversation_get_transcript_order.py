"""
Motet - conversation_get Transcript Order Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-05

Description:
    Integration-style unit test for conversation_get history replay ordering.
    Simulates panel-agent transcript completion before the outer turn transcript
    and verifies API history is reconstructed as:
    user -> panel agents -> default agent assistant. Also checks that no
    role=system item (agent prompt, skill catalog) is ever returned, and
    that a transcript row that does not decrypt fails the read as
    ``RecordUnreadable`` (public code ``record_unreadable``), and that any
    other history read failure raises instead of returning an empty history.

Dependencies:
    - pytest
    - motet.core.commands.builtin.conversation
    - motet.core.conversations.transcript_codec
    - motet.core.types.Message

Usage:
    pytest tests/unit/core/test_conversation_get_transcript_order.py -q
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, List, Tuple
from unittest.mock import patch

import pytest

from motet.core.conversations.transcript_codec import build_transcript_items_for_turn, serialize_transcript_items
from motet.core.commands.builtin import conversation as conversation_module
from motet.core.commands.command_data_classes import GetConversationData
from motet.core.commands.builtin.conversation import conversation_get
from motet.core.security.record_errors import RecordUnreadable
from motet.core.types import Message


@pytest.fixture(autouse=True)
def _caller_owns_conversation(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    conversation_get authorizes conversation ownership (issue #139).

    These cases build transcripts directly in a fake memory rather than going
    through agent_turn, so no ownership record exists and the command would
    return empty history. Treat the caller as the owner so the assertions stay
    focused on transcript ordering.
    """
    monkeypatch.setattr(
        conversation_module,
        "authorize_conversation_access_sync",
        lambda **kwargs: kwargs.get("principal_id"),
    )


def _dt(ts: float) -> datetime:
    return datetime.fromtimestamp(ts, tz=timezone.utc)


@dataclass
class FakeMemoryItem:
    created_at: datetime
    metadata: dict


class FakeConversationMemory:
    def __init__(self, items: List[FakeMemoryItem]) -> None:
        self._items = items

    def recall_conversation(self, *, conversation_id: str, types: List[str], limit: int) -> List[FakeMemoryItem]:
        if "conversation_transcript" not in types:
            return []
        filtered = [it for it in self._items if (it.metadata or {}).get("conversation_id") == conversation_id]
        return filtered[:limit]

    def conversation_turns_page(self, *, conversation_id: str, before: Any, count: int,
                                **_k: Any) -> Tuple[List[FakeMemoryItem], bool]:
        rows = sorted((it for it in self._items if (it.metadata or {}).get("conversation_id") == conversation_id
                       and (before is None or int(it.metadata["sequence"]) < before)),
                      key=lambda it: int(it.metadata["sequence"]))
        return rows[-count:], len(rows) > count

    def conversation_summary(self, conversation_id: str, **_k: Any) -> None:
        return None


class FakeStackMemory:
    def recent(self, limit: int = 100) -> List[Any]:
        return []


def test_conversation_get_reconstructs_panel_turn_order() -> None:
    conversation_id = "conv-panel"

    panel_optimist = serialize_transcript_items(
        build_transcript_items_for_turn(
            [],
            [],
            assistant_response="Optimist analysis",
            agent_id="expert-panel.optimist",
        )
    )
    panel_skeptic = serialize_transcript_items(
        build_transcript_items_for_turn(
            [],
            [],
            assistant_response="Skeptic analysis",
            agent_id="expert-panel.skeptic",
        )
    )
    outer_turn = serialize_transcript_items(
        build_transcript_items_for_turn(
            [Message(role="user", content="Should we launch this feature?")],
            [],
            assistant_response="Synthesis recommendation",
            agent_id="core.default",
        )
    )

    # Intentionally unsorted by created_at; replay should sort by metadata.sequence.
    fake_items = [
        FakeMemoryItem(
            created_at=_dt(30),
            metadata={
                "conversation_id": conversation_id,
                "sequence": 12,
                "agent_id": "core.default",
                "items": outer_turn,
            },
        ),
        FakeMemoryItem(
            created_at=_dt(10),
            metadata={
                "conversation_id": conversation_id,
                "sequence": 10,
                "agent_id": "expert-panel.optimist",
                "items": panel_optimist,
            },
        ),
        FakeMemoryItem(
            created_at=_dt(20),
            metadata={
                "conversation_id": conversation_id,
                "sequence": 11,
                "agent_id": "expert-panel.skeptic",
                "items": panel_skeptic,
            },
        ),
    ]

    fake_motet = SimpleNamespace(
        project_id="default",
        tenant_id="tenant-1",
        principal_id="principal-1",
        conversation_id=conversation_id,
        memory=FakeConversationMemory(fake_items),
        stack=SimpleNamespace(memory=FakeStackMemory(), vector=None),
    )

    with patch("motet.core.commands.builtin.conversation.get_motet_context", return_value=fake_motet):
        out = conversation_get.__wrapped__(GetConversationData(conversation_id=conversation_id))

    history = out["history"]
    assert [h["role"] for h in history] == ["user", "assistant", "assistant", "assistant"]
    assert [h.get("agent_id") for h in history] == [None, "expert-panel.optimist", "expert-panel.skeptic", "core.default"]
    assert [h["content"] for h in history] == [
        "Should we launch this feature?",
        "Optimist analysis",
        "Skeptic analysis",
        "Synthesis recommendation",
    ]


def test_conversation_get_places_root_assistant_after_subagents_when_root_sequence_is_first() -> None:
    conversation_id = "conv-panel-root-first"

    # Root turn reserved first; user+root assistant share this transcript timestamp.
    root_turn = serialize_transcript_items(
        build_transcript_items_for_turn(
            [Message(role="user", content="What is the recommendation?")],
            [],
            assistant_response="Final synthesis from default",
            agent_id="core.default",
        )
    )
    panel_a = serialize_transcript_items(
        build_transcript_items_for_turn(
            [],
            [],
            assistant_response="Panel agent A output",
            agent_id="expert-panel.optimist",
        )
    )
    panel_b = serialize_transcript_items(
        build_transcript_items_for_turn(
            [],
            [],
            assistant_response="Panel agent B output",
            agent_id="expert-panel.skeptic",
        )
    )

    # Root sequence is first; sub-agents complete later with higher sequences.
    fake_items = [
        FakeMemoryItem(
            created_at=_dt(10),
            metadata={
                "conversation_id": conversation_id,
                "sequence": 100,
                "agent_id": "core.default",
                "root_turn": True,
                "items": root_turn,
            },
        ),
        FakeMemoryItem(
            created_at=_dt(20),
            metadata={
                "conversation_id": conversation_id,
                "sequence": 101,
                "agent_id": "expert-panel.optimist",
                "root_turn": False,
                "items": panel_a,
            },
        ),
        FakeMemoryItem(
            created_at=_dt(30),
            metadata={
                "conversation_id": conversation_id,
                "sequence": 102,
                "agent_id": "expert-panel.skeptic",
                "root_turn": False,
                "items": panel_b,
            },
        ),
    ]

    fake_motet = SimpleNamespace(
        project_id="default",
        tenant_id="tenant-1",
        principal_id="principal-1",
        conversation_id=conversation_id,
        memory=FakeConversationMemory(fake_items),
        stack=SimpleNamespace(memory=FakeStackMemory(), vector=None),
    )

    with patch("motet.core.commands.builtin.conversation.get_motet_context", return_value=fake_motet):
        out = conversation_get.__wrapped__(GetConversationData(conversation_id=conversation_id))

    history = out["history"]
    assert [h["role"] for h in history] == ["user", "assistant", "assistant", "assistant"]
    assert [h.get("agent_id") for h in history] == [None, "expert-panel.optimist", "expert-panel.skeptic", "core.default"]
    assert [h["content"] for h in history] == [
        "What is the recommendation?",
        "Panel agent A output",
        "Panel agent B output",
        "Final synthesis from default",
    ]


def test_conversation_get_uses_root_agent_id_when_root_turn_flag_missing() -> None:
    conversation_id = "conv-panel-root-agent-id-only"

    root_turn = serialize_transcript_items(
        build_transcript_items_for_turn(
            [Message(role="user", content="Give me the final answer.")],
            [],
            assistant_response="Root final answer",
            agent_id="core.default",
        )
    )
    panel_turn = serialize_transcript_items(
        build_transcript_items_for_turn(
            [],
            [],
            assistant_response="Panel evidence",
            agent_id="expert-panel.optimist",
        )
    )

    # root_turn intentionally omitted to verify root_agent_id fallback.
    fake_items = [
        FakeMemoryItem(
            created_at=_dt(10),
            metadata={
                "conversation_id": conversation_id,
                "sequence": 200,
                "agent_id": "core.default",
                "root_agent_id": "core.default",
                "items": root_turn,
            },
        ),
        FakeMemoryItem(
            created_at=_dt(20),
            metadata={
                "conversation_id": conversation_id,
                "sequence": 201,
                "agent_id": "expert-panel.optimist",
                "root_agent_id": "core.default",
                "items": panel_turn,
            },
        ),
    ]

    fake_motet = SimpleNamespace(
        project_id="default",
        tenant_id="tenant-1",
        principal_id="principal-1",
        conversation_id=conversation_id,
        memory=FakeConversationMemory(fake_items),
        stack=SimpleNamespace(memory=FakeStackMemory(), vector=None),
    )

    with patch("motet.core.commands.builtin.conversation.get_motet_context", return_value=fake_motet):
        out = conversation_get.__wrapped__(GetConversationData(conversation_id=conversation_id))

    history = out["history"]
    assert [h["role"] for h in history] == ["user", "assistant", "assistant"]
    assert [h.get("agent_id") for h in history] == [None, "expert-panel.optimist", "core.default"]
    assert [h["content"] for h in history] == [
        "Give me the final answer.",
        "Panel evidence",
        "Root final answer",
    ]


def test_conversation_get_handles_subagent_rows_that_also_contain_user_messages() -> None:
    conversation_id = "conv-panel-subrows-with-user"

    root_row = serialize_transcript_items(
        build_transcript_items_for_turn(
            [Message(role="user", content="Evaluate this launch")],
            [],
            assistant_response="Root synthesis",
            agent_id="core.default",
        )
    )
    # Realistic edge case: sub-agent rows can include current user in their turn delta.
    panel_row_a = serialize_transcript_items(
        build_transcript_items_for_turn(
            [Message(role="user", content="Evaluate this launch")],
            [],
            assistant_response="Panel A view",
            agent_id="expert-panel.optimist",
        )
    )
    panel_row_b = serialize_transcript_items(
        build_transcript_items_for_turn(
            [Message(role="user", content="Evaluate this launch")],
            [],
            assistant_response="Panel B view",
            agent_id="expert-panel.skeptic",
        )
    )

    fake_items = [
        FakeMemoryItem(
            created_at=_dt(10),
            metadata={
                "conversation_id": conversation_id,
                "sequence": 300,
                "agent_id": "core.default",
                "root_turn": True,
                "root_agent_id": "core.default",
                "items": root_row,
            },
        ),
        FakeMemoryItem(
            created_at=_dt(20),
            metadata={
                "conversation_id": conversation_id,
                "sequence": 301,
                "agent_id": "expert-panel.optimist",
                "root_turn": False,
                "root_agent_id": "core.default",
                "items": panel_row_a,
            },
        ),
        FakeMemoryItem(
            created_at=_dt(30),
            metadata={
                "conversation_id": conversation_id,
                "sequence": 302,
                "agent_id": "expert-panel.skeptic",
                "root_turn": False,
                "root_agent_id": "core.default",
                "items": panel_row_b,
            },
        ),
    ]

    fake_motet = SimpleNamespace(
        project_id="default",
        tenant_id="tenant-1",
        principal_id="principal-1",
        conversation_id=conversation_id,
        memory=FakeConversationMemory(fake_items),
        stack=SimpleNamespace(memory=FakeStackMemory(), vector=None),
    )

    with patch("motet.core.commands.builtin.conversation.get_motet_context", return_value=fake_motet):
        out = conversation_get.__wrapped__(GetConversationData(conversation_id=conversation_id))

    history = out["history"]
    assert [h["role"] for h in history] == ["user", "assistant", "assistant", "assistant"]
    assert [h.get("agent_id") for h in history] == [None, "expert-panel.optimist", "expert-panel.skeptic", "core.default"]
    assert [h["content"] for h in history] == [
        "Evaluate this launch",
        "Panel A view",
        "Panel B view",
        "Root synthesis",
    ]


def test_conversation_get_raises_when_a_transcript_row_does_not_decrypt() -> None:
    conversation_id = "conv-sealed"

    class SealedMemory:
        def conversation_turns_page(self, **_kw: Any) -> Any:
            raise RecordUnreadable("memory", f"tenant-1:mem:default:{conversation_id}", "tenant-1",
                                   "EncryptionError: authentication failed: wrong key or AAD")

    fake_motet = SimpleNamespace(
        project_id="default",
        tenant_id="tenant-1",
        principal_id="principal-1",
        conversation_id=conversation_id,
        memory=SealedMemory(),
        stack=SimpleNamespace(memory=FakeStackMemory(), vector=None),
    )

    with patch("motet.core.commands.builtin.conversation.get_motet_context", return_value=fake_motet):
        with pytest.raises(RecordUnreadable):
            conversation_get.__wrapped__(GetConversationData(conversation_id=conversation_id))


def test_conversation_get_raises_when_the_history_read_fails() -> None:
    """A failed replay fails the read; it is never answered as a chat with no turns."""
    conversation_id = "conv-store-down"

    class BrokenMemory:
        def conversation_turns_page(self, **_kw: Any) -> Any:
            raise ConnectionError("artifact store unreachable")

    fake_motet = SimpleNamespace(
        project_id="default",
        tenant_id="tenant-1",
        principal_id="principal-1",
        conversation_id=conversation_id,
        memory=BrokenMemory(),
        stack=SimpleNamespace(memory=FakeStackMemory(), vector=None),
    )

    with patch("motet.core.commands.builtin.conversation.get_motet_context", return_value=fake_motet):
        with pytest.raises(ConnectionError):
            conversation_get.__wrapped__(GetConversationData(conversation_id=conversation_id))


def test_an_unreadable_record_is_a_public_record_unreadable_error() -> None:
    from motet.core.commands.public_errors import PublicErrorCode, public_error_for

    exc = RecordUnreadable("memory", "k", "tenant-1", "EncryptionError: wrong key or AAD")
    assert public_error_for(exc).code is PublicErrorCode.RECORD_UNREADABLE
    # Across a worker boundary it arrives as an envelope's "type: message" text.
    error = public_error_for(RuntimeError(f"RecordUnreadable: {exc}"))
    assert error.code is PublicErrorCode.RECORD_UNREADABLE and error.http_status == 500 and not error.retryable
    assert "wrong key" not in error.message


def test_conversation_get_includes_parent_conversation_id() -> None:
    conversation_id = "iso-child"
    fake_motet = SimpleNamespace(
        project_id="default",
        tenant_id="tenant-1",
        principal_id="principal-1",
        conversation_id=conversation_id,
        memory=FakeConversationMemory([]),
        stack=SimpleNamespace(memory=FakeStackMemory(), vector=None),
    )

    with (
        patch("motet.core.commands.builtin.conversation.get_motet_context", return_value=fake_motet),
        patch(
            "motet.core.conversations.registry.get_conversation_sync",
            return_value={
                "id": conversation_id,
                "turn_agent_id": "core.subagent",
                "parent_conversation_id": "conv-parent",
            },
        ),
    ):
        out = conversation_get.__wrapped__(GetConversationData(conversation_id=conversation_id))

    assert out["turn_agent_id"] == "core.subagent"
    assert out["parent_conversation_id"] == "conv-parent"


def test_conversation_get_never_returns_system_messages() -> None:
    """A row holding the agent prompt and skill catalog returns only user/assistant items."""
    conversation_id = "conv-system"
    row = serialize_transcript_items(
        build_transcript_items_for_turn(
            [
                Message(role="system", content="You are a helpful AI assistant."),
                Message(role="system", content="# Available Agent Skills\n- pdf"),
                Message(role="user", content="hello"),
            ],
            [],
            assistant_response="hi there",
            agent_id="core.default",
        )
    )
    fake_motet = SimpleNamespace(
        project_id="default",
        tenant_id="tenant-1",
        principal_id="principal-1",
        conversation_id=conversation_id,
        memory=FakeConversationMemory(
            [
                FakeMemoryItem(
                    created_at=_dt(10),
                    metadata={
                        "conversation_id": conversation_id,
                        "sequence": 1,
                        "agent_id": "core.default",
                        "items": row,
                    },
                )
            ]
        ),
        stack=SimpleNamespace(memory=FakeStackMemory(), vector=None),
    )

    with patch("motet.core.commands.builtin.conversation.get_motet_context", return_value=fake_motet):
        out = conversation_get.__wrapped__(GetConversationData(conversation_id=conversation_id))

    history = out["history"]
    assert [h["role"] for h in history] == ["user", "assistant"]
    assert all("Available Agent Skills" not in h["content"] for h in history)
    assert all("helpful AI assistant" not in h["content"] for h in history)


def test_the_memory_count_reads_the_tenants_own_store_not_the_stack_template(monkeypatch: pytest.MonkeyPatch) -> None:
    """The stack's store is a template whose prefix (``_stack``) is no tenant's; history counts in the tenant's."""
    asked: List[Any] = []

    class _TenantStore:
        def conversation_index_count(self, conversation_id: str) -> int:
            asked.append(("count", conversation_id))
            return 3

    def _store(stack: Any, *, project_id: str, tenant_id: str) -> Any:
        asked.append((project_id, tenant_id))
        return _TenantStore()

    class _Template:
        def conversation_index_count(self, conversation_id: str) -> int:
            raise AssertionError("history must not read the stack's template store")

    monkeypatch.setattr(conversation_module, "_tenant_memory_store", _store)
    fake_motet = SimpleNamespace(
        project_id="default", tenant_id="tenant-1", principal_id="principal-1", conversation_id="c-1",
        memory=FakeConversationMemory([]), stack=SimpleNamespace(memory=_Template(), vector=None),
    )
    with patch("motet.core.commands.builtin.conversation.get_motet_context", return_value=fake_motet):
        out = conversation_get.__wrapped__(GetConversationData(conversation_id="c-1"))
    assert asked == [("default", "tenant-1"), ("count", "c-1")]
    assert out["counts"]["memory"] == 3
