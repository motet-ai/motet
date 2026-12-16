"""
Motet - Orchestrator Response Metadata Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-14

Description:
    Focused tests for metadata preservation in the distributed orchestrator
    response aggregation path. These tests ensure terminal stream metadata
    (media, usage) survives non-streaming chat execution, and that the reply
    holds only the conversation's agent's text, not nested turns' tokens.

Dependencies:
    - pytest for async test execution
    - motet.core.orchestration.orchestrator for response aggregation
    - motet.core.types for canonical message models

Usage:
    pytest tests/unit/core/orchestration/test_orchestrator_response_metadata.py

Notes:
    - The stream source is stubbed to keep the test isolated from Redis and
      worker infrastructure.
"""

from __future__ import annotations

from typing import Any, AsyncGenerator

import pytest

from motet.core.orchestration.orchestrator import DistributedOrchestrator
from motet.core.types import Message


@pytest.mark.asyncio
async def test_run_preserves_terminal_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    """Non-streaming run should return the end frame's metadata in Response.raw."""

    orchestrator = DistributedOrchestrator()
    media = [{"artifact_id": "image-1", "media_type": "image"}]

    async def _stream_events(*args: Any, **kwargs: Any) -> AsyncGenerator[dict[str, Any], None]:
        _ = args, kwargs
        yield {"event": "token", "data": "answer"}
        yield {"event": "end", "content": "answer", "media": media}

    monkeypatch.setattr(orchestrator, "stream_events", _stream_events)

    response = await orchestrator.run(object(), [Message(role="user", content="question")])

    assert response.content == "answer"
    assert response.raw is not None
    assert response.raw["media"] == media


@pytest.mark.asyncio
async def test_run_maps_terminal_usage_onto_response(monkeypatch: pytest.MonkeyPatch) -> None:
    """Non-streaming run should populate Response usage fields from end.usage."""

    orchestrator = DistributedOrchestrator()
    usage = {
        "prompt_tokens": 12,
        "completion_tokens": 34,
        "total_tokens": 46,
        "reasoning_tokens": 5,
    }

    async def _stream_events(*args: Any, **kwargs: Any) -> AsyncGenerator[dict[str, Any], None]:
        _ = args, kwargs
        yield {"event": "token", "data": "answer"}
        yield {"event": "end", "content": "answer", "usage": usage}

    monkeypatch.setattr(orchestrator, "stream_events", _stream_events)

    response = await orchestrator.run(object(), [Message(role="user", content="question")])

    assert response.content == "answer"
    assert response.usage_tokens_input == 12
    assert response.usage_tokens_output == 34
    assert response.raw is not None
    assert response.raw["usage"] == usage


@pytest.mark.asyncio
async def test_run_leaves_nested_turns_tokens_out_of_the_reply(monkeypatch: pytest.MonkeyPatch) -> None:
    """dev-ovh 2026-12-14: roundtable's facilitator invited two panelists at
    once, and the non-streaming reply held both panelists' tokens interleaved
    mid-word ahead of the facilitator's synthesis."""

    orchestrator = DistributedOrchestrator()

    async def _stream_events(*args: Any, **kwargs: Any) -> AsyncGenerator[dict[str, Any], None]:
        _ = args, kwargs
        yield {"event": "agent_turn_start", "agent_id": "roundtable.facilitator"}
        yield {"event": "token", "data": "Asking two. ", "agent_id": "roundtable.facilitator"}
        yield {"event": "agent_turn_start", "agent_id": "roundtable.researcher",
               "parent_agent_id": "roundtable.facilitator"}
        yield {"event": "token", "data": "Evid", "agent_id": "roundtable.researcher",
               "parent_agent_id": "roundtable.facilitator"}
        yield {"event": "token", "data": "Cover", "agent_id": "roundtable.practitioner"}
        yield {"event": "token", "data": "ence.", "agent_id": "roundtable.researcher",
               "parent_agent_id": "roundtable.facilitator"}
        yield {"event": "token", "data": "Synthesis.", "agent_id": "roundtable.facilitator"}
        yield {"event": "end", "content": "Asking two. Synthesis."}

    monkeypatch.setattr(orchestrator, "stream_events", _stream_events)

    response = await orchestrator.run(object(), [Message(role="user", content="question")])

    assert response.content == "Asking two. Synthesis."
