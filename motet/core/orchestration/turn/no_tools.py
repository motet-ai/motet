"""
Motet - No-Tools Turn Reply

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-21

Description:
    One model call with an empty tool list. Used when the turn gate marks a
    greeting or acknowledgement, or when the caller forces ``no_tools``.
    Not a command and not a second executor — just the reply path next to
    ``run_agent``. After the model call, emits a chat ``usage`` frame with
    the token envelope and top-level ``cost_usd`` when priced.
    ``answer_messages_without_tools`` also reads the conversation's inbox
    when the reply is done: a message sent meanwhile is answered in the same
    turn, by another such reply or, after a greeting, by the agent loop.

Dependencies:
    - motet.core.commands.builtin.model.model_stream: the streamed model call
    - motet.core.types.Message: system brief plus the turn history
    - motet.core.reasoning.react.agent_data: shared model fallback constants
    - motet.core.reasoning.react.loop_results: same usage fold as the agentic loop

Usage:
    from motet.core.orchestration.turn.no_tools import answer_without_tools

    result = answer_without_tools(
        motet,
        messages=history,
        reason="trivial",
        provider=provider,
        model_name=model_name,
    )

Notes:
    - ``reason="trivial"`` is a greeting/ack from the turn gate. Unset reason
      is an explicit caller force (safety / tests).
    - Honors the turn's provider and model. A hardcoded fallback would
      silently switch vendors on local-model greetings.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from motet.core.commands.builtin.model import model_stream
from motet.core.commands.command_data_classes import ModelStreamData
from motet.core.conversations.transcript_storage import display_thinking_fields
from motet.core.reasoning.react.agent_data import (
    DEFAULT_MODEL_NAME,
    DEFAULT_MODEL_PROVIDER,
)
from motet.core.reasoning.react.loop_results import (
    accumulate_usage,
    emit_usage_event,
    empty_usage_accumulator,
    usage_token_envelope,
)
from motet.core.types import Message, OutputContract


def no_tools_system_prompt(reason: Optional[str]) -> str:
    """System brief for the no_tools path."""
    if reason == "trivial":
        return (
            "Reply briefly. Do not use tools. Do not start a plan or a "
            "longer explanation."
        )
    return "You are Motet's assistant. Reply without using any tools."


def answer_without_tools(
    motet: Any,
    *,
    messages: List[Any],
    reason: Optional[str] = None,
    provider: str = DEFAULT_MODEL_PROVIDER,
    model_name: str = DEFAULT_MODEL_NAME,
    output_contract: Optional[OutputContract] = None,
) -> Dict[str, Any]:
    """Stream one reply with no tools. Returns content, usage, and finish_reason."""
    result = motet.do(
        model_stream,
        data=ModelStreamData(
            messages=[
                Message(
                    role="system",
                    content=no_tools_system_prompt(reason),
                    metadata={"source": "no_tools", "cache_volatile": True},
                ),
                *messages,
            ],
            tools=[],
            stream_key=motet.stream_key,
            output_contract=output_contract,
            model_settings={
                "provider": provider,
                "model_name": model_name,
            },
        ),
    )

    accumulated_usage = empty_usage_accumulator()
    accumulate_usage(
        accumulated_usage,
        {
            "prompt_tokens": int(result.get("prompt_tokens") or 0),
            "completion_tokens": int(result.get("completion_tokens") or 0),
            "total_tokens": int(result.get("total_tokens") or 0),
            "cache_read_tokens": int(result.get("cache_read_tokens") or 0),
            "cache_creation_tokens": int(result.get("cache_creation_tokens") or 0),
            "reasoning_tokens": int(result.get("reasoning_tokens") or 0),
            "cost_usd": result.get("cost_usd"),
        },
    )
    if not accumulated_usage["total_tokens"]:
        accumulated_usage["total_tokens"] = (
            accumulated_usage["prompt_tokens"] + accumulated_usage["completion_tokens"]
        )
    usage_fields = emit_usage_event(
        motet, accumulated_usage, stream_key=motet.stream_key
    )
    payload: Dict[str, Any] = {
        "content": result.get("final_content", ""),
        "finish_reason": result.get("finish_reason", "stop"),
        "usage": usage_token_envelope(accumulated_usage),
    }
    if "cost_usd" in usage_fields:
        payload["cost_usd"] = usage_fields["cost_usd"]
    payload.update(display_thinking_fields(result.get("reasoning_content"), result.get("thinking_ms")))
    if isinstance(result.get("model_call"), dict):
        payload["model_calls"] = [result["model_call"]]
    return payload


def answer_messages_without_tools(
    motet: Any, inbox: Any, *, messages: List[Message], reason: Optional[str], **settings: Any,
) -> Tuple[Dict[str, Any], List[Message]]:
    """The reply, and the history to go on from when messages arrived while it was written.

    A turn the caller asked to run without tools answers those messages the same way, and returns no history.
    A trivial message's turn returns the history with them: they may need tools, so the loop answers them.
    """
    result = answer_without_tools(motet, messages=messages, reason=reason, **settings)
    while True:
        reply = Message(role="assistant", content=str(result.get("content") or ""))
        late = inbox.close(reply=reply)
        if not late:
            return result, []
        messages = [*messages, *([reply] if str(reply.content).strip() else []), *late]
        if reason == "trivial":
            return result, messages
        result = with_first_reply(answer_without_tools(motet, messages=messages, reason=reason, **settings), result)


def with_first_reply(result: Any, first: Dict[str, Any]) -> Any:
    """``result`` with the usage, cost, thinking and model calls of the reply that came before it in the turn."""
    if not isinstance(result, dict):
        return result
    total = empty_usage_accumulator()
    for part in (first, result):
        accumulate_usage(total, {**dict(part.get("usage") or {}), "cost_usd": part.get("cost_usd")})
    merged = {**result, "usage": usage_token_envelope(total)}
    if "cost_usd" in total:
        merged["cost_usd"] = total["cost_usd"]
    thinking = "\n\n".join(str(p["thinking_text"]) for p in (first, result) if p.get("thinking_text"))
    if thinking:
        merged["thinking_text"] = thinking
        merged["thinking_ms"] = sum(int(p.get("thinking_ms") or 0) for p in (first, result))
    calls = [*(first.get("model_calls") or []), *(result.get("model_calls") or [])]
    if calls:
        merged["model_calls"] = calls
    return merged
