"""
Motet - Anthropic Adapter vs Installed SDK Signature Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-23

Description:
    Builds the Anthropic Messages request for every registered Claude model in
    ``MODEL_REGISTRY`` and binds the call arguments to the installed ``anthropic``
    SDK's real ``AsyncMessages.create`` / ``.stream`` signatures (and the beta
    ``messages`` pair for the cache-diagnostics path). An SDK upgrade that drops a
    typed argument the adapter still passes fails here with the same ``TypeError``
    the worker would raise, before the request ever reaches Anthropic.

    Covers, per model: thinking off with an explicit temperature, thinking on,
    structured output, and cache diagnostics (beta messages), through both
    ``complete()`` and ``stream()``. Also checks the sampling rule: ``temperature``
    rides in ``extra_body`` only for models that accept it and only with thinking off.

Dependencies:
    - pytest
    - anthropic: the installed SDK whose signatures are the contract (skipped when absent)
    - motet.core.models.adapters.providers.anthropic_messages: implementation under test
    - motet.core.models.specs: MODEL_REGISTRY, the model list

Usage:
    pytest tests/unit/core/providers/test_anthropic_sdk_signature.py

Notes:
    - No network calls: the adapter's client factory is replaced by a recorder whose
      methods bind kwargs to the real SDK methods with ``inspect.signature``.
    - Other unit tests leave a stub ``anthropic`` module in ``sys.modules``; the fixture
      swaps the real package in for the test and restores whatever was there.
    - The Docker test-runner image has no provider SDKs, so the test skips there; CI
      (``uv sync``) and the weekly ``deps-upgrade`` PR run it against the locked SDK.
"""

from __future__ import annotations

import importlib
import inspect
import sys
from typing import Any, Callable, Dict, List, Optional, Tuple

import pytest

SAMPLING_KEYS = ("temperature", "top_p", "top_k")
SCHEMA = {
    "type": "object",
    "properties": {"label": {"type": "string"}},
    "required": ["label"],
}


def _registered_claude_models() -> List[str]:
    from motet.core.models.specs import MODEL_REGISTRY

    names = set()
    for key, spec in MODEL_REGISTRY.get("anthropic", {}).items():
        names.add(key)
        names.add(spec.name)
    return sorted(names)


