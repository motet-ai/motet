"""
Motet - Claude 5.5 / 5.1 Request Shape Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-29

Description:
    Unit tests that the Anthropic Messages adapter builds requests Claude Fable 5.1,
    Opus 5.5, Sonnet 5.5 and Haiku 5.5 accept, and that their ModelSpecs load.

    Each rule below is a 400 on the live API when broken:
    - Fable 5.1 / Opus 5.5: any thinking-off shape (`disabled`, `enabled` + budget)
    - Sonnet 5.5: `disabled` (thinking off is `between_tools`, nothing else in the
      object, effort high or below)
    - Haiku 5.5: `disabled` above effort high
    - Fable 5.1 / Opus 5.5 / Sonnet 5.5: forced `tool_choice` (`any` / `tool`)
    - all four: `temperature` / `top_p` / `top_k`

    Also covers the refusal stop reason (SAFETY_FILTER, partial tool calls dropped),
    the Anthropic default effort (`medium` on Opus 5.5 / Haiku 5.5), and that the
    `interleaved-thinking-2025-05-14` beta is sent only with fixed-budget thinking.

Dependencies:
    - pytest
    - motet.core.models.adapters.providers.anthropic_messages: implementation under test
    - motet.core.models.specs: MODEL_REGISTRY entries for the four models

Usage:
    pytest tests/unit/core/providers/test_anthropic_claude_5_5_request_shape.py

Notes:
    - No network calls: a stub ``anthropic`` module (client + ``transform_schema``) is
      injected into ``sys.modules`` so the tests run in the Docker test-runner, which
      does not install provider SDKs.
"""

from __future__ import annotations

import sys
import types
from decimal import Decimal
from typing import Any, Dict, Optional

import pytest

NEW_MODELS = ["claude-fable-5-1", "claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5"]
NO_FORCED_TOOL_MODELS = ["claude-fable-5-1", "claude-opus-5-5", "claude-sonnet-5-5"]
ALWAYS_ON_MODELS = ["claude-fable-5-1", "claude-opus-5-5"]
SAMPLING_KEYS = ("temperature", "top_p", "top_k")
SCHEMA = {
    "type": "object",
    "properties": {"label": {"type": "string", "minLength": 1}},
    "required": ["label"],
}


def _text_response(text: str = "ok", stop_reason: str = "end_turn") -> Dict[str, Any]:
    return {
        "content": [{"type": "text", "text": text}],
        "stop_reason": stop_reason,
        "usage": {"input_tokens": 1, "output_tokens": 1},
    }


class _FakeStream:
    def __init__(self, final: Dict[str, Any]):
        self._final = final

    def __enter__(self) -> "_FakeStream":
        return self

    def __exit__(self, *_exc: Any) -> None:
        return None

    def __iter__(self):
        return iter(())


    def get_final_message(self) -> Dict[str, Any]:
        return self._final


class _FakeMessages:
    def __init__(self, captured: Dict[str, Any], response: Dict[str, Any]):
        self._captured = captured
        self._response = response

    def create(self, **params: Any) -> Dict[str, Any]:
        self._captured["create"] = params
        return self._response

    def stream(self, **params: Any) -> _FakeStream:
        self._captured["stream"] = params
        return _FakeStream(self._response)


class _FakeAnthropic:
    captured: Dict[str, Any] = {}
    response: Dict[str, Any] = {}

    def __init__(self, *_args: Any, **_kwargs: Any) -> None:
        self.messages = _FakeMessages(self.__class__.captured, self.__class__.response)


def _fake_transform_schema(schema: Dict[str, Any]) -> Dict[str, Any]:
    """Mark the schema so tests can see the SDK transform ran."""
    return {**schema, "additionalProperties": False}


