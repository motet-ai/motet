"""
Motet - DeepSeek Responses Adapter

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-24

Description:
    DeepSeek V4 adapter for ``POST /responses`` at ``https://api.deepseek.com``.
    Subclasses ``OpenAIResponsesAdapter`` and applies DeepSeek's Responses subset:

    - Credentials: ``deepseek_api_key`` → ``api_key``, default base URL
      ``https://api.deepseek.com``.
    - Stateless only: drop ``store``, ``include``, ``previous_response_id``,
      ``prompt_cache_key``. Context cache is automatic on the host.
    - ``reasoning.effort`` only: ``low`` | ``high`` | ``max`` with thinking on,
      ``none`` with it off (the host thinks when the field is absent). A
      request with built-in search gets ``low`` instead: without thinking,
      Flash refuses search beside function tools and V4 Pro returns no sources.
      The host has no summaries; its raw reasoning text is returned as thinking,
      only when thinking is on.
    - Unified ``web_search`` / ``deepseek.web_search`` goes as
      ``{"type": "deepseek_web_search"}`` to ``deepseek-flash``, which ignores
      ``web_search``, and as ``{"type": "web_search"}`` to ``deepseek-v4-pro``,
      which refuses the other. Function tools can share that request.
    - Other OpenAI builtins (file_search, code_interpreter, …) are ignored.

Dependencies:
    - motet.core.models.adapters.providers.openai_responses: OpenAIResponsesAdapter
    - motet.core.models.adapters.providers.deepseek_chat_completions: credential
      and reasoning-effort helpers

Usage:
    adapter = DeepSeekResponsesAdapter(
        provider="deepseek",
        adapter_name="responses",
        credentials={"deepseek_api_key": "...", "base_url": "https://api.deepseek.com"},
    )
    resp = adapter.complete(LLMRequest(messages=[...], tools=[...]))

Notes:
    - Config key deepseek_api_key / MOTET_DEEPSEEK_API_KEY; vault key
      "deepseek".
    - Prefer ModelSpec.base_url when set via _normalize_adapter_credentials.
    - Native search and Motet function tools are sent on the same Responses
      ``tools`` list. ``developer`` input roles are folded into ``instructions``
      (system) by the parent formatter.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Iterator

from ....types import LLMRequest, LLMResponse, LLMStreamEvent, ThinkingEvent
from ..base import CapabilityDescriptor
from .deepseek_chat_completions import (
    DEFAULT_DEEPSEEK_BASE_URL,
    _normalize_deepseek_credentials,
    _resolve_reasoning_effort,
)
from .openai_responses import OpenAIResponsesAdapter

_DEEPSEEK_UNSUPPORTED_PARAMS = frozenset(
    {
        "store",
        "include",
        "prompt_cache_key",
        "previous_response_id",
        "conversation",
    }
)


@dataclass
class DeepSeekResponsesAdapter(OpenAIResponsesAdapter):
    """Responses API adapter for DeepSeek V4 (stateless + builtin web_search)."""

    def __post_init__(self) -> None:
        self.credentials = _normalize_deepseek_credentials(self.credentials)

    def capabilities(self, *, model: str) -> CapabilityDescriptor:
        return super().capabilities(model=model).model_copy(
            update={
                "supports_stateful_sessions": False,
                "supports_image_generation": False,
                "provider_metadata": {"adapter": "deepseek_responses"},
            }
        )

    def complete(self, request: LLMRequest) -> LLMResponse:
        response = super().complete(request)
        if not (request.model_settings or {}).get("enable_thinking"):
            # A search call reasons even with thinking off; the caller did not ask for it.
            response.reasoning_content = None
        return response

    def stream(self, request: LLMRequest) -> Iterator[LLMStreamEvent]:
        thinking = bool((request.model_settings or {}).get("enable_thinking"))
        for event in super().stream(request):
            if thinking or not isinstance(event, ThinkingEvent):
                yield event

    def _finalize_responses_params(
        self,
        params: Dict[str, Any],
        request: LLMRequest,
    ) -> Dict[str, Any]:
        settings = request.model_settings or {}
        # DeepSeek thinks unless told not to, so thinking off is sent as ``none``.
        # Built-in search only works while the model thinks.
        searching = any(tool.get("type") == "web_search" for tool in params.get("tools") or [])
        if settings.get("enable_thinking"):
            effort = _resolve_reasoning_effort(settings)
        else:
            effort = "low" if searching else "none"
        params["reasoning"] = {"effort": effort}

        for key in _DEEPSEEK_UNSUPPORTED_PARAMS:
            params.pop(key, None)
        if params.get("tools") and str(params.get("model") or "").startswith("deepseek-flash"):
            params["tools"] = [
                {"type": "deepseek_web_search"} if tool.get("type") == "web_search" else tool
                for tool in params["tools"]
            ]
        return params


__all__ = [
    "DeepSeekResponsesAdapter",
    "DEFAULT_DEEPSEEK_BASE_URL",
]
