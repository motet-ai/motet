"""
Motet - Conversation Analysis Classifier Body

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-12

Description:
    The body every conversation-analysis dimension shares (tone, intent,
    complexity, context, user profile): build the system and user messages,
    call ``core.model_inference`` with the dimension's result schema as the
    output contract, strip a Markdown code fence, parse the JSON, and fall
    back to the dimension's heuristics when the call, the parse or the
    prompt fails. Also the one formatter of the conversation history block
    the dimension prompts end with.

Dependencies:
    - motet.core.commands.builtin.model: model_inference and its data class
    - motet.core.types: Message and OutputContract
    - structlog: the dimension's own ``{name}_started`` / ``_success`` /
      ``_model_failed`` / ``_failed`` events

Usage:
    from motet.core.commands.builtin.conversation_analysis.classifier import (
        history_block, run_classifier,
    )

    return run_classifier(
        "tone_analysis", data,
        system="You are an expert at analyzing emotional tone ...",
        build_prompt=lambda: _build_tone_prompt(data.user_text, data.conversation_context),
        result_model=ToneAnalysisResult,
        max_tokens=300,
        fallback=lambda: _create_tone_fallback(data.user_text),
        success_fields=lambda r: {"emotion": r.get("emotion"), "urgency": r.get("urgency")},
    )

Notes:
    - Provider and model stay unset unless the request pins
      ``analysis_provider`` / ``analysis_model``, so ``model_inference``
      uses the operator's configured stack model.
    - Settings are temperature 0.1, the dimension's ``max_tokens`` and no
      provider built-in tools.
    - The history block is the last 10 messages, ``User:`` or
      ``Assistant:`` each.
"""

from __future__ import annotations

import json
from typing import Any, Callable, Dict, Optional, Sequence, Type

import structlog
from pydantic import BaseModel

from motet.core.commands.decorator import get_motet_context
from motet.core.commands.builtin.model import model_inference, ModelInferenceData
from motet.core.types import Message, OutputContract

logger = structlog.get_logger(__name__)

HISTORY_MESSAGES = 10


def history_block(conversation_context: Optional[Sequence[Any]]) -> str:
    """``\\n\\nConversation History:\\n...`` over the last 10 messages, or ``""`` with none."""
    if not conversation_context:
        return ""
    lines = [
        f"{'User' if msg.role == 'user' else 'Assistant'}: {msg.content}"
        for msg in conversation_context[-HISTORY_MESSAGES:]
    ]
    return "\n\nConversation History:\n" + "\n".join(lines) if lines else ""


def strip_json_fence(text: str) -> str:
    """The JSON inside a Markdown code fence (```json or ```), else the text stripped."""
    body = (text or "").strip()
    for opener in ("```json", "```"):
        if body.startswith(opener):
            body = body[len(opener):]
            if body.endswith("```"):
                body = body[:-3]
            return body.strip()
    return body


def run_classifier(
    name: str,
    data: Any,
    *,
    system: str,
    build_prompt: Callable[[], str],
    result_model: Type[BaseModel],
    max_tokens: int,
    fallback: Callable[[], Dict[str, Any]],
    success_fields: Callable[[Dict[str, Any]], Dict[str, Any]],
) -> Dict[str, Any]:
    """Classify one turn with the model, or with ``fallback``'s heuristics when that fails.

    Args:
        name: The command name, the prefix of its log events
        data: The dimension's request (``user_text``, ``conversation_context``,
            ``analysis_provider``, ``analysis_model``)
        system: The system message
        build_prompt: Builds the user message
        result_model: The answer's schema, sent as the output contract
        max_tokens: The answer's token cap
        fallback: The heuristic answer
        success_fields: What the success log names from the answer
    """
    motet = get_motet_context()
    logger.info(f"{name}_started", text_length=len(data.user_text))
    try:
        messages = [Message(role="system", content=system), Message(role="user", content=build_prompt())]
        model_settings: Dict[str, Any] = {
            "temperature": 0.1,
            "max_tokens": max_tokens,
            # Analysis classifiers do not need provider-native built-in tools.
            "enable_tools": False,
        }
        if data.analysis_provider:
            model_settings["provider"] = data.analysis_provider
        if data.analysis_model:
            model_settings["model_name"] = data.analysis_model
        try:
            response = motet.do(
                model_inference,
                data=ModelInferenceData(
                    messages=messages,
                    model_settings=model_settings,
                    # Adapters that can constrain output will (schema on OpenAI/Gemini,
                    # GBNF locally, forced tool on Anthropic); others rely on the prompt
                    # and the fallback.
                    output_contract=OutputContract(format="json", json_schema=result_model.model_json_schema()),
                ),
            )
            answer = json.loads(strip_json_fence(response.get("content", "")))
            logger.info(f"{name}_success", **success_fields(answer))
            return answer
        except Exception as e:
            logger.warning(f"{name}_model_failed", error=str(e))
            return fallback()
    except Exception as e:
        logger.error(f"{name}_failed", error=str(e), exc_info=True)
        return fallback()
