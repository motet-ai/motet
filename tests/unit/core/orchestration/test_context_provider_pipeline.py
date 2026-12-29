"""
Motet - Context Provider Pipeline Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-28

Description:
    Unit tests for the context preparation provider pipeline. These
    tests validate provider ordering, memory item serialization behavior,
    the no-double-fetch invariant, long-term recall without a conversation
    filter, and skipping memory recall when the turn has no user query.

Dependencies:
    - dataclasses for lightweight test doubles
    - motet.core.orchestration.context provider modules
    - motet.core.types.Message for canonical user messages

Usage:
    pytest tests/unit/core/orchestration/test_context_provider_pipeline.py

Notes:
    - Tests avoid worker infrastructure and exercise providers directly.
"""

from __future__ import annotations

from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

from motet.core.orchestration.context.memory_context import MemoryRecallProvider
from motet.core.orchestration.context.pipeline import DEFAULT_CONTEXT_PROVIDERS
from motet.core.orchestration.context.token_budget import TokenBudgetProvider
from motet.core.orchestration.context.types import ContextPipelineState
from motet.core.types import MediaPart, Message, TextPart


@dataclass
class _PrepareData:
    include_memory_recall: bool = True


class _MemoryItemWithDump:
    def model_dump(self, mode: str = "python") -> dict[str, Any]:
        return {"content": "from model dump", "mode": mode}


class _MemoryStub:
    def recall_for_turn(self, query: str, **kwargs: Any) -> dict[str, Any]:
        return {"instructions": [], "recalled": [_MemoryItemWithDump()], "pinned": [], "block": "facts", "tokens": 2}

    def inject_fact_block(self, messages: list[Any], block: str) -> list[Any]:
        return messages


@dataclass
class _MotetStub:
    memory: Any = _MemoryStub()
    conversation_id: str = "conv-1"


class _LoggerStub:
    def info(self, *args: Any, **kwargs: Any) -> None:
        return None

    def warning(self, *args: Any, **kwargs: Any) -> None:
        return None


def test_default_context_provider_order_exposes_rag_hook() -> None:
    provider_names = [provider.name for provider in DEFAULT_CONTEXT_PROVIDERS]

    assert provider_names == [
        "conversation_history",
        "memory_recall",
        "files",
        "device",
        "attachment_content",
        "token_budget",
        "earlier_turns_summary",
    ]


def test_memory_provider_prefers_model_dump_for_context_info() -> None:
    state = ContextPipelineState(messages=[Message(role="user", content="remember this")])

    out = MemoryRecallProvider().apply(
        state,
        data=_PrepareData(),
        motet=_MotetStub(),
        logger=_LoggerStub(),
    )

    assert out.context_info["memory_items"] == [{"content": "from model dump", "mode": "json"}]


class _CountingMemoryStub:
    """Memory stub that counts calls to recall_for_turn and inject_fact_block."""

    def __init__(self) -> None:
        self.recall_for_turn_call_count = 0
        self.recall_for_turn_kwargs: dict[str, Any] = {}
        self.inject_call_count = 0
        self.inject_got_block = False
        self.recall_call_count = 0
        self.hybrid_retrieve_call_count = 0

    def recall_for_turn(self, query: str, **kwargs: Any) -> dict[str, Any]:
        self.recall_for_turn_call_count += 1
        self.recall_for_turn_kwargs = kwargs
        return {"instructions": [], "recalled": [_MemoryItemWithDump()], "pinned": [], "block": "facts", "tokens": 2}

    def hybrid_retrieve(self, **kwargs: Any) -> list[Any]:
        self.hybrid_retrieve_call_count += 1
        return []

    def inject_fact_block(self, messages: list[Any], block: str) -> list[Any]:
        self.inject_call_count += 1
        self.inject_got_block = bool(block)
        return messages

    def recall(self, **kwargs: Any) -> list[Any]:
        self.recall_call_count += 1
        return []


def test_memory_provider_does_not_double_fetch() -> None:
    """A single prepare_context memory stage recalls once and injects that block once (#132)."""
    state = ContextPipelineState(messages=[Message(role="user", content="query")])
    counting_memory = _CountingMemoryStub()

    @dataclass
    class _MotetWithCountingMemory:
        memory: Any = counting_memory
        conversation_id: str = "conv-1"

    out = MemoryRecallProvider().apply(
        state,
        data=_PrepareData(),
        motet=_MotetWithCountingMemory(),
        logger=_LoggerStub(),
    )

    assert counting_memory.recall_for_turn_call_count == 1
    assert counting_memory.hybrid_retrieve_call_count == 0
    assert counting_memory.inject_call_count == 1 and counting_memory.inject_got_block
    assert out.context_info["memory_injected_tokens"] == 2 and out.context_info["memory_pinned"] == 0
    # Long-term recall reaches the principal's facts from any conversation.
    assert "conversation_id" not in counting_memory.recall_for_turn_kwargs


def test_memory_provider_skips_recall_without_user_text() -> None:
    counting_memory = _CountingMemoryStub()

    @dataclass
    class _MotetWithCountingMemory:
        memory: Any = counting_memory
        conversation_id: str = "conv-1"

    out = MemoryRecallProvider().apply(
        ContextPipelineState(
            messages=[Message(role="system", content="Analyze the following topic: healthy foods")]
        ),
        data=_PrepareData(),
        motet=_MotetWithCountingMemory(),
        logger=_LoggerStub(),
    )

    assert counting_memory.recall_for_turn_call_count == 0
    assert counting_memory.recall_call_count == 0
    assert counting_memory.inject_call_count == 0
    assert out.context_info["memory_recall_skipped"] == "empty_query"
    assert out.context_info["memory_items"] == []


def test_memory_provider_skips_recall_for_blank_user_text() -> None:
    counting_memory = _CountingMemoryStub()

    @dataclass
    class _MotetWithCountingMemory:
        memory: Any = counting_memory
        conversation_id: str = "conv-1"

    out = MemoryRecallProvider().apply(
        ContextPipelineState(messages=[Message(role="user", content="   ")]),
        data=_PrepareData(),
        motet=_MotetWithCountingMemory(),
        logger=_LoggerStub(),
    )

    assert counting_memory.hybrid_retrieve_call_count == 0
    assert counting_memory.recall_call_count == 0
    assert out.context_info["memory_recall_skipped"] == "empty_query"


def test_token_budget_provider_prunes_oldest_images_to_renderer_limit() -> None:
    messages = [
        Message(
            role="user",
            content=f"image turn {idx}",
            content_parts=[
                TextPart(text=f"image turn {idx}"),
                MediaPart(
                    media_type="image",
                    mime_type="image/jpeg",
                    artifact_id=f"image-{idx}",
                ),
            ],
        )
        for idx in range(9)
    ]
    state = ContextPipelineState(messages=messages)
    motet = SimpleNamespace(conversation_id="conv-1")

    out = TokenBudgetProvider().apply(
        state,
        data=SimpleNamespace(max_context_tokens=None),
        motet=motet,
        logger=_LoggerStub(),
    )

    retained_image_ids = [
        part.artifact_id
        for msg in out.messages
        for part in (getattr(msg, "content_parts", None) or [])
        if getattr(part, "type", None) == "media"
    ]
    assert retained_image_ids == [f"image-{idx}" for idx in range(1, 9)]
    assert out.context_info["image_budget_applied"] is True
    assert out.context_info["image_parts_pruned"] == 1
    assert out.context_info["image_count"] == 8
