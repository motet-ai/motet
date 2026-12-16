"""
Motet - Transcript Replay Unit Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-05

Description:
    Unit tests for transcript replay ordering behavior.
    Verifies single-pass backend ordering (user -> sub-agents -> root assistant),
    rows without a valid sequence (skipped and logged), multi-turn replay,
    tool-result adjacency when sub-agent tool transcripts reorder past a root
    synthesis assistant, and read failures: one turn that does not decode
    replays as a placeholder, a store error raises, and offloaded tool
    arguments are fetched through the context's scoped artifact store. Each
    message carries its turn's sequence (``TURN_SEQUENCE_KEY``).

Dependencies:
    - pytest: test framework
    - motet.core.conversations.transcript_replay: replay under test
    - motet.core.types.Message: canonical message model

Usage:
    pytest tests/unit/core/test_transcript_replay.py -q

Notes:
    - Uses monkeypatched transcript codec/render helpers to keep these tests
      deterministic and focused on replay ordering logic only.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, List

import pytest

from motet.core.conversations import transcript_replay
from motet.core.conversations import transcript_codec, transcript_rendering
from motet.core.orchestration.turn.prepare import to_turn_messages
from motet.core.types import Message, ToolCallRequest, ToolCallResult


def _fake_motet(memories: List[Any]) -> Any:
    memory = SimpleNamespace(
        recall_conversation=lambda conversation_id, types, limit: memories,
    )
    stack = SimpleNamespace(config=SimpleNamespace(model_provider="openai"))
    return SimpleNamespace(memory=memory, stack=stack)


def _patch_passthrough_render(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(transcript_codec, "deserialize_transcript_items", lambda raw: raw)
    monkeypatch.setattr(
        transcript_rendering,
        "render_transcript_items_to_messages",
        lambda items, provider_name=None, turn_agent_id=None: [Message.model_validate(i) for i in items],
    )


def test_replay_orders_root_after_subagents_within_turn(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_passthrough_render(monkeypatch)
    memories = [
        # Root transcript appears first by sequence (deterministic reservation path).
        SimpleNamespace(
            created_at=1.0,
            metadata={
                "sequence": 1,
                "agent_id": "core.default",
                "root_agent_id": "core.default",
                "root_turn": True,
                "items": [
                    {"role": "user", "content": "u1"},
                    {"role": "assistant", "content": "final"},
                ],
            },
        ),
        # Sub-agents finalize later with higher sequence values.
        SimpleNamespace(
            created_at=2.0,
            metadata={
                "sequence": 2,
                "agent_id": "expert-panel.a",
                "root_agent_id": "core.default",
                "root_turn": False,
                "items": [{"role": "assistant", "content": "sub-a"}],
            },
        ),
        SimpleNamespace(
            created_at=3.0,
            metadata={
                "sequence": 3,
                "agent_id": "expert-panel.b",
                "root_agent_id": "core.default",
                "root_turn": False,
                "items": [{"role": "assistant", "content": "sub-b"}],
            },
        ),
    ]
    motet = _fake_motet(memories)

    out = transcript_replay.get_conversation_history_from_transcripts(motet, "conv-1")
    msgs = [m for _, m in out]

    assert [m.role for m in msgs] == ["user", "assistant", "assistant", "assistant"]
    assert [m.content for m in msgs] == ["u1", "sub-a", "sub-b", "final"]


def test_a_turn_that_does_not_decode_replays_as_a_placeholder(monkeypatch: pytest.MonkeyPatch) -> None:
    """One bad stored turn is logged at warning and replayed as a short placeholder; the others replay."""
    from structlog.testing import capture_logs

    _patch_passthrough_render(monkeypatch)
    memories = [
        SimpleNamespace(id="mem-1", created_at=1.0, metadata={"sequence": 1, "items": [
            {"role": "user", "content": "u1"}, {"role": "assistant", "content": "a1"}]}),
        # role missing: Message validation fails for this row only.
        SimpleNamespace(id="mem-2", created_at=2.0, metadata={"sequence": 2, "items": [{"content": "broken"}]}),
        SimpleNamespace(id="mem-3", created_at=3.0, metadata={"sequence": 3, "items": [
            {"role": "user", "content": "u2"}, {"role": "assistant", "content": "a2"}]}),
    ]
    with capture_logs() as logs:
        out = transcript_replay.get_conversation_history_from_transcripts(_fake_motet(memories), "conv-1")
    contents = [m.content for _, m in out]
    assert contents == ["u1", "a1", transcript_replay.UNREADABLE_TURN_TEXT, "u2", "a2"]
    placeholder = out[2][1]
    assert placeholder.role == "assistant" and placeholder.metadata["unreadable_turn"] is True
    turn_events = [e for e in logs if e["event"] == "transcript_replay_turn_unreadable"]
    assert turn_events and turn_events[0]["memory_id"] == "mem-2" and turn_events[0]["log_level"] == "warning"


def test_a_store_error_during_replay_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    """An arguments-artifact fetch that fails raises; the turn is not dropped or replaced."""
    from motet.core.tools import arguments_offload

    _patch_passthrough_render(monkeypatch)

    def _hydrate(items, *, fetch_arguments):
        fetch_arguments("art-1")
        return items

    def _store_down(*_a: Any, **_k: Any) -> Any:
        raise ConnectionError("valkey down")

    monkeypatch.setattr(arguments_offload, "hydrate_transcript_tool_arguments", _hydrate)
    motet = _fake_motet([SimpleNamespace(id="mem-1", created_at=1.0, metadata={
        "sequence": 1, "items": [{"role": "user", "content": "u1"}]})])
    motet.artifact_store = SimpleNamespace(get=_store_down)
    with pytest.raises(ConnectionError):
        transcript_replay.get_conversation_history_from_transcripts(motet, "conv-1")


def test_offloaded_arguments_are_fetched_through_the_scoped_store(monkeypatch: pytest.MonkeyPatch) -> None:
    """The context's artifact store is bound to its identity: replay passes the artifact id only."""
    from motet.core.artifacts.scoped_store import ScopedArtifactStore
    from motet.core.tools import arguments_offload

    _patch_passthrough_render(monkeypatch)
    fetched: List[Any] = []
    reads: List[dict] = []

    def _hydrate(items, *, fetch_arguments):
        fetched.append(fetch_arguments("art-1"))
        return items

    class _RawStore:
        def get(self, artifact_id: str, **scope: Any) -> Any:
            reads.append({"artifact_id": artifact_id, **scope})
            return b'{"path": "sports-car-3d.html"}'

    monkeypatch.setattr(arguments_offload, "hydrate_transcript_tool_arguments", _hydrate)
    motet = _fake_motet([SimpleNamespace(id="mem-1", created_at=1.0, metadata={
        "sequence": 1, "items": [{"role": "user", "content": "u1"}]})])
    motet.tenant_id, motet.principal_id, motet.project_id = "acme", "user-1", "default"
    motet.artifact_store = ScopedArtifactStore(
        _RawStore(), tenant_id="acme", principal_id="user-1", project_id="default")

    out = transcript_replay.get_conversation_history_from_transcripts(motet, "conv-1")

    assert [m.content for _, m in out] == ["u1"]
    assert fetched == [b'{"path": "sports-car-3d.html"}']
    assert reads == [{"artifact_id": "art-1", "tenant_id": "acme", "principal_id": "user-1",
                      "project_id": "default"}]