@pytest.fixture
def real_anthropic(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Import the real ``anthropic`` package even when a test stub occupies sys.modules."""
    for name in [n for n in sys.modules if n == "anthropic" or n.startswith("anthropic.")]:
        if getattr(sys.modules[name], "__file__", None) is None:
            monkeypatch.delitem(sys.modules, name)
    try:
        sdk = importlib.import_module("anthropic")
        importlib.import_module("anthropic.resources.messages")
        importlib.import_module("anthropic.resources.beta.messages")
    except ImportError:
        pytest.skip("anthropic SDK not installed (Docker test-runner image)")
    monkeypatch.setitem(sys.modules, "anthropic", sdk)
    return sdk


def _response() -> Dict[str, Any]:
    return {
        "content": [{"type": "text", "text": "ok"}],
        "stop_reason": "end_turn",
        "usage": {"input_tokens": 1, "output_tokens": 1},
    }


class _FakeStream:
    def __enter__(self) -> "_FakeStream":
        return self

    def __exit__(self, *_exc: Any) -> None:
        return None

    def __iter__(self):
        return iter(())


    def get_final_message(self) -> Dict[str, Any]:
        return _response()


class _SignatureCheckedMessages:
    """Records each call after binding its kwargs to the real SDK method."""

    def __init__(self, sdk_cls: type, calls: List[Tuple[str, Dict[str, Any]]], label: str):
        self._sdk_cls = sdk_cls
        self._calls = calls
        self._label = label

    def _bind(self, method: str, params: Dict[str, Any]) -> None:
        real: Callable[..., Any] = getattr(self._sdk_cls, method)
        # Raises TypeError("got an unexpected keyword argument ...") exactly as the SDK would.
        inspect.signature(real).bind(None, **params)
        self._calls.append((f"{self._label}.{method}", params))

    def create(self, **params: Any) -> Dict[str, Any]:
        self._bind("create", params)
        return _response()

    def stream(self, **params: Any) -> _FakeStream:
        self._bind("stream", params)
        return _FakeStream()


class _Beta:
    def __init__(self, messages: _SignatureCheckedMessages):
        self.messages = messages


class _RecordingClient:
    def __init__(self, sdk: Any, calls: List[Tuple[str, Dict[str, Any]]]):
        self.messages = _SignatureCheckedMessages(sdk.resources.messages.AsyncMessages, calls, "messages")
        self.beta = _Beta(_SignatureCheckedMessages(sdk.resources.beta.messages.AsyncMessages, calls, "beta.messages"))


def _run(
    sdk: Any,
    monkeypatch: pytest.MonkeyPatch,
    model_name: str,
    settings: Dict[str, Any],
    *,
    schema: Optional[Dict[str, Any]] = None,
) -> List[Tuple[str, Dict[str, Any]]]:
    from motet.core.models.adapters.providers import anthropic_messages
    from motet.core.types import LLMRequest, Message, OutputContract

    calls: List[Tuple[str, Dict[str, Any]]] = []
    monkeypatch.setattr(anthropic_messages, "build_async_anthropic", lambda **_kw: _RecordingClient(sdk, calls))
    adapter = anthropic_messages.AnthropicMessagesAdapter(
        provider="anthropic", adapter_name="messages", credentials={"anthropic_api_key": "test-key"}
    )

    def request() -> LLMRequest:
        return LLMRequest(
            messages=[Message(role="user", content="hi")],
            model_settings={"model_name": model_name, "max_tokens": 2048, **settings},
            output_contract=OutputContract(format="json", json_schema=schema) if schema else None,
        )

    adapter.complete(request())
    list(adapter.stream(request()))
    return calls


SCENARIOS: Dict[str, Tuple[Dict[str, Any], Optional[Dict[str, Any]]]] = {
    "thinking_off_with_temperature": ({"enable_thinking": False, "temperature": 0.3}, None),
    "thinking_on": ({"enable_thinking": True, "temperature": 0.3, "reasoning_effort": "high"}, None),
    "structured_output": ({"enable_thinking": False}, SCHEMA),
    "cache_diagnostics_beta": ({"anthropic_cache_diagnostics": True, "temperature": 0.3}, None),
}


@pytest.mark.parametrize("scenario", sorted(SCENARIOS))
@pytest.mark.parametrize("model_name", _registered_claude_models())
def test_request_binds_to_installed_sdk_signature(
    real_anthropic: Any, monkeypatch: pytest.MonkeyPatch, model_name: str, scenario: str
) -> None:
    """
    Goal: every argument the adapter passes exists on the installed SDK method
    Boundary: request construction + SDK signature binding; no network
    Success Criteria: complete() and stream() each make one bound call; no TypeError
    """
    settings, schema = SCENARIOS[scenario]
    calls = _run(real_anthropic, monkeypatch, model_name, settings, schema=schema)

    from motet.core.models.adapters.providers.anthropic_messages import _parse_claude_model

    binds_thinking = scenario == "thinking_on" and _parse_claude_model(model_name).rejects_changed_thinking_prefix
    expected_prefix = "beta.messages" if scenario == "cache_diagnostics_beta" or binds_thinking else "messages"
    assert [name for name, _ in calls] == [f"{expected_prefix}.create", f"{expected_prefix}.stream"]
    for _, params in calls:
        if binds_thinking:
            assert params["thinking"]["block_binding"] == {"prefix_mismatch_behavior": "drop_block"}
            assert "thinking-binding-controls-2026-08-01" in params["betas"]
        for key in SAMPLING_KEYS:
            assert key not in params, f"{key} must travel in extra_body, not as a typed argument"


@pytest.mark.parametrize("model_name", _registered_claude_models())
def test_temperature_rides_extra_body_only_where_accepted(
    real_anthropic: Any, monkeypatch: pytest.MonkeyPatch, model_name: str
) -> None:
    """
    Goal: temperature reaches the API for models that take it, never for ones that 400
    Boundary: thinking off and thinking on, complete() and stream()
    Success Criteria: extra_body.temperature present iff the model accepts it and thinking is off
    """
    from motet.core.models.adapters.providers.anthropic_messages import _anthropic_model_supports_temperature

    accepts = _anthropic_model_supports_temperature(model_name)

    for _, params in _run(real_anthropic, monkeypatch, model_name, {"enable_thinking": False, "temperature": 0.3}):
        extra = params.get("extra_body") or {}
        if accepts:
            assert extra == {"temperature": 0.3}
        else:
            assert "extra_body" not in params

    for _, params in _run(real_anthropic, monkeypatch, model_name, {"enable_thinking": True, "temperature": 0.3}):
        assert "extra_body" not in params


@pytest.mark.parametrize(
    "model_name",
    [
        "claude-haiku-4-5-20251001",
        "claude-opus-4-5-20251101",
    ],
)
def test_pre_adaptive_models_accept_temperature(model_name: str) -> None:
    """The G126 models stay on the accepting side of the rule (the API still takes it)."""
    from motet.core.models.adapters.providers.anthropic_messages import _anthropic_model_supports_temperature

    assert _anthropic_model_supports_temperature(model_name) is True