def _install_fake_anthropic(response: Dict[str, Any]) -> None:
    from motet.core.models.adapters.async_sdk import reset_sdk_client_cache

    _FakeAnthropic.captured = {}
    _FakeAnthropic.response = response
    reset_sdk_client_cache()
    mod = types.ModuleType("anthropic")
    mod.Anthropic = _FakeAnthropic  # type: ignore[attr-defined]
    mod.AsyncAnthropic = _FakeAnthropic  # type: ignore[attr-defined]
    mod.transform_schema = _fake_transform_schema  # type: ignore[attr-defined]
    sys.modules["anthropic"] = mod


def _request(model_name: str, settings: Dict[str, Any], *, schema: Optional[Dict[str, Any]] = None, tools: bool = False):
    from motet.core.types import CanonicalToolSchema, LLMRequest, Message, OutputContract

    return LLMRequest(
        messages=[Message(role="user", content="hi")],
        model_settings={"model_name": model_name, "max_tokens": 1024, **settings},
        output_contract=OutputContract(format="json", json_schema=schema) if schema else None,
        tools=(
            [CanonicalToolSchema(name="lookup", description="Look up", json_schema={"type": "object", "properties": {}})]
            if tools
            else None
        ),
    )


def _adapter():
    from motet.core.models.adapters.providers.anthropic_messages import AnthropicMessagesAdapter

    return AnthropicMessagesAdapter(
        provider="anthropic", adapter_name="messages", credentials={"anthropic_api_key": "test-key"}
    )


def _complete(model_name: str, settings: Dict[str, Any], *, response: Optional[Dict[str, Any]] = None, **kw: Any):
    _install_fake_anthropic(response or _text_response())
    resp = _adapter().complete(_request(model_name, settings, **kw))
    return _FakeAnthropic.captured["create"], resp


def _stream(model_name: str, settings: Dict[str, Any], *, response: Optional[Dict[str, Any]] = None, **kw: Any):
    _install_fake_anthropic(response or _text_response())
    events = list(_adapter().stream(_request(model_name, settings, **kw)))
    return _FakeAnthropic.captured["stream"], events


# ── ModelSpecs ─────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "key,display,inp,out,cache_pct",
    [
        ("claude-fable-5-1", "Claude Fable 5.1", "0.01", "0.05", "97.5"),
        ("claude-opus-5-5", "Claude Opus 5.5", "0.004", "0.02", "95.0"),
        ("claude-sonnet-5-5", "Claude Sonnet 5.5", "0.002", "0.01", "90.0"),
        ("claude-haiku-5-5", "Claude Haiku 5.5", "0.0001", "0.0005", "90.0"),
    ],
)
def test_new_claude_specs_load(key: str, display: str, inp: str, out: str, cache_pct: str) -> None:
    from motet.core.models.registry import get_model_spec
    from motet.core.models.specs import (
        CAP_PROMPT_CACHING,
        CAP_REASONING,
        CAP_STREAM,
        CAP_TOOL_USE,
        CAP_VISION,
    )

    spec = get_model_spec("anthropic", key)
    assert spec is not None
    assert spec.name == key
    assert spec.display_name == display
    assert spec.max_output_tokens == 128000
    assert spec.default_adapter == "messages"
    assert spec.released_at is not None
    assert {CAP_STREAM, CAP_TOOL_USE, CAP_VISION, CAP_REASONING, CAP_PROMPT_CACHING} <= set(spec.capabilities)
    assert spec.pricing is not None
    assert spec.pricing.input_per_1k == Decimal(inp)
    assert spec.pricing.output_per_1k == Decimal(out)
    assert spec.pricing.cache_read_discount_pct == Decimal(cache_pct)
    assert spec.provenance is not None


# ── Thinking / effort / sampling ───────────────────────────────────────────────


@pytest.mark.parametrize("model_name", NEW_MODELS)
@pytest.mark.parametrize("enable_thinking", [True, False])
def test_no_sampling_params_and_no_budget(model_name: str, enable_thinking: bool) -> None:
    params, _ = _complete(model_name, {"enable_thinking": enable_thinking, "temperature": 0.0, "reasoning_effort": "max"})
    for key in SAMPLING_KEYS:
        assert key not in params
        assert key not in (params.get("extra_body") or {})
    thinking = params.get("thinking") or {}
    assert thinking.get("type") not in {"enabled"}
    assert "budget_tokens" not in thinking