def test_replay_attaches_pre_user_assistants_to_first_user_turn(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_passthrough_render(monkeypatch)
    memories = [
        SimpleNamespace(
            created_at=1.0,
            metadata={"sequence": 1, "items": [{"role": "assistant", "content": "sub-a"}]},
        ),
        SimpleNamespace(
            created_at=2.0,
            metadata={"sequence": 2, "items": [{"role": "assistant", "content": "sub-b"}]},
        ),
        SimpleNamespace(
            created_at=3.0,
            metadata={
                "sequence": 3,
                "agent_id": "core.default",
                "root_agent_id": "core.default",
                "root_turn": True,
                "items": [
                    {"role": "user", "content": "question"},
                    {"role": "assistant", "content": "final"},
                ],
            },
        ),
    ]
    motet = _fake_motet(memories)

    out = transcript_replay.get_conversation_history_from_transcripts(motet, "conv-2")
    msgs = [m for _, m in out]

    assert [m.role for m in msgs] == ["user", "assistant", "assistant", "assistant"]
    assert [m.content for m in msgs] == ["question", "sub-a", "sub-b", "final"]


def test_replay_skips_rows_without_a_valid_sequence(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every transcript row carries a sequence; one without a valid one is skipped."""
    _patch_passthrough_render(monkeypatch)
    memories = [
        SimpleNamespace(
            created_at=5.0,
            metadata={"sequence": 10, "items": [{"role": "assistant", "content": "seq-row"}]},
        ),
        SimpleNamespace(
            created_at=1.0,
            metadata={"items": [{"role": "assistant", "content": "no-seq-row"}]},
        ),
        SimpleNamespace(
            created_at=2.0,
            metadata={"sequence": "bad-seq", "items": [{"role": "assistant", "content": "bad-seq-row"}]},
        ),
    ]
    motet = _fake_motet(memories)

    out = transcript_replay.get_conversation_history_from_transcripts(motet, "conv-3")

    assert [m.content for _, m in out] == ["seq-row"]


def test_replay_multi_turn_with_panel_agents_preserves_per_turn_ordering(monkeypatch: pytest.MonkeyPatch) -> None:
    """Two user turns each with sub-agents; root assistant follows sub-agents in each turn."""
    _patch_passthrough_render(monkeypatch)
    memories = [
        # Turn 1: root reserves seq=1, sub-agents finish later with seq=2,3
        SimpleNamespace(
            created_at=1.0,
            metadata={
                "sequence": 1,
                "agent_id": "core.default",
                "root_agent_id": "core.default",
                "root_turn": True,
                "items": [
                    {"role": "user", "content": "turn-1-question"},
                    {"role": "assistant", "content": "turn-1-synthesis"},
                ],
            },
        ),
        SimpleNamespace(
            created_at=2.0,
            metadata={
                "sequence": 2,
                "agent_id": "expert-panel.a",
                "root_turn": False,
                "items": [{"role": "assistant", "content": "turn-1-sub-a"}],
            },
        ),
        SimpleNamespace(
            created_at=3.0,
            metadata={
                "sequence": 3,
                "agent_id": "expert-panel.b",
                "root_turn": False,
                "items": [{"role": "assistant", "content": "turn-1-sub-b"}],
            },
        ),
        # Turn 2: root reserves seq=4, sub-agents finish later with seq=5,6
        SimpleNamespace(
            created_at=4.0,
            metadata={
                "sequence": 4,
                "agent_id": "core.default",
                "root_agent_id": "core.default",
                "root_turn": True,
                "items": [
                    {"role": "user", "content": "turn-2-question"},
                    {"role": "assistant", "content": "turn-2-synthesis"},
                ],
            },
        ),
        SimpleNamespace(
            created_at=5.0,
            metadata={
                "sequence": 5,
                "agent_id": "expert-panel.a",
                "root_turn": False,
                "items": [{"role": "assistant", "content": "turn-2-sub-a"}],
            },
        ),
        SimpleNamespace(
            created_at=6.0,
            metadata={
                "sequence": 6,
                "agent_id": "expert-panel.b",
                "root_turn": False,
                "items": [{"role": "assistant", "content": "turn-2-sub-b"}],
            },
        ),
    ]
    motet = _fake_motet(memories)

    out = transcript_replay.get_conversation_history_from_transcripts(motet, "conv-5")
    msgs = [m for _, m in out]

    assert [m.role for m in msgs] == [
        "user", "assistant", "assistant", "assistant",
        "user", "assistant", "assistant", "assistant",
    ]
    assert [m.content for m in msgs] == [
        "turn-1-question", "turn-1-sub-a", "turn-1-sub-b", "turn-1-synthesis",
        "turn-2-question", "turn-2-sub-a", "turn-2-sub-b", "turn-2-synthesis",
    ]


def test_replay_assistant_only_conversation_preserves_order(monkeypatch: pytest.MonkeyPatch) -> None:
    """Edge case: no user messages at all — assistant rows should be preserved in sequence order."""
    _patch_passthrough_render(monkeypatch)
    memories = [
        SimpleNamespace(
            created_at=1.0,
            metadata={"sequence": 1, "items": [{"role": "assistant", "content": "first"}]},
        ),
        SimpleNamespace(
            created_at=2.0,
            metadata={"sequence": 2, "items": [{"role": "assistant", "content": "second"}]},
        ),
    ]
    motet = _fake_motet(memories)

    out = transcript_replay.get_conversation_history_from_transcripts(motet, "conv-6")
    msgs = [m for _, m in out]

    assert [m.content for m in msgs] == ["first", "second"]


def test_replay_keeps_tool_results_glued_when_reordering_past_root(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Sub-agent tool_calls + tools stay adjacent when moved before root synthesis.

    Root transcripts often reserve a lower sequence than later sub-agent
    finalizations. Reorder must not emit assistant(tool_calls), root text, then
    stranded tool results (DeepSeek/OpenAI 400).
    """
    _patch_passthrough_render(monkeypatch)
    tool_calls = [
        {
            "call_id": "call_1",
            "tool_name": "Read",
            "arguments_json": "{}",
        }
    ]
    memories = [
        SimpleNamespace(
            created_at=1.0,
            metadata={
                "sequence": 1,
                "agent_id": "core.default",
                "root_agent_id": "core.default",
                "root_turn": True,
                "items": [
                    {"role": "user", "content": "inspect"},
                    {"role": "assistant", "content": "synthesis"},
                ],
            },
        ),
        SimpleNamespace(
            created_at=2.0,
            metadata={
                "sequence": 2,
                "agent_id": "expert-panel.a",
                "root_agent_id": "core.default",
                "root_turn": False,
                "items": [
                    {
                        "role": "assistant",
                        "content": "",
                        "tool_calls_canonical": tool_calls,
                    },
                    {
                        "role": "tool",
                        "content": "file body",
                        "tool_call_id": "call_1",
                        "name": "Read",
                    },
                ],
            },
        ),
    ]
    motet = _fake_motet(memories)

    out = transcript_replay.get_conversation_history_from_transcripts(motet, "conv-tools")
    msgs = [m for _, m in out]

    assert [m.role for m in msgs] == ["user", "assistant", "tool", "assistant"]
    assert msgs[1].tool_calls_canonical
    assert msgs[2].tool_call_id == "call_1"
    assert msgs[3].content == "synthesis"


def test_replay_stamps_parent_agent_id_on_nested_assistant(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_passthrough_render(monkeypatch)
    memories = [
        SimpleNamespace(
            created_at=1.0,
            metadata={
                "sequence": 1,
                "agent_id": "core.default.spawn-1",
                "root_agent_id": "core.default",
                "parent_agent_id": "core.default",
                "root_turn": False,
                "items": [{"role": "assistant", "content": "price is 12", "agent_id": "core.default.spawn-1"}],
            },
        ),
    ]
    motet = _fake_motet(memories)
    out = transcript_replay.get_conversation_history_from_transcripts(motet, "conv-parent")
    msg = out[0][1]
    assert msg.parent_agent_id == "core.default"
    item = transcript_replay.message_to_history_item(msg, "2026-08-25T00:00:00Z")
    assert item is not None
    assert item["agent_id"] == "core.default.spawn-1"
    assert item["parent_agent_id"] == "core.default"
    assert "thinking_text" not in item


def test_replay_stamps_thinking_text_on_history_item_not_content(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_passthrough_render(monkeypatch)
    memories = [
        SimpleNamespace(
            created_at=1.0,
            metadata={
                "sequence": 1,
                "agent_id": "core.default",
                "root_turn": True,
                "thinking_text": "I should greet the user.",
                "thinking_ms": 2600,
                "model_calls": [{"step": 1, "label": "Calling the model", "status": "done", "duration_ms": 900}],
                "items": [
                    {"role": "user", "content": "hi"},
                    {"role": "assistant", "content": "hello", "agent_id": "core.default"},
                ],
            },
        ),
    ]
    motet = _fake_motet(memories)
    out = transcript_replay.get_conversation_history_from_transcripts(motet, "conv-think")
    user, assistant = out[0][1], out[1][1]
    assert user.role == "user"
    assert assistant.content == "hello"
    assert (assistant.metadata or {}).get("thinking_text") == "I should greet the user."
    assert assistant.reasoning_content is None

    item = transcript_replay.message_to_history_item(assistant, "2026-08-28T00:00:00Z")
    assert item is not None
    assert item["content"] == "hello"
    assert item["thinking_text"] == "I should greet the user."
    assert item["thinking_ms"] == 2600
    assert item["model_calls"][0]["label"] == "Calling the model"


def test_replay_old_row_without_thinking_still_loads(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_passthrough_render(monkeypatch)
    memories = [
        SimpleNamespace(
            created_at=1.0,
            metadata={
                "sequence": 1,
                "agent_id": "core.default",
                "items": [{"role": "assistant", "content": "legacy", "agent_id": "core.default"}],
            },
        ),
    ]
    motet = _fake_motet(memories)
    out = transcript_replay.get_conversation_history_from_transcripts(motet, "conv-legacy")
    msg = out[0][1]
    item = transcript_replay.message_to_history_item(msg, "2026-08-28T00:00:00Z")
    assert item is not None
    assert item["content"] == "legacy"
    assert "thinking_text" not in item
    assert "thinking_ms" not in item


def test_to_turn_messages_strips_display_thinking() -> None:
    msgs = to_turn_messages(
        [
            Message(
                role="assistant",
                content="hello",
                metadata={"thinking_text": "secret reasoning", "other": "keep"},
            )
        ]
    )
    assert msgs[0].content == "hello"
    assert msgs[0].metadata.get("other") == "keep"
    assert "thinking_text" not in msgs[0].metadata
    assert msgs[0].reasoning_content is None


def test_replay_stamps_cost_usd_on_history_item(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_passthrough_render(monkeypatch)
    memories = [
        SimpleNamespace(
            created_at=1.0,
            metadata={
                "sequence": 1,
                "agent_id": "core.default",
                "root_turn": True,
                "cost_usd": 0.0124,
                "items": [
                    {"role": "user", "content": "hi"},
                    {"role": "assistant", "content": "hello", "agent_id": "core.default"},
                ],
            },
        ),
    ]
    motet = _fake_motet(memories)
    out = transcript_replay.get_conversation_history_from_transcripts(motet, "conv-cost")
    assistant = out[1][1]
    assert (assistant.metadata or {}).get("cost_usd") == pytest.approx(0.0124)
    item = transcript_replay.message_to_history_item(assistant, "2026-08-29T00:00:00Z")
    assert item is not None
    assert item["cost_usd"] == pytest.approx(0.0124)


def test_replay_stamps_history_sent_on_history_item(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_passthrough_render(monkeypatch)
    record = {"tokens": 24_100, "size": 80_000, "limited_by": "setting", "turns_sent": 12, "turns_left_out": 40}
    memories = [
        SimpleNamespace(
            created_at=1.0,
            metadata={
                "sequence": 1,
                "agent_id": "core.default",
                "root_turn": True,
                "history_sent": record,
                "items": [
                    {"role": "user", "content": "hi"},
                    {"role": "assistant", "content": "hello", "agent_id": "core.default"},
                ],
            },
        ),
    ]
    motet = _fake_motet(memories)
    out = transcript_replay.get_conversation_history_from_transcripts(motet, "conv-history-sent")
    assistant = out[1][1]
    assert (assistant.metadata or {}).get("history_sent") == record
    item = transcript_replay.message_to_history_item(assistant, "2026-12-05T00:00:00Z")
    assert item is not None
    assert item["history_sent"] == record


def test_to_turn_messages_strips_display_history_sent() -> None:
    msgs = to_turn_messages(
        [Message(role="assistant", content="hello", metadata={"history_sent": {"tokens": 10}, "other": "keep"})]
    )
    assert msgs[0].metadata.get("other") == "keep"
    assert "history_sent" not in msgs[0].metadata


def test_to_turn_messages_strips_display_cost() -> None:
    msgs = to_turn_messages(
        [
            Message(
                role="assistant",
                content="hello",
                metadata={"cost_usd": 0.0124, "other": "keep"},
            )
        ]
    )
    assert msgs[0].metadata.get("other") == "keep"
    assert "cost_usd" not in msgs[0].metadata


def test_replay_uses_stored_tool_summaries_on_history_item(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    items = [
        Message(role="user", content="price?"),
        ToolCallRequest(call_id="c1", tool_name="core.web_search", arguments_json="{}"),
        ToolCallResult(
            call_id="c1",
            tool_name="core.web_search",
            output={"preview": "Acme is $12"},
            is_error=False,
        ),
        Message(role="assistant", content="12", agent_id="core.default"),
    ]

    def _fake_deserialize(raw: Any) -> List[Any]:
        return items

    monkeypatch.setattr(transcript_codec, "deserialize_transcript_items", _fake_deserialize)
    monkeypatch.setattr(
        transcript_rendering,
        "render_transcript_items_to_messages",
        lambda items, **k: [i for i in items if isinstance(i, Message)],
    )
    memories = [
        SimpleNamespace(
            created_at=1.0,
            metadata={
                "sequence": 1,
                "agent_id": "core.default",
                "root_turn": True,
                "tool_summaries": [
                    {"tool_name": "core.web_search", "status": "success", "preview": "Acme is $12"},
                ],
                "items": [{"placeholder": True}],
            },
        ),
    ]
    motet = _fake_motet(memories)
    out = transcript_replay.get_conversation_history_from_transcripts(motet, "conv-tools")
    assistant = out[-1][1]
    assert assistant.content == "12"
    assert (assistant.metadata or {}).get("tool_summaries") == [
        {"tool_name": "core.web_search", "status": "success", "preview": "Acme is $12"},
    ]
    item = transcript_replay.message_to_history_item(assistant, "2026-08-28T00:00:00Z")
    assert item is not None
    assert item["tool_summaries"] == [
        {"tool_name": "core.web_search", "status": "success", "preview": "Acme is $12"},
    ]
    assert "arguments_json" not in str(item)


def test_replay_uses_stored_media_on_history_item(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    items = [
        Message(role="user", content="screenshot?"),
        Message(role="assistant", content="here", agent_id="core.default"),
    ]

    monkeypatch.setattr(transcript_codec, "deserialize_transcript_items", lambda raw: items)
    monkeypatch.setattr(
        transcript_rendering,
        "render_transcript_items_to_messages",
        lambda items, **k: [i for i in items if isinstance(i, Message)],
    )
    memories = [
        SimpleNamespace(
            created_at=1.0,
            metadata={
                "sequence": 1,
                "agent_id": "core.default",
                "root_turn": True,
                "media": [
                    {
                        "type": "media",
                        "media_type": "image",
                        "mime_type": "image/png",
                        "artifact_id": "art-shot-1",
                    },
                ],
                "items": [{"placeholder": True}],
            },
        ),
    ]
    motet = _fake_motet(memories)
    out = transcript_replay.get_conversation_history_from_transcripts(motet, "conv-shot")
    assistant = out[-1][1]
    assert assistant.content == "here"
    assert (assistant.metadata or {}).get("media") == [
        {
            "type": "media",
            "media_type": "image",
            "mime_type": "image/png",
            "artifact_id": "art-shot-1",
        },
    ]
    item = transcript_replay.message_to_history_item(assistant, "2026-09-08T00:00:00Z")
    assert item is not None
    assert item["media"] == [
        {
            "type": "media",
            "media_type": "image",
            "mime_type": "image/png",
            "artifact_id": "art-shot-1",
        },
    ]


def test_replay_empty_tool_summaries_are_not_filled_from_items(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    items = [
        Message(role="user", content="analyze fast food"),
        ToolCallRequest(call_id="c1", tool_name="core.tools_search", arguments_json="{}"),
        ToolCallResult(
            call_id="c1",
            tool_name="core.tools_search",
            output={"preview": "expert-panel.recall_discussion"},
            is_error=False,
        ),
        Message(role="assistant", content="optimistic take", agent_id="expert-panel.optimist"),
    ]

    monkeypatch.setattr(transcript_codec, "deserialize_transcript_items", lambda raw: items)
    monkeypatch.setattr(
        transcript_rendering,
        "render_transcript_items_to_messages",
        lambda items, **k: [i for i in items if isinstance(i, Message)],
    )
    memories = [
        SimpleNamespace(
            created_at=1.0,
            metadata={
                "sequence": 1,
                "agent_id": "expert-panel.optimist",
                "root_turn": False,
                "tool_summaries": [],
                "items": [{"placeholder": True}],
            },
        ),
    ]
    motet = _fake_motet(memories)
    out = transcript_replay.get_conversation_history_from_transcripts(motet, "conv-panel")
    assistant = out[-1][1]
    assert assistant.content == "optimistic take"
    assert not (assistant.metadata or {}).get("tool_summaries")
    item = transcript_replay.message_to_history_item(assistant, "2026-08-30T00:00:00Z")
    assert item is not None
    assert "tool_summaries" not in item


def test_replay_uses_stored_parent_tool_summaries_when_items_have_no_tools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two-step parent turns store only the final write-up; summaries live on the row."""
    _patch_passthrough_render(monkeypatch)
    memories = [
        SimpleNamespace(
            created_at=1.0,
            metadata={
                "sequence": 1,
                "agent_id": "core.default",
                "root_turn": True,
                "tool_summaries": [
                    {
                        "tool_name": "core.browse_page",
                        "status": "success",
                        "preview": "CNN homepage",
                        "step": 1,
                    },
                ],
                "items": [
                    {"role": "user", "content": "browse cnn.com and read it"},
                    {"role": "assistant", "content": "Here are today's headlines."},
                ],
            },
        ),
    ]
    motet = _fake_motet(memories)
    out = transcript_replay.get_conversation_history_from_transcripts(motet, "conv-browse")
    assistant = out[-1][1]
    assert assistant.content == "Here are today's headlines."
    item = transcript_replay.message_to_history_item(assistant, "2026-08-28T00:00:00Z")
    assert item is not None
    assert item["tool_summaries"] == [
        {"tool_name": "core.browse_page", "status": "success", "preview": "CNN homepage", "step": 1},
    ]


def test_replay_uses_stored_child_tool_summaries(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_passthrough_render(monkeypatch)
    memories = [
        SimpleNamespace(
            created_at=1.0,
            metadata={
                "sequence": 1,
                "agent_id": "core.default.spawn-1",
                "root_turn": False,
                "tool_summaries": [
                    {"tool_name": "core.web_search", "status": "success", "preview": "list price"},
                ],
                "items": [
                    {"role": "assistant", "content": "price is 12", "agent_id": "core.default.spawn-1"},
                ],
            },
        ),
    ]
    motet = _fake_motet(memories)
    out = transcript_replay.get_conversation_history_from_transcripts(motet, "conv-child")
    msg = out[0][1]
    assert msg.content == "price is 12"
    item = transcript_replay.message_to_history_item(msg, "2026-08-28T00:00:00Z")
    assert item is not None
    assert item["tool_summaries"] == [
        {"tool_name": "core.web_search", "status": "success", "preview": "list price"},
    ]


def test_to_turn_messages_strips_display_tool_summaries() -> None:
    msgs = to_turn_messages(
        [
            Message(
                role="assistant",
                content="hello",
                metadata={
                    "tool_summaries": [{"tool_name": "core.web_search", "status": "success"}],
                    "other": "keep",
                },
            )
        ]
    )
    assert msgs[0].content == "hello"
    assert msgs[0].metadata.get("other") == "keep"
    assert "tool_summaries" not in msgs[0].metadata


def test_to_turn_messages_strips_display_media() -> None:
    msgs = to_turn_messages(
        [
            Message(
                role="assistant",
                content="hello",
                metadata={
                    "media": [{"artifact_id": "art-1", "mime_type": "image/png"}],
                    "other": "keep",
                },
            )
        ]
    )
    assert msgs[0].content == "hello"
    assert msgs[0].metadata.get("other") == "keep"
    assert "media" not in msgs[0].metadata


def test_replay_puts_stored_citations_on_the_history_item_and_turn_messages_drop_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_passthrough_render(monkeypatch)
    citation = {"citation_id": "S1", "kind": "file", "artifact_id": "a1", "file": "msa.pdf", "page": 81, "label": "msa.pdf, page 81",
                "api_path": "/api/v1/artifacts/a1/download", "cited": True}
    memories = [SimpleNamespace(created_at=1.0, metadata={
        "sequence": 1, "agent_id": "core.default", "root_turn": True,
        "items": [{"role": "user", "content": "What is the cap?"},
                  {"role": "assistant", "content": "USD 2,400,000 (p. 81)", "agent_id": "core.default"}],
        "citations": [citation, {"file": "no id"}],
    })]
    assistant = transcript_replay.get_conversation_history_from_transcripts(_fake_motet(memories), "conv-c")[-1][1]

    item = transcript_replay.message_to_history_item(assistant, "2026-10-23T00:00:00Z")

    assert item is not None and item["citations"] == [citation]
    assert "citations" not in to_turn_messages([assistant])[0].metadata


def test_replay_stamps_spawn_children_on_history_item(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_passthrough_render(monkeypatch)
    pointers = [
        {
            "child_conversation_id": "conv-parent__spawn_1",
            "agent_id": "core.default.spawn-1",
            "title": "research pricing",
            "preview": "price is 12",
            "cost_usd": 0.004,
        }
    ]
    memories = [
        SimpleNamespace(
            created_at=1.0,
            metadata={
                "sequence": 1,
                "agent_id": "core.default",
                "root_turn": True,
                "spawn_children": pointers,
                "items": [
                    {"role": "user", "content": "fan out"},
                    {"role": "assistant", "content": "here is the synthesis", "agent_id": "core.default"},
                ],
            },
        ),
    ]
    motet = _fake_motet(memories)
    out = transcript_replay.get_conversation_history_from_transcripts(motet, "conv-parent")
    user, assistant = out[0][1], out[1][1]
    assert user.role == "user"
    assert assistant.content == "here is the synthesis"
    assert (assistant.metadata or {}).get("spawn_children") == pointers
    item = transcript_replay.message_to_history_item(assistant, "2026-08-29T00:00:00Z")
    assert item is not None
    assert item["content"] == "here is the synthesis"
    assert item["spawn_children"] == pointers
    assert "spawn_children" not in transcript_replay.message_to_history_item(user, "2026-08-29T00:00:00Z")


def test_parent_replay_skips_leaked_subagent_transcripts(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_passthrough_render(monkeypatch)
    monkeypatch.setattr(
        "motet.core.conversations.lineage.is_child_conversation_id",
        lambda conversation_id, *, tenant_id=None: False,
    )
    memories = [
        SimpleNamespace(
            created_at=1.0,
            metadata={
                "sequence": 1,
                "agent_id": "core.default",
                "root_turn": True,
                "items": [
                    {"role": "user", "content": "browse both"},
                    {"role": "assistant", "content": "here is the synthesis"},
                ],
            },
        ),
        SimpleNamespace(
            created_at=2.0,
            metadata={
                "sequence": 2,
                "agent_id": "core.subagent",
                "items": [
                    {"role": "user", "content": "read cnn"},
                    {"role": "assistant", "content": "cnn summary"},
                ],
            },
        ),
    ]
    motet = _fake_motet(memories)
    motet.tenant_id = "tenant-1"
    out = transcript_replay.get_conversation_history_from_transcripts(motet, "parent-conv")
    msgs = [m for _, m in out]
    assert [m.role for m in msgs] == ["user", "assistant"]
    assert [m.content for m in msgs] == ["browse both", "here is the synthesis"]


def test_isolated_child_replay_keeps_subagent_transcripts(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_passthrough_render(monkeypatch)
    monkeypatch.setattr(
        "motet.core.conversations.lineage.is_child_conversation_id",
        lambda conversation_id, *, tenant_id=None: True,
    )
    memories = [
        SimpleNamespace(
            created_at=1.0,
            metadata={
                "sequence": 1,
                "agent_id": "core.subagent",
                "items": [
                    {"role": "user", "content": "read cnn"},
                    {"role": "assistant", "content": "cnn summary"},
                ],
            },
        ),
    ]
    motet = _fake_motet(memories)
    motet.tenant_id = "tenant-1"
    out = transcript_replay.get_conversation_history_from_transcripts(motet, "iso-child")
    msgs = [m for _, m in out]
    assert [m.content for m in msgs] == ["read cnn", "cnn summary"]


def test_to_turn_messages_strips_display_spawn_children() -> None:
    msgs = to_turn_messages(
        [
            Message(
                role="assistant",
                content="hello",
                metadata={
                    "spawn_children": [
                        {"child_conversation_id": "conv-1__spawn_1", "title": "brief"},
                    ],
                    "other": "keep",
                },
            )
        ]
    )
    assert msgs[0].content == "hello"
    assert msgs[0].metadata.get("other") == "keep"
    assert "spawn_children" not in msgs[0].metadata


def test_each_message_carries_its_turns_sequence(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_passthrough_render(monkeypatch)
    memories = [
        SimpleNamespace(created_at=2.0, metadata={"sequence": 42, "items": [
            {"role": "user", "content": "u42"}, {"role": "assistant", "content": "a42"}]}),
        SimpleNamespace(created_at=1.0, metadata={"sequence": 41, "items": [
            {"role": "user", "content": "u41"}, {"role": "assistant", "content": "a41"}]}),
    ]
    out = transcript_replay.get_conversation_history_from_transcripts(_fake_motet(memories), "conv-1")
    assert [(m.content, m.metadata[transcript_replay.TURN_SEQUENCE_KEY]) for _, m in out] == [
        ("u41", 41), ("a41", 41), ("u42", 42), ("a42", 42)]
