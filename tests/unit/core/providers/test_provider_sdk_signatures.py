"""
Motet - OpenAI-Compatible and Gemini Adapters vs Installed SDK Signature Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-12

Description:
    Builds the request for every registered model of every provider that rides the
    ``openai`` or ``google-genai`` SDK (openai, xai, meta, deepseek, moonshot, gemini)
    through each adapter it supports, and binds the call arguments to the installed
    SDK's real method signatures: ``AsyncResponses.create``,
    ``AsyncCompletions.create`` (chat) and ``AsyncModels.generate_content`` /
    ``generate_content_stream``. Gemini's ``GenerateContentConfig`` is built by the
    real ``google.genai.types`` (it forbids unknown fields), so a dropped config field
    fails too. An SDK upgrade that removes an argument an adapter still passes fails
    here with the ``TypeError`` the worker would raise.

    The Anthropic adapter has its own test (``test_anthropic_sdk_signature.py``).

Dependencies:
    - pytest
    - openai, google-genai: the installed SDKs whose signatures are the contract (skipped when absent)
    - motet.core.models.adapters: adapter registry and provider modules under test
    - motet.core.models.specs: MODEL_REGISTRY, the model list

Usage:
    pytest tests/unit/core/providers/test_provider_sdk_signatures.py

Notes:
    - No network calls: each provider module's client factory is replaced by a recorder
      that binds the kwargs with ``inspect.signature`` and returns an empty result (an
      empty dict, or a stream that ends at once). Whatever the adapter makes of that is
      ignored; only the recorded binding counts.
    - The Docker test-runner image has no provider SDKs, so these tests skip there; CI
      (``uv sync``) and the weekly ``deps-upgrade`` PR run them against the locked SDKs.
"""

from __future__ import annotations

import importlib
import inspect
from typing import Any, Callable, Dict, List, Optional, Tuple

import pytest

PROVIDERS = ("openai", "xai", "meta", "deepseek", "moonshot", "gemini")
CREDENTIALS = {"api_key": "test-key", "base_url": "https://example.invalid/v1"}
SCHEMA = {"type": "object", "properties": {"label": {"type": "string"}}, "required": ["label"]}


Recorded = Tuple[str, Optional[str]]


class _EmptyAsyncStream:
    """An SDK stream that ends at once."""

    def __aiter__(self) -> "_EmptyAsyncStream":
        return self

    async def __anext__(self) -> Any:
        raise StopAsyncIteration


class _BoundMethod:
    """Binds kwargs to the real SDK method, records the outcome, returns a stub result."""

    def __init__(self, real: Callable[..., Any], label: str, calls: List[Recorded], result: Callable[[Dict[str, Any]], Any]):
        self._real = real
        self._label = label
        self._calls = calls
        self._result = result

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        try:
            inspect.signature(self._real).bind(None, *args, **kwargs)
            self._calls.append((self._label, None))
        except TypeError as exc:
            self._calls.append((self._label, str(exc)))
        return self._result(kwargs)


def _openai_result(params: Dict[str, Any]) -> Any:
    return _EmptyAsyncStream() if params.get("stream") else {}


def _gemini_result(_params: Dict[str, Any]) -> Any:
    return {}


class _Namespace:
    pass


def _openai_client(sdk_methods: Dict[str, Callable[..., Any]], calls: List[Recorded]) -> Any:
    client = _Namespace()
    client.responses = _Namespace()
    client.responses.create = _BoundMethod(sdk_methods["responses.create"], "responses.create", calls, _openai_result)
    client.chat = _Namespace()
    client.chat.completions = _Namespace()
    client.chat.completions.create = _BoundMethod(
        sdk_methods["chat.completions.create"], "chat.completions.create", calls, _openai_result
    )
    return client


def _gemini_client(sdk_methods: Dict[str, Callable[..., Any]], calls: List[Recorded]) -> Any:
    client = _Namespace()
    client.aio = _Namespace()
    client.aio.models = _Namespace()
    client.aio.models.generate_content = _BoundMethod(
        sdk_methods["generate_content"], "generate_content", calls, _gemini_result
    )
    client.aio.models.generate_content_stream = _BoundMethod(
        sdk_methods["generate_content_stream"], "generate_content_stream", calls, lambda _p: _EmptyAsyncStream()
    )
    return client