@pytest.mark.parametrize("model_name", ALWAYS_ON_MODELS)
@pytest.mark.parametrize("effort", [None, "low", "max"])
def test_always_on_models_never_send_a_thinking_off_shape(model_name: str, effort: Optional[str]) -> None:
    settings: Dict[str, Any] = {"enable_thinking": False}
    if effort:
        settings["reasoning_effort"] = effort
    params, _ = _complete(model_name, settings)
    assert "thinking" not in params
    if effort:
        assert params["output_config"] == {"effort": effort}
    else:
        assert "output_config" not in params


@pytest.mark.parametrize("effort,expected", [("low", "low"), ("high", "high"), ("xhigh", "high"), ("max", "high")])
def test_sonnet_5_5_thinking_off_is_between_tools_at_high_or_below(effort: str, expected: str) -> None:
    params, _ = _complete("claude-sonnet-5-5", {"enable_thinking": False, "reasoning_effort": effort})
    assert params["thinking"] == {"type": "between_tools"}
    assert params["output_config"] == {"effort": expected}


@pytest.mark.parametrize("effort,expected", [("low", "low"), ("medium", "medium"), ("xhigh", "high"), ("max", "high")])
def test_haiku_5_5_thinking_off_is_disabled_at_high_or_below(effort: str, expected: str) -> None:
    params, _ = _complete("claude-haiku-5-5", {"enable_thinking": False, "reasoning_effort": effort})
    assert params["thinking"] == {"type": "disabled"}
    assert params["output_config"] == {"effort": expected}


@pytest.mark.parametrize("model_name", NEW_MODELS)
def test_thinking_on_is_adaptive_and_keeps_requested_effort(model_name: str) -> None:
    params, _ = _complete(model_name, {"enable_thinking": True, "reasoning_effort": "xhigh"})
    assert params["thinking"]["type"] == "adaptive"
    assert params["output_config"] == {"effort": "xhigh"}


@pytest.mark.parametrize(
    "model_name,default",
    [
        ("claude-fable-5-1", "high"),
        ("claude-opus-5-5", "medium"),
        ("claude-sonnet-5-5", "high"),
        ("claude-haiku-5-5", "medium"),
    ],
)
def test_default_effort_matches_anthropic(model_name: str, default: str) -> None:
    params, _ = _complete(model_name, {"enable_thinking": True})
    assert params["output_config"]["effort"] == default


# ── Structured output / tool_choice ────────────────────────────────────────────


@pytest.mark.parametrize("model_name", NO_FORCED_TOOL_MODELS)
@pytest.mark.parametrize("enable_thinking", [True, False])
def test_structured_output_uses_output_config_format_not_forced_tool(model_name: str, enable_thinking: bool) -> None:
    params, resp = _complete(
        model_name,
        {"enable_thinking": enable_thinking},
        schema=SCHEMA,
        response=_text_response('{"label": "x"}'),
    )
    assert "tool_choice" not in params
    assert "tools" not in params
    fmt = params["output_config"]["format"]
    assert fmt["type"] == "json_schema"
    assert fmt["schema"]["additionalProperties"] is False  # passed through transform_schema
    assert resp.output_text == '{"label": "x"}'


@pytest.mark.parametrize("model_name", NO_FORCED_TOOL_MODELS)
def test_structured_output_format_survives_thinking_effort(model_name: str) -> None:
    params, _ = _complete(model_name, {"enable_thinking": True, "reasoning_effort": "low"}, schema=SCHEMA)
    assert params["output_config"]["effort"] == "low"
    assert params["output_config"]["format"]["type"] == "json_schema"


