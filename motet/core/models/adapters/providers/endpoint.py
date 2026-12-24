"""
Motet - Model Endpoint Adapters

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-23

Description:
    The adapters for a model endpoint: a server or gateway that answers
    OpenAI's protocols. They send what such servers take in common and leave
    out what only OpenAI does.

Dependencies:
    - openai_chat_completions / openai_responses: the two protocols
    - motet.core.types: reasoning effort

Usage:
    Built by ``adapter_registry`` for a provider the catalog does not name,
    with the endpoint's credentials.

Notes:
    - The output limit is ``max_tokens`` (Chat Completions) and the
      temperature is sent only when the request sets one.
    - ``reasoning_effort`` (low, medium or high) is sent only when the turn
      asks for thinking and the model declares it.
    - Thinking text is read from ``reasoning_content`` or ``reasoning``
      (Chat Completions), and from reasoning summary or reasoning text
      (Responses).
    - Responses asks the server to store nothing and asks for no encrypted
      reasoning.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Optional

from motet.core.types import LLMRequest, normalize_reasoning_effort

from ...registry import get_model_spec
from ...specs import CAP_REASONING
from .openai_chat_completions import OpenAIChatCompletionsAdapter
from .openai_responses import OpenAIResponsesAdapter

_EFFORTS = frozenset({"low", "medium", "high"})


def _effort(settings: Dict[str, Any], provider: str, model_name: str) -> Optional[str]:
    if not settings.get("enable_thinking"):
        return None
    spec = get_model_spec(provider, model_name)
    if spec is None or CAP_REASONING not in spec.capabilities:
        return None
    return normalize_reasoning_effort(settings.get("reasoning_effort"), default="medium", supported=_EFFORTS)


@dataclass
class EndpointChatCompletionsAdapter(OpenAIChatCompletionsAdapter):
    """Chat Completions against a model endpoint."""

    def _sampling_params(self, settings: Dict[str, Any], model_name: str) -> Dict[str, Any]:
        from ...output_limits import resolve_max_output_tokens

        params: Dict[str, Any] = {}
        max_tokens = resolve_max_output_tokens(settings, provider=self.provider, model_name=model_name, fallback=None)
        if max_tokens is not None:
            params["max_tokens"] = max_tokens
        if settings.get("temperature") is not None:
            params["temperature"] = settings["temperature"]
        effort = _effort(settings, self.provider, model_name)
        if effort:
            params["reasoning_effort"] = effort
        return params

    def _thinking_text(self, carrier: Any) -> Optional[str]:
        for field in ("reasoning_content", "reasoning"):
            text = getattr(carrier, field, None)
            if isinstance(text, str) and text:
                return text
        return None


@dataclass
class EndpointResponsesAdapter(OpenAIResponsesAdapter):
    """Responses against a model endpoint."""

    def _reasoning_params(self, settings: Dict[str, Any], model_name: str) -> Optional[Dict[str, Any]]:
        effort = _effort(settings, self.provider, model_name)
        return {"effort": effort, "summary": "auto"} if effort else None

    def _supports_temperature(self, model_name: str) -> bool:
        return True

    def _finalize_responses_params(self, params: Dict[str, Any], request: LLMRequest) -> Dict[str, Any]:
        params["store"] = False
        params["input"] = _strict_input(params.get("input"))
        return params


def _strict_input(items: Any) -> Any:
    """Input items as a strict Responses server reads them.

    llama.cpp's server, and a gateway in front of it, refuse a message with no
    ``type`` and a reasoning item with no ``content`` array. A reasoning item
    rebuilt from a summary (no encrypted content) is left out: only OpenAI
    reads it, and a turn's own encrypted items are replayed as they came.
    """
    if not isinstance(items, list):
        return items
    strict = []
    for item in items:
        if isinstance(item, dict):
            if item.get("type") == "reasoning" and not item.get("encrypted_content"):
                continue
            if "type" not in item and "role" in item:
                item = {"type": "message", **item}
        strict.append(item)
    return strict


__all__ = ["EndpointChatCompletionsAdapter", "EndpointResponsesAdapter"]
