"""
Motet - Moonshot Kimi Adapter Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-23

Description:
    Unit tests for live Moonshot ModelSpec registration and Chat Completions
    generation params (K3 reasoning_effort, K2.7 always-on thinking, K2.6
    toggleable thinking{}).

Dependencies:
    - pytest: Test framework
    - motet.core.models.specs: MODEL_REGISTRY / get_model_spec
    - motet.core.models.adapters.providers.moonshot_chat_completions: param helpers

Usage:
    pytest tests/unit/core/providers/test_moonshot_k3.py
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from motet.core.models.registry import get_model_spec
from motet.core.models.specs import (
    CAP_REASONING,
    CAP_TOOL_USE,
    CAP_VISION,
    MODEL_REGISTRY,
)
from motet.core.models.adapters.providers import moonshot_chat_completions as moon


def test_moonshot_live_catalog_only() -> None:
    assert set(MODEL_REGISTRY["moonshot"].keys()) == {
        "kimi-k2.6",
        "kimi-k2.7-code",
        "kimi-k2.7-code-highspeed",
        "kimi-k3",
        "kimi-k3.1-pro",
        "kimi-k3.1-pro-highspeed",
    }


def test_kimi_k3_model_spec() -> None:
    spec = get_model_spec("moonshot", "kimi-k3")
    assert spec is not None
    assert spec.display_name == "Kimi K3"
    assert CAP_TOOL_USE in spec.capabilities
    assert CAP_VISION in spec.capabilities
    assert CAP_REASONING in spec.capabilities
    assert spec.default_adapter == "chat_completions"
    assert spec.max_output_tokens == 131072
    assert spec.supported_builtin_tools == []
    assert spec.base_url == "https://api.moonshot.ai/v1"
    assert spec.pricing is not None
    assert spec.pricing.input_per_1k == Decimal("0.003")
    assert spec.pricing.output_per_1k == Decimal("0.015")
    assert spec.pricing.cache_read_discount_pct == Decimal("90.0")


def test_kimi_k26_and_k27_model_specs() -> None:
    k26 = get_model_spec("moonshot", "kimi-k2.6")
    assert k26 is not None
    assert CAP_VISION in k26.capabilities
    assert CAP_REASONING in k26.capabilities
    assert k26.pricing is not None
    assert k26.pricing.input_per_1k == Decimal("0.00095")
    assert k26.pricing.output_per_1k == Decimal("0.004")

    k27 = get_model_spec("moonshot", "kimi-k2.7-code")
    assert k27 is not None
    assert CAP_VISION in k27.capabilities
    assert k27.supported_builtin_tools == []

    hs = get_model_spec("moonshot", "kimi-k2.7-code-highspeed")
    assert hs is not None
    assert hs.pricing is not None
    assert hs.pricing.input_per_1k == Decimal("0.0019")
    assert hs.pricing.output_per_1k == Decimal("0.008")


def test_kimi_k3_generation_params_always_on_reasoning() -> None:
    params: dict = {}
    emit = moon._apply_moonshot_generation_params(
        params,
        model_name="kimi-k3",
        settings={"enable_thinking": False, "reasoning_effort": "high", "max_tokens": 4096},
        moonshot_tools=None,
    )
    assert emit is True
    assert params["reasoning_effort"] == "high"
    assert params["max_completion_tokens"] == 4096
    assert "max_tokens" not in params
    assert "temperature" not in params
    assert "extra_body" not in params


def test_kimi_k3_reasoning_effort_clamps_unsupported_rungs() -> None:
    params: dict = {}
    moon._apply_moonshot_generation_params(
        params,
        model_name="kimi-k3",
        settings={"reasoning_effort": "medium"},
        moonshot_tools=None,
    )
    assert params["reasoning_effort"] == "low"

    params = {}
    moon._apply_moonshot_generation_params(
        params,
        model_name="kimi-k3",
        settings={"reasoning_effort": "xhigh"},
        moonshot_tools=None,
    )
    assert params["reasoning_effort"] == "high"


def test_kimi_k3_generation_params_default_max_completion_tokens() -> None:
    params: dict = {}
    moon._apply_moonshot_generation_params(
        params,
        model_name="kimi-k3",
        settings={},
        moonshot_tools=None,
    )
    assert params["max_completion_tokens"] == 131072
    assert params["reasoning_effort"] == "max"


def test_kimi_k3_prefers_max_completion_tokens_setting() -> None:
    params: dict = {}
    moon._apply_moonshot_generation_params(
        params,
        model_name="kimi-k3",
        settings={"max_completion_tokens": 65536, "max_tokens": 1000},
        moonshot_tools=None,
    )
    assert params["max_completion_tokens"] == 65536


def test_kimi_k3_attaches_tools_without_thinking_block() -> None:
    tools = [{"type": "function", "function": {"name": "get_weather", "parameters": {}}}]
    params: dict = {}
    emit = moon._apply_moonshot_generation_params(
        params,
        model_name="kimi-k3",
        settings={"enable_thinking": True},
        moonshot_tools=tools,
    )
    assert emit is True
    assert params["tools"] == tools
    assert params.get("extra_body") is None
    assert params["reasoning_effort"] == "max"


def test_kimi_k26_uses_thinking_block() -> None:
    params: dict = {}
    emit = moon._apply_moonshot_generation_params(
        params,
        model_name="kimi-k2.6",
        settings={"enable_thinking": True},
        moonshot_tools=None,
    )
    assert emit is True
    assert params["max_tokens"] == 65536
    assert params["temperature"] == 1.0
    assert params["extra_body"] == {"thinking": {"type": "enabled"}}
    assert "reasoning_effort" not in params


def test_kimi_k26_disables_thinking_when_requested() -> None:
    params: dict = {}
    emit = moon._apply_moonshot_generation_params(
        params,
        model_name="kimi-k2.6",
        settings={"enable_thinking": False},
        moonshot_tools=None,
    )
    assert emit is False
    assert params["temperature"] == 0.6
    assert params["extra_body"] == {"thinking": {"type": "disabled"}}


def test_kimi_k27_code_always_on_thinking() -> None:
    for model_name in ("kimi-k2.7-code", "kimi-k2.7-code-highspeed"):
        params: dict = {}
        emit = moon._apply_moonshot_generation_params(
            params,
            model_name=model_name,
            settings={"enable_thinking": False},
            moonshot_tools=None,
        )
        assert emit is True
        assert params["temperature"] == 1.0
        assert params["extra_body"] == {"thinking": {"type": "enabled"}}
        assert "reasoning_effort" not in params


def test_ensure_reasoning_content_on_assistant_tool_calls() -> None:
    messages = [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "t", "arguments": "{}"}}],
        }
    ]
    moon._ensure_reasoning_content(messages)
    assert messages[0]["reasoning_content"] == ""


@pytest.mark.parametrize("model_name", ["kimi-k3", "kimi-k3.1-pro", "kimi-k3.1-pro-highspeed"])
def test_the_k3_series_sends_an_effort_and_no_sampling(model_name: str) -> None:
    params: dict = {"model": model_name}
    moon._apply_moonshot_generation_params(params, model_name=model_name, settings={"temperature": 0.7}, moonshot_tools=None)
    assert params["reasoning_effort"] == "max"
    assert "temperature" not in params and "extra_body" not in params