@pytest.fixture
def sdk_methods() -> Dict[str, Callable[..., Any]]:
    try:
        responses = importlib.import_module("openai.resources.responses")
        chat = importlib.import_module("openai.resources.chat.completions")
        models = importlib.import_module("google.genai.models")
    except ImportError:
        pytest.skip("openai / google-genai SDK not installed (Docker test-runner image)")
    return {
        "responses.create": responses.AsyncResponses.create,
        "chat.completions.create": chat.AsyncCompletions.create,
        "generate_content": models.AsyncModels.generate_content,
        "generate_content_stream": models.AsyncModels.generate_content_stream,
    }


def _cases() -> List[Tuple[str, str, str]]:
    from motet.core.models.specs import MODEL_REGISTRY

    out = []
    for provider in PROVIDERS:
        for key, spec in sorted(MODEL_REGISTRY.get(provider, {}).items()):
            for adapter_name in spec.supported_adapters or [spec.default_adapter]:
                if adapter_name:
                    out.append((provider, adapter_name, spec.name))
    return sorted(set(out))


SCENARIOS: Dict[str, Tuple[Dict[str, Any], Optional[Dict[str, Any]]]] = {
    "defaults": ({}, None),
    "sampling": ({"temperature": 0.3, "top_p": 0.9, "stop": ["END"]}, None),
    "reasoning": ({"enable_thinking": True, "reasoning_effort": "high"}, None),
    "structured_output": ({}, SCHEMA),
}


def _patch_client_factories(
    monkeypatch: pytest.MonkeyPatch, sdk_methods: Dict[str, Callable[..., Any]], calls: List[Recorded]
) -> None:
    from motet.core.models.adapters import providers

    for module_name in (
        "openai_responses",
        "openai_chat_completions",
        "moonshot_chat_completions",
        "deepseek_chat_completions",
        "deepseek_responses",
        "xai_responses",
        "meta_responses",
        "gemini_generate_content",
    ):
        module = importlib.import_module(f"{providers.__name__}.{module_name}")
        if hasattr(module, "build_async_openai"):
            monkeypatch.setattr(module, "build_async_openai", lambda **_kw: _openai_client(sdk_methods, calls))
        if hasattr(module, "build_gemini_client"):
            monkeypatch.setattr(module, "build_gemini_client", lambda **_kw: _gemini_client(sdk_methods, calls))


@pytest.mark.parametrize("scenario", sorted(SCENARIOS))
@pytest.mark.parametrize("provider,adapter_name,model_name", _cases())
def test_request_binds_to_installed_sdk_signature(
    sdk_methods: Dict[str, Callable[..., Any]],
    monkeypatch: pytest.MonkeyPatch,
    provider: str,
    adapter_name: str,
    model_name: str,
    scenario: str,
) -> None:
    """
    Goal: every argument the adapter passes exists on the installed SDK method
    Boundary: request construction + SDK signature binding; no network, no parsing
    Success Criteria: complete() and stream() each reach the SDK with bindable kwargs
    """
    from motet.core.models.adapters import adapter_registry
    from motet.core.types import LLMRequest, Message, OutputContract

    calls: List[Recorded] = []
    _patch_client_factories(monkeypatch, sdk_methods, calls)
    settings, schema = SCENARIOS[scenario]
    adapter = adapter_registry.build(provider, adapter_name, credentials=dict(CREDENTIALS))

    def request() -> LLMRequest:
        return LLMRequest(
            messages=[Message(role="user", content="hi")],
            model_settings={"model_name": model_name, "max_tokens": 64, **settings},
            output_contract=OutputContract(format="json", json_schema=schema) if schema else None,
        )

    # Stub results are empty, so parsing may fail after the call; only the binding counts.
    for run in (lambda: adapter.complete(request()), lambda: list(adapter.stream(request()))):
        try:
            run()
        except Exception:
            pass

    assert len(calls) >= 2, f"expected complete() and stream() to reach the SDK, got {calls}"
    errors = [f"{label}: {err}" for label, err in calls if err]
    assert not errors, errors
