"""
Motet - Mock Adapter Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-23

Description:
Unit tests for the MockAdapter implementation to ensure
canonical request handling, streaming behavior, and content_parts flattening.

Dependencies:
- pytest: Test framework
- motet.core.types: Canonical request/response types
- motet.core.models.adapters.providers: Adapter implementations

Usage:
pytest tests/unit/core/providers/test_mock_adapter.py

Notes:
"""

from __future__ import annotations

from motet.core.models.adapters.providers.mock import MockAdapter
from motet.core.types import (
    LLMRequest,
    Message,
    StopEvent,
    StopReason,
    TextDeltaEvent,
)


def test_mock_adapter_complete_echo() -> None:
    adapter = MockAdapter(provider="mock", adapter_name="mock")
    req = LLMRequest(messages=[Message(role="user", content="Hello")], model_settings={"model_name": "mock-small"})
    resp = adapter.complete(req)
    assert resp.output_text is not None
    assert "Hello" in resp.output_text
    assert resp.stop_reason == StopReason.NATURAL_STOP


def test_mock_adapter_stream_emits_tokens_and_stop() -> None:
    adapter = MockAdapter(provider="mock", adapter_name="mock")
    req = LLMRequest(messages=[Message(role="user", content="Hello")], model_settings={"model_name": "mock-small"})
    events = list(adapter.stream(req))
    assert any(isinstance(ev, TextDeltaEvent) for ev in events)
    assert any(isinstance(ev, StopEvent) for ev in events)
