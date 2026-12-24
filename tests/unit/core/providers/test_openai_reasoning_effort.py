"""
Motet - OpenAI Reasoning Effort Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-23

Description:
    Unit tests for the effort a call to an OpenAI model sends: which models
    reason and accept ``none``, the Responses ``reasoning`` block with
    thinking on and off, and the ``none`` mapping on the other adapters
    that take the canonical ladder.

Dependencies:
    - pytest
    - motet.core.models.adapters.providers.openai_reasoning, openai_responses,
      anthropic_messages, moonshot_chat_completions

Usage:
    pytest tests/unit/core/providers/test_openai_reasoning_effort.py -q

Notes:
    - The ``none`` model list matches the live API check of 2026-10-23
      recorded in openai_reasoning's header.
"""

from __future__ import annotations

import pytest

from motet.core.models.adapters.providers.anthropic_messages import _normalise_anthropic_effort
from motet.core.models.adapters.providers.moonshot_chat_completions import _map_kimi_k3_reasoning_effort
from motet.core.models.adapters.providers.openai_reasoning import (
    is_openai_reasoning_model,
    openai_model_supports_no_reasoning,
    openai_reasoning_effort,
)
from motet.core.models.adapters.providers.openai_responses import _reasoning_params

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("model", ["gpt-5.1", "gpt-5.2", "gpt-5.4-mini", "gpt-5.5", "gpt-5.6-luna", "gpt-6-luna"])
def test_models_that_accept_no_reasoning(model: str) -> None:
    assert openai_model_supports_no_reasoning(model)
    assert openai_reasoning_effort({"reasoning_effort": "none"}, model, responses=True) == "none"


@pytest.mark.parametrize("model", ["gpt-6-astra", "gpt-5", "gpt-5-mini", "gpt-5-nano", "o3"])
def test_models_without_none_get_their_cheapest_rung(model: str) -> None:
    assert not openai_model_supports_no_reasoning(model)
    assert openai_reasoning_effort({"reasoning_effort": "none"}, model, responses=True) == "low"


def test_only_o_series_gpt5_and_gpt6_reason() -> None:
    assert all(is_openai_reasoning_model(m) for m in ("o3", "o4-mini", "gpt-5", "gpt-5.6-luna", "gpt-6-luna"))
    assert not any(is_openai_reasoning_model(m) for m in ("gpt-4o-mini", "gpt-4.1", "gpt-image-2"))


def test_chat_completions_has_no_max() -> None:
    assert openai_reasoning_effort({"reasoning_effort": "max"}, "gpt-6-luna", responses=True) == "max"
    assert openai_reasoning_effort({"reasoning_effort": "max"}, "gpt-6-luna", responses=False) == "xhigh"


def test_a_reasoning_model_gets_the_turn_effort_with_thinking_off() -> None:
    """Without an effort OpenAI applies the model's default (medium on gpt-6); the turn's effort is sent instead."""
    assert _reasoning_params({"reasoning_effort": "none"}, "gpt-6-luna") == {"effort": "none"}
    assert _reasoning_params({"reasoning_effort": "low"}, "gpt-6-luna") == {"effort": "low"}
    assert _reasoning_params({}, "gpt-6-luna") == {"effort": "medium"}


def test_thinking_adds_summaries() -> None:
    assert _reasoning_params({"enable_thinking": True, "reasoning_effort": "high"}, "gpt-6-luna") == {
        "effort": "high", "summary": "auto"}


def test_a_model_that_does_not_reason_gets_no_reasoning_block() -> None:
    assert _reasoning_params({"reasoning_effort": "low"}, "gpt-4o-mini") is None


def test_other_adapters_map_none_to_their_cheapest_rung() -> None:
    assert _normalise_anthropic_effort("none") == "low"
    assert _map_kimi_k3_reasoning_effort("none") == "low"


def test_gpt_6_1_terra_takes_none_and_gpt_6_2_sol_does_not() -> None:
    from motet.core.models.adapters.providers.openai_reasoning import openai_model_supports_no_reasoning

    assert openai_model_supports_no_reasoning("gpt-6.1-terra")
    assert not openai_model_supports_no_reasoning("gpt-6.2-sol")