@pytest.mark.parametrize("model_name", NO_FORCED_TOOL_MODELS)
def test_stream_structured_output_never_forces_a_tool(model_name: str) -> None:
    params, events = _stream(model_name, {"enable_thinking": False}, schema=SCHEMA)
    assert "tool_choice" not in params
    assert params["output_config"]["format"]["type"] == "json_schema"
    for key in SAMPLING_KEYS:
        assert key not in params
        assert key not in (params.get("extra_body") or {})


@pytest.mark.parametrize("model_name", NO_FORCED_TOOL_MODELS)
def test_caller_tools_never_get_forced_tool_choice(model_name: str) -> None:
    params, _ = _complete(model_name, {"enable_thinking": False}, schema=SCHEMA, tools=True)
    assert "tool_choice" not in params
    assert "format" not in (params.get("output_config") or {})


def test_haiku_5_5_structured_output_keeps_forced_schema_tool() -> None:
    """Haiku 5.5 accepts forced tool_choice; it keeps the forced schema tool with thinking off."""
    params, _ = _complete("claude-haiku-5-5", {"enable_thinking": False, "reasoning_effort": "low"}, schema=SCHEMA)
    assert params["tool_choice"] == {"type": "tool", "name": "emit_structured_output"}
    assert params["thinking"] == {"type": "disabled"}
    assert params["output_config"] == {"effort": "low"}


# ── Refusals ──────────────────────────────────────────────────────────────────


def _refusal_response() -> Dict[str, Any]:
    return {
        "content": [
            {"type": "text", "text": "partial"},
            {"type": "tool_use", "id": "toolu_1", "name": "lookup", "input": {}},
        ],
        "stop_reason": "refusal",
        "stop_details": {"type": "refusal", "category": "cyber", "explanation": "declined"},
        "usage": {"input_tokens": 1, "output_tokens": 1},
    }


@pytest.mark.parametrize("model_name", NEW_MODELS)
def test_refusal_maps_to_safety_filter_and_drops_tool_calls(model_name: str) -> None:
    from motet.core.types import StopReason, ToolCallRequest

    _, resp = _complete(model_name, {"enable_thinking": False}, response=_refusal_response(), tools=True)
    assert resp.stop_reason == StopReason.SAFETY_FILTER
    assert not [item for item in resp.output_items if isinstance(item, ToolCallRequest)]
    assert resp.raw_provider_metadata["stop_details"]["category"] == "cyber"


@pytest.mark.parametrize("model_name", NEW_MODELS)
def test_stream_refusal_maps_to_safety_filter_and_drops_tool_calls(model_name: str) -> None:
    from motet.core.types import StopEvent, StopReason, ToolCallCompleteEvent

    _, events = _stream(model_name, {"enable_thinking": False}, response=_refusal_response(), tools=True)
    assert not [e for e in events if isinstance(e, ToolCallCompleteEvent)]
    stops = [e for e in events if isinstance(e, StopEvent)]
    assert stops and stops[-1].reason == StopReason.SAFETY_FILTER


# ── Beta headers ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize("model_name", NEW_MODELS)
@pytest.mark.parametrize("enable_thinking", [True, False])
def test_adaptive_models_never_send_the_interleaved_thinking_beta(model_name: str, enable_thinking: bool) -> None:
    _install_fake_anthropic(_text_response())
    prepared = _adapter()._prepare_call(_request(model_name, {"enable_thinking": enable_thinking}), operation="complete")
    assert "interleaved-thinking-2025-05-14" not in (prepared.beta_features or [])


def test_fixed_budget_models_keep_the_interleaved_thinking_beta() -> None:
    _install_fake_anthropic(_text_response())
    prepared = _adapter()._prepare_call(
        _request("claude-sonnet-4-5-20250929", {"enable_thinking": True}), operation="complete"
    )
    assert prepared.params["thinking"]["type"] == "enabled"
    assert "interleaved-thinking-2025-05-14" in (prepared.beta_features or [])
