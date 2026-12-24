"""
Motet - request shape for Claude Opus 5.6, Sonnet 5.6 and Fable 5.2

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-23

Description:
    The 5.6 / 5.2 Claude models never turn thinking off, and a turn whose output
    failed its schema yields no tool calls to run.

Dependencies:
    - motet.core.models.adapters.providers.anthropic_messages: implementation under test

Usage:
    pytest tests/unit/core/providers/test_anthropic_claude_5_6_request_shape.py -q

Notes:
    - No network calls.
"""

from __future__ import annotations

import pytest

from motet.core.models.adapters.providers import anthropic_messages as adapter
from motet.core.types import StopReason


@pytest.mark.parametrize(
    "model_name, effort",
    [("claude-opus-5-6", "medium"), ("claude-sonnet-5-6", "medium"), ("claude-fable-5-2", "high")],
)
def test_thinking_off_sends_no_thinking_field(model_name: str, effort: str) -> None:
    params: dict = {}
    assert adapter._apply_anthropic_thinking_params(params=params, settings={}, model_name=model_name) is False
    assert "thinking" not in params
    assert adapter._default_anthropic_effort(model_name) == effort


def test_schema_failure_is_an_error_even_with_tool_calls() -> None:
    stop = adapter._stop_reason_to_canonical("schema_enforcement_failed", has_tool_calls=True)
    assert stop is StopReason.ERROR
