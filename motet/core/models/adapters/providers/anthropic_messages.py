"""
Motet - Anthropic Messages Adapter

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-23

Description:
    Anthropic provider adapter that targets the Anthropic **Messages API** and translates
    between Anthropic wire formats and Motet canonical protocol types.
    Builds the per-model request shape for the Claude 5 line: thinking-off shapes for
    think-by-default models, always-on thinking for Fable / Mythos / Opus 5.5+, effort
    defaults and ceilings, and structured output without forced ``tool_choice`` where
    a model rejects it.

    ``enable_prompt_caching`` is capability-gated (CAP_PROMPT_CACHING). When enabled, it
    places four ``cache_control`` points (Anthropic's limit), all five-minute: the stable
    system prompt, the last tool schema, the end of the history carried from earlier turns
    (the message before the turn's user message) and the newest message. Per-turn system
    text (pending action, memory recall, hook output: ``cache_volatile`` in message
    metadata) is rendered at the start of the turn's user message, ahead of the person's words,
    which are then marked ``<user_message>``. It comes after the history, so neither it nor its
    changes reach the cached prefix; without caching it follows the stable system text in
    ``system``.
    ``anthropic_cache_diagnostics`` (optional ``anthropic_previous_message_id``) opts into
    Anthropic cache diagnostics so a miss returns ``cache_miss_reason``.

    This adapter is translation-only:
    - Renders canonical `Message` history (including tool transcript messages) into Anthropic Messages input.
    - Converts Anthropic output blocks (`text`, `tool_use`, `server_tool_use`,
      `web_search_tool_result`) into canonical `LLMResponse` output items and
      `Citation` URLs for native web search.
    - Emits best-effort canonical streaming events via the Anthropic SDK stream helper.
    - Supports Anthropic's native web search via `server_tool_use` blocks.

Dependencies:
    - anthropic: official AsyncAnthropic client; await_sdk bridges to sync adapter methods
    - motet.core.models.adapters.async_sdk: await official async SDK calls on the Taskiq loop
    - motet.core.types: canonical protocol models (LLMRequest/LLMResponse, tool calls, usage, stop reasons)
    - motet.core.models.specs: model capability constants + registry lookup

Usage:
    from motet.core.models.adapters.providers.anthropic_messages import AnthropicMessagesAdapter
    from motet.core.types import LLMRequest, Message

    adapter = AnthropicMessagesAdapter(provider="anthropic", adapter_name="messages", credentials={"anthropic_api_key": "..."})
    resp = adapter.complete(LLMRequest(messages=[Message(role="user", content="hi")], model_settings={"model_name": "claude-3-5-sonnet-latest"}))

Notes:
    - `stream` walks the SDK's events once: text deltas, thinking deltas when
      thinking is on, and each local tool call's progress while the model
      writes it (a `ToolCallDeltaEvent` with the canonical name when the
      `tool_use` block starts, then one per `input_json_delta` fragment).
      Completed calls still come from the final message.
    - Canonical `role="tool"` messages are translated to Anthropic `tool_result` content blocks inside `role="user"`.
    - Assistant `Message.tool_calls` may be OpenAI-shaped or standardized (tool_name/parameters); we translate both into `tool_use` blocks.
    - Multimodal/image parts are rendered when RequestContext.enable_multimodal is true.
    - Web search: Maps `web_search` tool to Anthropic's `web_search_20250305` server tool.
      `server_tool_use` blocks are marked with `kind="provider"`. URLs come from
      text-block ``web_search_result_location`` citations and
      ``web_search_tool_result`` items so ``core.web_search`` can keep path=llm.
    - Thinking replay: thinking text is surfaced as `reasoning_content` and
      verbatim signed `thinking`/`redacted_thinking` blocks are captured into `reasoning_blocks`
      (complete + stream). When thinking is enabled on a request, persisted blocks are replayed
      ahead of the assistant turn's text/tool_use blocks for chain-of-thought continuity.
    - Thinking off: Opus 5, Sonnet 5+ and Haiku 5+ think by default, so when Motet
      `enable_thinking` is false the adapter sends `thinking.type=disabled`, or
      `thinking.type=between_tools` on Sonnet 5.5 (which rejects `disabled`). Opus 5,
      Haiku 5.5 and Sonnet 5.5 reject those shapes above `high` effort, so effort is
      clamped there (Sonnet 5 accepts disabled at `max`). Fable, Mythos, Opus 5.5+ and
      Sonnet 5.6+ cannot turn thinking off: `thinking` is omitted and only an explicit
      `reasoning_effort` is sent.
    - Effort default when the caller sets none: Anthropic's own default — `medium` on
      Opus 5.5+, Sonnet 5.6+ and Haiku 5.5+, `high` on the other adaptive-thinking families, `medium`
      on fixed-budget models.
    - Preserved thinking: on Opus and Sonnet 5.6+, Fable 5.2+ and Mythos 5.1+, a request
      with thinking on sends `thinking.block_binding.prefix_mismatch_behavior=drop_block`
      (beta `thinking-binding-controls-2026-08-01`), so replayed thinking that no longer
      matches the history is dropped rather than refused.
    - Schema failures: `stop_reason: schema_enforcement_failed` maps to `StopReason.ERROR`
      and its tool calls are dropped.
    - Sampling: `temperature` (default 0.2) is sent only to models that still accept it
      (the pre-adaptive-thinking line: Opus 4.5, Sonnet 4.5, Haiku 4.5 and older)
      and only with thinking off; adaptive-thinking models reject it with a 400. The
      `anthropic` 1.x SDK has no typed `temperature` / `top_p` / `top_k` argument on
      `messages.create` / `.stream`, so `_anthropic_sampling_body` puts it in
      `extra_body`, which the SDK merges into the request JSON. `top_p` / `top_k` are
      never sent.
    - Structured output (LLMRequest.output_contract, format="json" + json_schema): models
      that reject forced `tool_choice` (Fable 5.1+, Mythos 5.1+, Opus 5.5+, Sonnet 5.5+)
      get `output_config.format` with the schema passed through the SDK's
      `transform_schema`; this works with thinking on. Other models force a single tool
      whose input_schema is the requested schema and the tool input is unwrapped back
      into plain JSON text; that path is skipped when extended thinking is set. Both
      degrade to unconstrained when caller tools are present.
    - Beta headers: `interleaved-thinking-2025-05-14` is sent only with fixed-budget
      thinking; adaptive thinking interleaves without it.
    - Usage: canonical `prompt_tokens` is Anthropic's `input_tokens` plus
      `cache_read_input_tokens` and `cache_creation_input_tokens` (the whole prompt),
      which pricing uses for the uncached remainder and for prompt-length rate cards.
      Cache breakpoints use the default 5-minute lifetime (no `ttl`); writes reported
      under `usage.cache_creation.ephemeral_1h_input_tokens` become
      `cache_creation_1h_tokens` so they are priced at the 1-hour write rate.
    - SDK errors: `complete` raises `ProviderError` (plain fields: status, the provider's
      error type and message, request id, a code such as `provider_billing`, `retryable`)
      instead of the SDK exception, which holds the HTTP request and response; `stream`
      ends with the same fields on its `ErrorEvent`.
    - Refusals: `stop_reason: refusal` maps to `StopReason.SAFETY_FILTER`, its
      `stop_details` are logged and copied onto `raw_provider_metadata`, and any partial
      tool_use blocks in the declined turn are dropped.
    - Trailing assistant turns are rejected before the API call via the shared
      `assert_trailing_user_turn` (message_history_sanitizer). Anthropic reads them as an
      assistant prefill, which models from Opus 4.5 onward refuse; the canonical protocol has
      no prefill concept, so this always means the turn was assembled without user input.
      Failing locally names that cause instead of an opaque provider 400.
    - Cache diagnostics: ``model_settings.anthropic_cache_diagnostics=True`` sends the
      ``cache-diagnosis-2026-04-07`` beta and ``diagnostics.previous_message_id``
      (None on the first turn). The response ``id`` and ``diagnostics`` are copied onto
      ``raw_provider_metadata`` for the live cache probe.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from typing import Any, Dict, Iterable, Iterator, List, Optional, Set, Tuple

import structlog

from ....types import (
    CanonicalToolSchema,
    Citation,
    CitationsEvent,
    LLMRequest,
    LLMResponse,
    LLMStreamEvent,
    LLMUsage,
    Message,
    OutputContract,
    ReasoningEffort,
    ThinkingEvent,
    ToolUseEvent,
    StopEvent,
    StopReason,
    TextDeltaEvent,
    TextPart,
    ToolCallCompleteEvent,
    ToolCallDeltaEvent,
    ToolCallRequest,
    UsageEvent,
    normalize_reasoning_effort,
)
from ....observability.metrics import increment_model_errors, observe_model_latency
from ..provider_errors import provider_error_event, provider_error_from
from ..async_sdk import await_sdk, build_async_anthropic, iter_sdk_stream, sdk_stream_scope
from ..base import CapabilityDescriptor, require_model_name
from ..prompt_caching import move_turn_notes_into_user_message, prompt_caching_enabled, turn_message_index
from ...registry import get_model_spec
from ....utils.env import parse_flag
from ...specs import (
    CAP_JSON_MODE,
    CAP_STREAM,
    CAP_SYSTEM_PROMPT,
    CAP_TOOL_USE,
    CAP_VISION,
)
from .message_history_sanitizer import (
    assert_trailing_user_turn,
    sanitize_orphan_tool_call_messages,
)
from ..tool_call_codec import (
    inbound_tool_call_request,
    tool_call_requests_to_anthropic_blocks,
    tool_calls_from_message,
)

logger = structlog.get_logger(__name__)

# Interleaved thinking (thinking between tool calls) for fixed-budget thinking.
# Adaptive thinking enables it without a header.
_ANTHROPIC_THINKING_BINDING_BETA = "thinking-binding-controls-2026-08-01"
_ANTHROPIC_INTERLEAVED_THINKING_BETA = "interleaved-thinking-2025-05-14"

# Anthropic prompt-cache divergence reporting (beta). Opt in via
# model_settings.anthropic_cache_diagnostics; thread the prior response id as
# anthropic_previous_message_id. Uses client.beta.messages because the GA
# messages.create path does not accept ``diagnostics``.
_ANTHROPIC_CACHE_DIAGNOSIS_BETA = "cache-diagnosis-2026-04-07"


def _as_dict(obj: Any) -> Dict[str, Any]:
    """Best-effort conversion of SDK objects to dict for parsing."""
    if obj is None:
        return {}
    if isinstance(obj, dict):
        return obj
    try:
        md = getattr(obj, "model_dump", None)
        if callable(md):
            out = md()
            return out if isinstance(out, dict) else {}
    except Exception:
        pass  # model_dump fallback; continue to vars() below
    try:
        return vars(obj) if hasattr(obj, "__dict__") else {}
    except Exception:
        return {}


def _flatten_text_parts(m: Message) -> str:
    """Flatten text from content_parts when present; ignore non-text parts for now."""
    parts = getattr(m, "content_parts", None) or []
    if not parts:
        return m.content
    chunks: List[str] = []
    for part in parts:
        # Pydantic model path
        p_type = getattr(part, "type", None) if not isinstance(part, dict) else part.get("type")
        if p_type != "text":
            continue
        p_text = getattr(part, "text", None) if not isinstance(part, dict) else part.get("text")
        if isinstance(p_text, str) and p_text:
            chunks.append(p_text)
    return "\n\n".join(chunks) if chunks else m.content


def _image_parts_to_blocks(*, m: Message, request_context: Any) -> List[Dict[str, Any]]:
    """
    Render MediaPart(image) into Anthropic Messages image blocks.

    Prefers base64_data when present (ADR-0064); otherwise resolves artifact_id
    via artifact store (requires request_context with tenant/principal isolation, ADR-0062).
    """
    enable = bool(getattr(request_context, "enable_multimodal", False))
    if not enable:
        return []

    tenant_id = getattr(request_context, "tenant_id", None)
    principal_id = getattr(request_context, "principal_id", None)
    project_id = getattr(request_context, "project_id", None)
    if not tenant_id or not principal_id:
        return []

    import base64

    parts = getattr(m, "content_parts", None) or []
    out: List[Dict[str, Any]] = []
    for part in parts:
        p_type = getattr(part, "type", None) if not isinstance(part, dict) else part.get("type")
        if p_type != "media":
            continue
        media_type = getattr(part, "media_type", None) if not isinstance(part, dict) else part.get("media_type")
        if media_type != "image":
            continue
        # MediaPart field name is `mime_type`; accept dict variants too.
        content_type = getattr(part, "mime_type", None) if not isinstance(part, dict) else (part.get("mime_type") or part.get("content_type"))
        if not isinstance(content_type, str) or not content_type.startswith("image/"):
            continue

        raw: Optional[bytes] = None
        # ADR-0064: prefer base64_data when present (e.g. after canonical renderer)
        b64_data = getattr(part, "base64_data", None) if not isinstance(part, dict) else part.get("base64_data")
        if isinstance(b64_data, str) and b64_data:
            try:
                raw = base64.b64decode(b64_data)
            except Exception:
                raw = None
        if raw is None:
            artifact_id = getattr(part, "artifact_id", None) if not isinstance(part, dict) else part.get("artifact_id")
            if not artifact_id:
                continue
            from ....artifacts import get_artifact_store

            store = get_artifact_store()
            payload = store.get(str(artifact_id), tenant_id=str(tenant_id), principal_id=str(principal_id), project_id=str(project_id) if project_id else None)
            if not isinstance(payload, (bytes, bytearray)):
                continue
            raw = bytes(payload)
        from motet.core.media.image_processing import normalize_model_image_bytes

        fitted, fitted_type = normalize_model_image_bytes(raw, content_type)
        b64 = base64.b64encode(fitted).decode("utf-8")
        out.append({"type": "image", "source": {"type": "base64", "media_type": fitted_type, "data": b64}})

    return out


def _is_volatile_system_message(m: Message) -> bool:
    """
    True for system messages whose content changes per turn (pending-action
    injections, memory recall, hook output). Fusing them into the cached system
    block would invalidate the prompt-cache prefix on every turn (ADR-0124).
    """
    metadata = getattr(m, "metadata", None)
    return isinstance(metadata, dict) and bool(metadata.get("cache_volatile"))


def _system_text_chunks(m: Message) -> List[str]:
    """Collect text content (content + text parts) from a system/developer message."""
    chunks: List[str] = []
    if m.content:
        chunks.append(m.content)
    parts = getattr(m, "content_parts", None) or []
    for part in parts:
        if getattr(part, "type", None) == "text":
            t = getattr(part, "text", None)
            if isinstance(t, str) and t:
                chunks.append(t)
        elif isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str):
            chunks.append(part["text"])
    return [c for c in chunks if c.strip()]


def _extract_system_and_messages(
    messages: List[Message],
    *,
    enable_prompt_caching: bool = False,
) -> Tuple[Any, List[Message]]:
    """
    Extract system/developer guidance into Anthropic `system` format and return remaining messages.

    Args:
        messages: Canonical messages
        enable_prompt_caching: If True, return system as content blocks. Stable
            chunks are fused into one block carrying the `cache_control`
            breakpoint; volatile per-turn chunks (pending action, memory recall,
            hook injections — see `_is_volatile_system_message`) follow as
            separate uncached blocks. Content after a breakpoint does not
            invalidate it, so the stable prefix survives across turns (ADR-0124).

    Returns:
        Tuple of (system_param, remaining_messages)
        - system_param is either a string or list of content blocks (for caching)

    NOTE: `Message.role` is a free string; treat "developer" as system-equivalent.
    """
    stable_chunks: List[str] = []
    volatile_chunks: List[str] = []
    remaining: List[Message] = []
    for m in messages:
        if m.role in {"system", "developer"}:
            target = volatile_chunks if _is_volatile_system_message(m) else stable_chunks
            target.extend(_system_text_chunks(m))
            continue
        remaining.append(m)

    if not stable_chunks and not volatile_chunks:
        return None, remaining

    if enable_prompt_caching:
        blocks: List[Dict[str, Any]] = []
        stable_text = "\n\n".join(stable_chunks)
        if stable_text:
            blocks.append(
                {
                    "type": "text",
                    "text": stable_text,
                    "cache_control": {"type": "ephemeral"},
                }
            )
        for chunk in volatile_chunks:
            blocks.append({"type": "text", "text": chunk})
        return (blocks or None), remaining

    system_text = "\n\n".join([*stable_chunks, *volatile_chunks])
    return (system_text or None), remaining


def _is_replayable_thinking_block(block: Any) -> bool:
    """
    True when a block is an Anthropic thinking block that can be replayed verbatim:
    a ``thinking`` block with a ``signature`` (Anthropic verifies signatures on
    replay; unsigned blocks are rejected) or a ``redacted_thinking`` block with its
    opaque ``data``. Single source of truth for both capture and replay validation.
    """
    if not isinstance(block, dict):
        return False
    btype = block.get("type")
    if btype == "thinking":
        return isinstance(block.get("thinking"), str) and bool(block.get("signature"))
    if btype == "redacted_thinking":
        return bool(block.get("data"))
    return False


def _valid_anthropic_thinking_blocks(m: Message) -> List[Dict[str, Any]]:
    """
    Validate ``Message.reasoning_blocks`` as verbatim Anthropic thinking blocks.

    ``reasoning_blocks`` is provider-opaque and conversations can switch providers
    mid-stream, so only replay Anthropic-shaped blocks. Any foreign-shaped entry
    disqualifies the whole list (fail-soft: the turn is replayed without thinking
    blocks rather than partially).
    """
    raw_blocks = getattr(m, "reasoning_blocks", None)
    if not isinstance(raw_blocks, list) or not raw_blocks:
        return []
    if not all(_is_replayable_thinking_block(b) for b in raw_blocks):
        return []
    return list(raw_blocks)


def _format_messages_for_anthropic(
    *,
    messages: List[Message],
    request_context: Any,
    enable_prompt_caching: bool = False,
    include_thinking_blocks: bool = False,
) -> Tuple[Any, List[Dict[str, Any]]]:
    """
    Render canonical messages into Anthropic Messages `system` + `messages`.

    Args:
        messages: Canonical messages
        request_context: Request context with tenant/principal isolation
        enable_prompt_caching: If True, format system prompt for prompt caching
        include_thinking_blocks: If True (thinking enabled on this request), replay
            persisted thinking/redacted_thinking blocks (with signatures) ahead of
            the assistant turn's text/tool_use blocks so chain-of-thought carries
            across tool iterations. Anthropic rejects thinking blocks when thinking
            is disabled, so callers must gate this on the current request settings.

    Returns:
        Tuple of (system_param, formatted_messages)

    Tool results:
        Canonical `role="tool"` becomes `role="user"` with a `tool_result` block.
    """
    if enable_prompt_caching:
        messages = move_turn_notes_into_user_message(messages)
    system, remaining = _extract_system_and_messages(messages, enable_prompt_caching=enable_prompt_caching)
    turn_at = turn_message_index(remaining)
    turn_message = remaining[turn_at] if turn_at is not None else None
    turn_index: Optional[int] = None

    out: List[Dict[str, Any]] = []
    for m in remaining:
        if m.role == "tool":
            tool_use_id = str(getattr(m, "tool_call_id", None) or "")
            if not tool_use_id:
                # Fail-soft: cannot render a tool_result without correlation id.
                continue
            out.append(
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": tool_use_id,
                            "content": _flatten_text_parts(m),
                        }
                    ],
                }
            )
            continue

        if m.role not in {"user", "assistant"}:
            # Fail-soft: ignore unknown roles.
            continue

        blocks: List[Dict[str, Any]] = []

        # ADR-0064 R10: Replay thinking blocks verbatim ahead of text/tool_use so the
        # model keeps chain-of-thought continuity across tool iterations.
        if m.role == "assistant" and include_thinking_blocks:
            blocks.extend(_valid_anthropic_thinking_blocks(m))

        text = _flatten_text_parts(m)
        if text:
            blocks.append({"type": "text", "text": text})

        # ADR-0062: multimodal parts (images) when enabled.
        blocks.extend(_image_parts_to_blocks(m=m, request_context=request_context))

        if m.role == "assistant":
            blocks.extend(tool_call_requests_to_anthropic_blocks(tool_calls_from_message(m)))

        if m is turn_message:
            turn_index = len(out)
        out.append({"role": m.role, "content": blocks})

    if enable_prompt_caching:
        _mark_history_cache_points(out, turn_index)
    return system, out


def _mark_cache_point(message: Dict[str, Any]) -> bool:
    """Put a ``cache_control`` point on the message's last block that can carry one."""
    blocks = message.get("content")
    if not isinstance(blocks, list):
        return False
    for i in range(len(blocks) - 1, -1, -1):
        block = blocks[i]
        if isinstance(block, dict) and block.get("type") not in ("thinking", "redacted_thinking"):
            blocks[i] = {**block, "cache_control": {"type": "ephemeral"}}
            return True
    return False


def _mark_history_cache_points(out: List[Dict[str, Any]], turn_index: Optional[int]) -> None:
    """Cache points at the end of the history carried from earlier turns and on the newest message.

    With the system and tool points that is four, Anthropic's limit. The
    history point is the prefix the next turn reads back; the newest one is
    what this turn's next model call reads back.
    """
    if not out:
        return
    if turn_index is not None and turn_index > 0:
        _mark_cache_point(out[turn_index - 1])
    _mark_cache_point(out[-1])


def _canonical_tools_to_anthropic(
    tools: Optional[List[CanonicalToolSchema]],
    *,
    enable_prompt_caching: bool = False,
) -> Optional[List[Dict[str, Any]]]:
    if not tools:
        return None
    out: List[Dict[str, Any]] = []
    for t in tools:
        # Map both canonical and namespaced web_search to Anthropic server tool
        if t.name in ("anthropic.web_search", "web_search"):
            # Anthropic built-in web search tool definition (ADR-0064).
            # Server tool is executed by Anthropic - results come back as web_search_tool_result.
            out.append(
                {
                    "type": "web_search_20250305",
                    "name": "web_search",
                }
            )
            continue
        out.append(
            {
                "name": t.name,
                "description": t.description or "",
                "input_schema": t.json_schema,
            }
        )
    # ADR-0124: mark the last tool as a cache breakpoint once schemas are stable
    # (agentic_loop sorts tools for prefix stability before calling the model).
    if enable_prompt_caching and out:
        out[-1] = {**out[-1], "cache_control": {"type": "ephemeral"}}
    return out


# ADR-0114: Anthropic has no response_format/json_schema mode. The supported way to
# guarantee schema-shaped output is to expose a single tool whose input_schema IS the
# requested JSON Schema and force the model to call it (tool_choice). The tool input is
# then unwrapped as the structured JSON text.
_STRUCTURED_TOOL_NAME = "emit_structured_output"


def _structured_output_tool(request: LLMRequest) -> Optional[Dict[str, Any]]:
    """Build a forced-tool definition from a JSON OutputContract, or None.

    Returns a tool whose ``input_schema`` is the contract's JSON Schema so that,
    when forced via ``tool_choice``, Anthropic constrains its output to that shape.
    """
    contract: Optional[OutputContract] = request.output_contract
    if not contract or contract.format != "json" or not contract.json_schema:
        return None
    return {
        "name": _STRUCTURED_TOOL_NAME,
        "description": "Return ONLY the final answer as a single object matching the required schema.",
        "input_schema": contract.json_schema,
    }


def _native_structured_output_format(request: LLMRequest) -> Optional[Dict[str, Any]]:
    """Build ``output_config.format`` from a JSON OutputContract, or None.

    Used for models that reject forced ``tool_choice``. The schema goes through the
    SDK's ``transform_schema`` so it meets the structured-outputs subset
    (``additionalProperties: false`` on every object; unsupported constraints moved
    into descriptions); a raw schema outside that subset is a 400.
    """
    contract: Optional[OutputContract] = request.output_contract
    if not contract or contract.format != "json" or not contract.json_schema:
        return None
    from anthropic import transform_schema

    return {"type": "json_schema", "schema": transform_schema(contract.json_schema)}


def _extract_forced_tool_json(tool_calls: List[ToolCallRequest]) -> Optional[str]:
    """Return the JSON text of the forced structured-output tool call, if present."""
    for tc in tool_calls:
        if tc.tool_name == _STRUCTURED_TOOL_NAME:
            return tc.arguments_json
    return None


def _stop_reason_to_canonical(stop_reason: Optional[str], *, has_tool_calls: bool) -> StopReason:
    # A safety-classifier decline ends the turn; any tool_use blocks it carries are
    # partial and must not run.
    if stop_reason == "refusal":
        return StopReason.SAFETY_FILTER
    # Output that never matched the schema: discard it and run none of its tool calls.
    if stop_reason == "schema_enforcement_failed":
        return StopReason.ERROR
    if has_tool_calls:
        return StopReason.TOOL_CALLS
    mapped = {
        "end_turn": StopReason.NATURAL_STOP,
        "stop_sequence": StopReason.NATURAL_STOP,
        "max_tokens": StopReason.LENGTH_LIMIT,
        "tool_use": StopReason.TOOL_CALLS,
    }.get(str(stop_reason or ""), StopReason.NATURAL_STOP)
    return mapped


def _log_anthropic_refusal(raw: Dict[str, Any], *, model_name: str, operation: str) -> Optional[Dict[str, Any]]:
    """Log a ``stop_reason: refusal`` decline and return its ``stop_details``, if any."""
    if raw.get("stop_reason") != "refusal":
        return None
    details = raw.get("stop_details")
    details_dict = _as_dict(details) if details is not None else {}
    logger.warning(
        "anthropic_refusal",
        model=model_name,
        operation=operation,
        category=details_dict.get("category"),
        explanation=details_dict.get("explanation"),
    )
    return details_dict or None


def _parse_usage(raw: Dict[str, Any]) -> Optional[LLMUsage]:
    """Parse Anthropic usage including prompt caching tokens."""
    usage = raw.get("usage")
    if not isinstance(usage, dict):
        return None
    in_tok = usage.get("input_tokens")
    out_tok = usage.get("output_tokens")
    cache_read = usage.get("cache_read_input_tokens")
    cache_creation = usage.get("cache_creation_input_tokens")
    # Writes split by cache lifetime; the 1-hour part is priced at its own rate.
    by_ttl = usage.get("cache_creation")
    cache_creation_1h = by_ttl.get("ephemeral_1h_input_tokens") if isinstance(by_ttl, dict) else None

    # Anthropic's input_tokens counts only the uncached tokens after the last cache
    # breakpoint. Canonical prompt_tokens is the whole prompt, so add cache reads and
    # writes back in (pricing subtracts them again and rate-cards on the total).
    prompt = None
    if isinstance(in_tok, int):
        prompt = in_tok
        for extra in (cache_read, cache_creation):
            if isinstance(extra, int):
                prompt += extra
    total = prompt + out_tok if isinstance(prompt, int) and isinstance(out_tok, int) else None

    return LLMUsage(
        prompt_tokens=prompt,
        output_tokens=out_tok if isinstance(out_tok, int) else None,
        total_tokens=total,
        cache_read_tokens=cache_read if isinstance(cache_read, int) else None,
        cache_creation_tokens=cache_creation if isinstance(cache_creation, int) else None,
        cache_creation_1h_tokens=cache_creation_1h if isinstance(cache_creation_1h, int) else None,
        provider_metadata=usage,
    )


def _anthropic_cache_diagnostics_param(settings: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Return the ``diagnostics`` body when cache diagnosis is opted in, else None."""
    enabled = parse_flag(settings.get("anthropic_cache_diagnostics"))
    if "anthropic_previous_message_id" in settings:
        enabled = True
    if not enabled:
        return None
    prev = settings.get("anthropic_previous_message_id")
    if prev is None:
        return {"previous_message_id": None}
    prev_s = str(prev).strip()
    return {"previous_message_id": prev_s or None}


def _normalize_anthropic_cache_miss_reason(diag: Any) -> Optional[Dict[str, Any]]:
    """Normalize a diagnostics object into ``{cache_miss_reason: ...}`` or None."""
    if diag is None:
        return None
    dumped = diag if isinstance(diag, dict) else _as_dict(diag)
    reason = dumped.get("cache_miss_reason") if isinstance(dumped, dict) else None
    if reason is not None and not isinstance(reason, dict):
        reason = _as_dict(reason)
    return {"cache_miss_reason": reason}


def _diagnostics_from_sdk_result(result: Any, raw: Dict[str, Any]) -> tuple[bool, Optional[Any]]:
    """
    Return ``(field_present, normalized_diagnostics)``.

    Anthropic uses an explicit null for “first turn / prefixes matched”.
    That is different from the field being absent (beta not applied).
    """
    if result is not None and hasattr(result, "diagnostics"):
        return True, _normalize_anthropic_cache_miss_reason(getattr(result, "diagnostics"))
    if isinstance(raw, dict) and "diagnostics" in raw:
        return True, _normalize_anthropic_cache_miss_reason(raw.get("diagnostics"))
    return False, None


def _attach_anthropic_cache_diagnostics_metadata(
    raw_metadata: Dict[str, Any],
    raw: Dict[str, Any],
    result: Any = None,
) -> None:
    msg_id = raw.get("id")
    if isinstance(msg_id, str) and msg_id:
        raw_metadata["anthropic_message_id"] = msg_id
    present, diag = _diagnostics_from_sdk_result(result, raw)
    raw_metadata["anthropic_cache_diagnostics_present"] = present
    raw_metadata["anthropic_cache_diagnostics"] = diag


def _parse_content_blocks(raw: Dict[str, Any]) -> Tuple[str, List[ToolCallRequest], List[ToolCallRequest], Optional[str]]:
    """
    Parse Anthropic content blocks into text, tool calls, and thinking.

    Handles both:
    - `tool_use` blocks: Regular tool calls that need local execution
    - `server_tool_use` blocks: Provider-executed builtins (e.g., web_search) - NOT included in tool_calls
      because Anthropic already executed them and included results in the response
    - `web_search_tool_result` blocks: Results from server-executed web search

    Returns:
        Tuple of (output_text, local_tool_calls, server_tool_calls, thinking_text)
        - local_tool_calls: tool_use blocks that need local execution
        - server_tool_calls: server_tool_use blocks (already executed by Anthropic, for observability only)
    """
    content = raw.get("content") or []
    text_chunks: List[str] = []
    thinking_chunks: List[str] = []
    tool_calls: List[ToolCallRequest] = []
    server_tool_calls: List[ToolCallRequest] = []

    # content may be list of dicts or list of SDK block objects
    if isinstance(content, list):
        for block in content:
            b = _as_dict(block)
            b_type = b.get("type")
            if b_type == "text" and isinstance(b.get("text"), str):
                text_chunks.append(b["text"])
            elif b_type == "thinking" and isinstance(b.get("thinking"), str):
                # Extended thinking block (Anthropic beta feature)
                thinking_chunks.append(b["thinking"])
            elif b_type == "tool_use":
                call_id = str(b.get("id") or "")
                name = str(b.get("name") or "")
                inp = b.get("input")
                inp_dict = inp if isinstance(inp, dict) else {}
                if call_id and name:
                    tool_calls.append(
                        inbound_tool_call_request(
                            call_id=call_id,
                            tool_name=name,
                            arguments_json=json.dumps(inp_dict),
                        )
                    )
            elif b_type == "server_tool_use":
                # ADR-0064: Server-executed tool (e.g., web_search) - already executed by Anthropic
                # These are NOT added to tool_calls because:
                # 1. Anthropic already executed them server-side
                # 2. Results are embedded in the response (web_search_tool_result blocks)
                # 3. No tool result message should be sent back
                # We track them separately for observability
                call_id = str(b.get("id") or "")
                name = str(b.get("name") or "")
                inp = b.get("input")
                inp_dict = inp if isinstance(inp, dict) else {}
                if call_id and name:
                    server_tool_calls.append(
                        inbound_tool_call_request(
                            call_id=call_id,
                            tool_name=name,
                            arguments_json=json.dumps(inp_dict),
                            kind="provider",
                        )
                    )

    thinking_text = "\n\n".join(thinking_chunks) if thinking_chunks else None
    return "".join(text_chunks), tool_calls, server_tool_calls, thinking_text


def _http_url(value: Any) -> Optional[str]:
    if not isinstance(value, str):
        return None
    url = value.strip()
    return url if url.startswith("http") else None


def _append_web_citation(
    citations: List[Citation],
    seen: Set[str],
    *,
    url: Optional[str],
    title: Any,
    snippet: Any,
    metadata: Dict[str, Any],
) -> None:
    if not url or url in seen:
        return
    seen.add(url)
    title_s = title.strip() if isinstance(title, str) and title.strip() else None
    snippet_s = snippet.strip() if isinstance(snippet, str) and snippet.strip() else None
    citations.append(
        Citation(
            source_type="web",
            url=url,
            title=title_s,
            snippets=[snippet_s] if snippet_s else None,
            metadata=metadata,
        )
    )


def _extract_web_search_citations(raw: Dict[str, Any]) -> List[Citation]:
    """Collect URL citations from Anthropic web-search blocks.

    Prefer text-block ``web_search_result_location`` rows (they include
    ``cited_text``), then add leftover URLs from ``web_search_tool_result``.
    """
    content = raw.get("content") or []
    if not isinstance(content, list):
        return []

    citations: List[Citation] = []
    seen: Set[str] = set()

    for block in content:
        b = _as_dict(block)
        if b.get("type") != "text":
            continue
        for item in b.get("citations") or []:
            row = item if isinstance(item, dict) else _as_dict(item)
            if not row:
                continue
            _append_web_citation(
                citations,
                seen,
                url=_http_url(row.get("url")),
                title=row.get("title"),
                snippet=row.get("cited_text") or row.get("citedText"),
                metadata={"source": "web_search_result_location"},
            )

    for block in content:
        b = _as_dict(block)
        if b.get("type") != "web_search_tool_result":
            continue
        payload = b.get("content")
        if isinstance(payload, dict) and payload.get("type") == "web_search_tool_result_error":
            continue
        items: List[Any]
        if isinstance(payload, list):
            items = payload
        elif isinstance(payload, dict):
            nested = payload.get("results") or payload.get("content")
            items = nested if isinstance(nested, list) else [payload]
        else:
            continue
        for item in items:
            row = item if isinstance(item, dict) else _as_dict(item)
            if not row or row.get("type") == "web_search_tool_result_error":
                continue
            _append_web_citation(
                citations,
                seen,
                url=_http_url(row.get("url")),
                title=row.get("title"),
                snippet=None,
                metadata={
                    "source": "web_search_tool_result",
                    "tool_use_id": b.get("tool_use_id"),
                },
            )

    return citations


def _extract_thinking_replay_blocks(raw: Dict[str, Any]) -> Optional[List[Dict[str, Any]]]:
    """
    Capture verbatim thinking/redacted_thinking blocks for multi-turn replay (ADR-0064 R10).

    Anthropic returns ``thinking`` blocks with a cryptographic ``signature`` (and opaque
    ``redacted_thinking`` blocks). Replaying them unmodified ahead of the assistant
    turn's tool_use blocks preserves chain-of-thought across tool iterations. Unsigned
    thinking blocks are excluded (Anthropic verifies signatures on replay).
    """
    content = raw.get("content") or []
    if not isinstance(content, list):
        return None
    blocks = [b for b in content if _is_replayable_thinking_block(b)]
    return blocks or None


def _get_builtin_tool_names(request: LLMRequest) -> List[str]:
    return [str(t.name) for t in (request.tools or []) if getattr(t, "name", None)]


def _normalise_anthropic_thinking_mode(value: Any) -> Optional[str]:
    """Return the requested Anthropic thinking mode when explicitly configured."""
    if not isinstance(value, str):
        return None
    mode = value.strip().lower().replace("_", "-")
    if mode in {"adaptive"}:
        return "adaptive"
    if mode in {"enabled", "fixed", "budget", "budget-tokens"}:
        return "enabled"
    return None


# Anthropic output_config.effort takes the canonical ladder without ``none``.
_ANTHROPIC_EFFORTS = ("low", "medium", "high", "xhigh", "max")


def _normalise_anthropic_effort(
    value: Any,
    *,
    default: ReasoningEffort = "medium",
    supported: Optional[Iterable[str]] = None,
) -> ReasoningEffort:
    """Map Motet reasoning effort onto Anthropic output_config.effort (``none`` becomes ``low``)."""
    return normalize_reasoning_effort(value, default=default,
                                      supported=supported if supported is not None else _ANTHROPIC_EFFORTS)


def _normalise_anthropic_thinking_display(value: Any) -> str:
    """Return the Anthropic thinking display mode used for visible thinking summaries."""
    if not isinstance(value, str):
        return "summarized"
    display = value.strip().lower().replace("_", "-")
    if display in {"summarized", "omitted"}:
        return display
    return "summarized"


@dataclass(frozen=True)
class _ClaudeModel:
    """
    Family and version parsed from a Claude model id.

    Every behavioral predicate below keys off this, so model-id parsing lives in one
    place: adding a family or version means changing the parse once, and the policy
    functions stay readable as pure statements about Anthropic's API contract.
    """

    family: str  # opus | sonnet | haiku | fable | mythos | "" when unrecognized
    major: int
    minor: int

    def at_least(self, major: int, minor: int = 0) -> bool:
        """True when this model's version is ``major.minor`` or newer."""
        return (self.major, self.minor) >= (major, minor)

    @property
    def is_always_on_thinking_family(self) -> bool:
        """
        Models whose thinking cannot be turned off.

        Fable/Mythos, Opus 5.5+ and Sonnet 5.6+ reject ``thinking.type=disabled`` (and
        fixed budgets) at every effort level; effort is the only control.
        """
        if self.family in {"fable", "mythos"}:
            return True
        if self.family == "sonnet":
            return self.at_least(5, 6)
        return self.family == "opus" and self.at_least(5, 5)

    @property
    def rejects_changed_thinking_prefix(self) -> bool:
        """
        Models that return a 400 by default when replayed thinking no longer matches
        the ``system``, ``tools`` or messages it was produced against.

        Opus and Sonnet 5.6+, Fable 5.2+ and Mythos 5.1+.
        """
        if self.family in {"opus", "sonnet"}:
            return self.at_least(5, 6)
        if self.family == "fable":
            return self.at_least(5, 2)
        return self.family == "mythos" and self.at_least(5, 1)

    @property
    def rejects_forced_tool_choice(self) -> bool:
        """
        Models that return a 400 for ``tool_choice`` ``any`` / ``tool``.

        Fable 5.1+, Mythos 5.1+, Opus 5.5+ and Sonnet 5.5+ accept only ``auto`` /
        ``none``; schema-shaped output goes through ``output_config.format`` instead.
        Haiku 5.5 still accepts forced tools.
        """
        if self.family in {"opus", "sonnet"}:
            return self.at_least(5, 5)
        if self.family in {"fable", "mythos"}:
            return self.at_least(5, 1)
        return False


def _parse_claude_model(model_name: str) -> _ClaudeModel:
    """
    Parse a Claude model id into family/major/minor.

    Handles dot and underscore separators (``claude-opus-4.8``) and trailing date
    snapshots (``claude-haiku-4-5-20251001``): the version regex stops after the
    second number group, so the date is never read as a version component.
    """
    normalized = model_name.lower().replace(".", "-").replace("_", "-")
    for family in ("fable", "mythos"):
        if family in normalized:
            match = re.search(rf"{family}-(\d+)(?:-(\d+))?", normalized)
            major = int(match.group(1)) if match else 0
            minor = int(match.group(2)) if match and match.group(2) is not None else 0
            return _ClaudeModel(family=family, major=major, minor=minor)

    match = re.search(r"claude-(opus|sonnet|haiku)-(\d+)(?:-(\d+))?", normalized)
    if not match:
        return _ClaudeModel(family="", major=0, minor=0)
    return _ClaudeModel(
        family=match.group(1),
        major=int(match.group(2)),
        minor=int(match.group(3)) if match.group(3) is not None else 0,
    )


def _anthropic_model_prefers_adaptive_thinking(model_name: str) -> bool:
    """
    Return True for Anthropic models whose current API expects adaptive thinking.

    Newer Claude families reject the fixed-budget `thinking.type=enabled` shape with
    a 400 and require `thinking.type=adaptive` plus `output_config.effort`.

    Version-aware so new releases default correctly: opus/sonnet/haiku 4.6+ and all
    5-series models are adaptive, as are the Mythos/Fable families. Older versioned
    snapshots (e.g. claude-sonnet-4-5-20250929) keep the fixed-budget shape.
    """
    model = _parse_claude_model(model_name)
    if model.is_always_on_thinking_family:
        return True
    if not model.family:
        return False
    return model.major >= 5 or (model.major == 4 and model.minor >= 6)


def _default_anthropic_effort(model_name: str) -> ReasoningEffort:
    """
    Effort to use when the caller did not specify one: Anthropic's own default.

    Most adaptive-thinking families default to ``high``, so Motet's generic ``medium``
    would silently run them below the level the provider recommends. Opus 5.5+ and
    Haiku 5.5+ default to ``medium`` at the API, so Motet matches that. Legacy
    fixed-budget models keep ``medium``.
    """
    model = _parse_claude_model(model_name)
    if model.family in {"opus", "haiku"} and model.at_least(5, 5):
        return "medium"
    if model.family == "sonnet" and model.at_least(5, 6):
        return "medium"
    return "high" if _anthropic_model_prefers_adaptive_thinking(model_name) else "medium"


def _anthropic_model_requires_explicit_thinking_disable(model_name: str) -> bool:
    """
    Return True when turning thinking off requires sending ``thinking.type=disabled``.

    Claude Opus 5, Sonnet 5+ and Haiku 5+ think by default, so omitting the field
    leaves thinking on and makes Motet's toggle a no-op. Fable/Mythos and Opus 5.5+
    are excluded because they reject any thinking-off shape. Pre-5 models treat an
    omitted ``thinking`` field as off.
    """
    model = _parse_claude_model(model_name)
    if model.is_always_on_thinking_family:
        return False
    return model.family in {"opus", "sonnet", "haiku"} and model.major >= 5


def _anthropic_thinking_off_config(model_name: str) -> Dict[str, Any]:
    """
    The ``thinking`` object that turns thinking off for a think-by-default model.

    Sonnet 5.5+ rejects ``disabled`` with a 400; its lowest setting is
    ``{"type": "between_tools"}`` (no other field allowed alongside it). Every other
    think-by-default model takes ``{"type": "disabled"}``.
    """
    model = _parse_claude_model(model_name)
    if model.family == "sonnet" and model.at_least(5, 5):
        return {"type": "between_tools"}
    return {"type": "disabled"}


def _anthropic_effort_ceiling_when_thinking_disabled(model_name: str) -> Optional[Iterable[str]]:
    """
    Supported effort rungs alongside ``thinking.type=disabled``, or None when unrestricted.

    Opus 5 returns a 400 ("output_config.effort 'max' is not supported when thinking is
    disabled on this model") above ``high``; so do Haiku 5.5 with ``disabled`` and
    Sonnet 5.5 with ``between_tools``. Sonnet 5 accepts disabled at ``max``, so
    clamping it there would needlessly lower the caller's requested effort.
    """
    model = _parse_claude_model(model_name)
    if model.family in {"opus", "haiku"} and model.major >= 5:
        return ("low", "medium", "high")
    if model.family == "sonnet" and model.at_least(5, 5):
        return ("low", "medium", "high")
    return None


def _anthropic_model_supports_temperature(model_name: str) -> bool:
    """
    Return False for Anthropic models that have deprecated the ``temperature`` parameter.

    The adaptive-thinking Claude families (opus/sonnet 4.6+, haiku 5+, fable, mythos)
    reject any request containing ``temperature`` with a 400
    ("`temperature` is deprecated for this model.") — even when thinking is
    disabled — so it must be omitted from the request entirely. Older models
    still accept it.
    """
    return not _anthropic_model_prefers_adaptive_thinking(model_name)


def _anthropic_sampling_body(
    *,
    model_name: str,
    settings: Dict[str, Any],
    thinking_enabled: bool,
) -> Dict[str, Any]:
    """
    Return the sampling fields to send as ``extra_body`` (empty when none apply).

    This is the one place the adapter decides sampling. ``temperature`` goes only to
    models that accept it and only with thinking off (thinking requires the API
    default). The ``anthropic`` 1.x SDK dropped ``temperature`` / ``top_p`` / ``top_k``
    from the typed ``messages.create`` / ``.stream`` signatures (passing one is a
    ``TypeError``) while the API still honours them on the older models, so they
    travel in ``extra_body``, which the SDK merges into the request JSON as-is.
    """
    requested = settings.get("temperature")
    if thinking_enabled or not _anthropic_model_supports_temperature(model_name):
        if requested is not None:
            logger.debug(
                "anthropic_temperature_dropped",
                model=model_name,
                requested_temperature=requested,
                reason="thinking_enabled" if thinking_enabled else "model_rejects_temperature",
            )
        return {}
    # temperature=0.0 is a valid setting; do not treat falsy as "unset".
    return {"temperature": float(0.2 if requested is None else requested)}


def _apply_anthropic_thinking_params(
    *,
    params: Dict[str, Any],
    settings: Dict[str, Any],
    model_name: str,
) -> bool:
    """
    Mutate Anthropic request params with the thinking shape supported by the model.

    Supports both Anthropic APIs:
    - Fixed budget: `thinking={"type": "enabled", "budget_tokens": ...}`
    - Adaptive: `thinking={"type": "adaptive"}` plus `output_config={"effort": ...}`
    - Thinking-on-by-default (Opus 5, Sonnet 5+, Haiku 5+): when Motet disables
      thinking, send the model's thinking-off shape (``disabled``, or ``between_tools``
      on Sonnet 5.5+), clamping effort to ``high`` where higher levels are rejected
      alongside it.
    - Always-on (Fable, Mythos, Opus 5.5+): no thinking-off shape exists, so
      ``thinking`` is omitted; an explicit ``reasoning_effort`` is still sent.

    ``output_config`` is merged, never replaced, so a structured-output ``format``
    set earlier survives.

    Returns True when thinking was enabled.
    """
    if not bool(settings.get("enable_thinking", False)):
        model = _parse_claude_model(model_name)
        if model.is_always_on_thinking_family:
            if settings.get("reasoning_effort") is not None:
                effort = _normalise_anthropic_effort(
                    settings.get("reasoning_effort"), default=_default_anthropic_effort(model_name)
                )
                params.setdefault("output_config", {})["effort"] = effort
        elif _anthropic_model_requires_explicit_thinking_disable(model_name):
            default_effort = _default_anthropic_effort(model_name)
            requested = _normalise_anthropic_effort(settings.get("reasoning_effort"), default=default_effort)
            effort = _normalise_anthropic_effort(
                requested,
                default=default_effort,
                supported=_anthropic_effort_ceiling_when_thinking_disabled(model_name),
            )
            params["thinking"] = _anthropic_thinking_off_config(model_name)
            params.setdefault("output_config", {})["effort"] = effort
            logger.info(
                "anthropic_thinking_explicitly_disabled",
                model=model_name,
                thinking_type=params["thinking"]["type"],
                output_effort=effort,
                effort_clamped_from=requested if effort != requested else None,
                note="Model defaults thinking on; Motet enable_thinking=False requires an explicit thinking-off shape.",
            )
        return False

    configured_mode = _normalise_anthropic_thinking_mode(
        settings.get("anthropic_thinking_type")
        or settings.get("anthropic_thinking_mode")
        or settings.get("thinking_type")
        or settings.get("thinking_mode")
    )
    mode = configured_mode or ("adaptive" if _anthropic_model_prefers_adaptive_thinking(model_name) else "enabled")

    if mode == "adaptive":
        params["thinking"] = {
            "type": "adaptive",
            "display": _normalise_anthropic_thinking_display(settings.get("anthropic_thinking_display")),
        }
        params.setdefault("output_config", {})["effort"] = _normalise_anthropic_effort(
            settings.get("reasoning_effort"), default=_default_anthropic_effort(model_name)
        )
    else:
        thinking_budget = settings.get("thinking_budget_tokens")
        params["thinking"] = {
            "type": "enabled",
            "budget_tokens": thinking_budget if isinstance(thinking_budget, int) and thinking_budget > 0 else 10000,
        }

    return True


def _anthropic_content_type(value: Any) -> Optional[str]:
    """Extract an Anthropic SDK object's type without logging provider text payloads."""
    if isinstance(value, dict):
        raw_type = value.get("type")
    else:
        raw_type = getattr(value, "type", None)
    return str(raw_type) if isinstance(raw_type, str) and raw_type else None


def _anthropic_text_len(value: Any, key: str) -> int:
    """Return the length of a provider text field without exposing the text itself."""
    if isinstance(value, dict):
        text = value.get(key)
    else:
        text = getattr(value, key, None)
    return len(text) if isinstance(text, str) else 0


def _anthropic_content_block_types(raw: Dict[str, Any]) -> List[str]:
    """Return final Anthropic content block types for observability."""
    content = raw.get("content") or []
    if not isinstance(content, list):
        return []
    block_types: List[str] = []
    for block in content:
        block_type = _anthropic_content_type(block)
        if block_type:
            block_types.append(block_type)
    return block_types


def _log_anthropic_thinking_request(
    *,
    operation: str,
    model_name: str,
    params: Dict[str, Any],
    beta_features: List[str],
) -> None:
    """Log metadata-only Anthropic thinking request configuration."""
    thinking = params.get("thinking") if isinstance(params.get("thinking"), dict) else {}
    output_config = params.get("output_config") if isinstance(params.get("output_config"), dict) else {}
    logger.debug(
        "anthropic_thinking_request_configured",
        operation=operation,
        model=model_name,
        thinking_type=thinking.get("type"),
        thinking_display=thinking.get("display"),
        thinking_budget_tokens=thinking.get("budget_tokens"),
        output_effort=output_config.get("effort"),
        beta_features=list(beta_features),
    )


def _extract_provider_tool_use_events(
    raw: Dict[str, Any],
    builtin_tool_names: List[str],
) -> List[ToolUseEvent]:
    content = raw.get("content") or []
    if not isinstance(content, list) or not builtin_tool_names:
        return []

    provider_tool_map = {}
    if "anthropic.web_search" in builtin_tool_names:
        provider_tool_map["web_search"] = "anthropic.web_search"

    events: List[ToolUseEvent] = []
    for block in content:
        b = _as_dict(block)
        if b.get("type") != "tool_use":
            continue
        name = str(b.get("name") or "")
        canonical_name = provider_tool_map.get(name)
        if canonical_name:
            tool_call_id = b.get("id")
            events.append(
                ToolUseEvent(
                    kind="provider",
                    tool_name=canonical_name,
                    tool_call_id=str(tool_call_id) if tool_call_id else None,
                    status=None,
                    metadata=b,
                )
            )
    return events


@dataclass
class _PreparedCall:
    """Provider-ready request state shared by complete() and stream()."""

    client: Any
    params: Dict[str, Any]
    model_name: str
    enable_thinking: bool
    apply_structured: bool
    builtin_tool_names: List[str]
    use_beta_messages: bool = False
    beta_features: Optional[List[str]] = None


@dataclass
class AnthropicMessagesAdapter:
    provider: str
    adapter_name: str
    credentials: Optional[Dict[str, Any]] = None

    def capabilities(self, *, model: str) -> CapabilityDescriptor:
        spec = get_model_spec("anthropic", model)
        caps = set(spec.capabilities) if spec else set()
        return CapabilityDescriptor(
            provider=self.provider,
            model=model,
            supports_streaming=CAP_STREAM in caps,
            supports_tools=CAP_TOOL_USE in caps,
            supports_parallel_tool_calls=CAP_TOOL_USE in caps,
            supports_tool_call_id=True,  # tool_use.id exists
            supports_vision=CAP_VISION in caps,
            supports_json_mode=CAP_JSON_MODE in caps,
            # ADR-0114: output_config.format on models that reject forced tool_choice,
            # forced tool-use over the schema elsewhere.
            supports_json_schema_strict=CAP_JSON_MODE in caps,
            supports_stateful_sessions=False,
            supports_builtin_tools=bool(getattr(spec, "supported_builtin_tools", None)),
            supports_system_prompt=CAP_SYSTEM_PROMPT in caps if spec else True,
            supports_reasoning=("reasoning" in caps),
            provider_metadata={"adapter": "anthropic_messages"},
        )

    def _prepare_call(self, request: LLMRequest, *, operation: str) -> _PreparedCall:
        """
        Shared request preparation for complete() and stream(): validate settings,
        sanitize + render history, translate tools, gate structured output (ADR-0114),
        build provider params/beta headers, and construct the SDK client.
        """
        settings = request.model_settings or {}
        model_name = require_model_name(request, adapter="Anthropic messages")

        api_key = (self.credentials or {}).get("anthropic_api_key") or (self.credentials or {}).get("api_key")
        if not api_key:
            raise ValueError("Anthropic API key missing (expected credentials.anthropic_api_key or credentials.api_key)")

        # ADR-0124: prompt caching is capability-gated; flag alone is a no-op without CAP.
        enable_prompt_caching = prompt_caching_enabled(request, provider=self.provider)

        safe_messages, sanitize_stats = sanitize_orphan_tool_call_messages(request.messages)
        if sanitize_stats["removed_assistant_calls"] > 0 or sanitize_stats["removed_tool_messages"] > 0:
            logger.warning(
                "provider_boundary_orphan_tool_calls_pruned",
                provider=self.provider,
                model=model_name,
                removed_assistant_calls=sanitize_stats["removed_assistant_calls"],
                removed_tool_messages=sanitize_stats["removed_tool_messages"],
            )

        system, msgs = _format_messages_for_anthropic(
            messages=safe_messages,
            request_context=request.request_context,
            enable_prompt_caching=enable_prompt_caching,
            include_thinking_blocks=bool(settings.get("enable_thinking", False)),
        )
        assert_trailing_user_turn(msgs, provider=self.provider, model=str(model_name))
        anthropic_tools = _canonical_tools_to_anthropic(
            request.tools,
            enable_prompt_caching=enable_prompt_caching,
        )
        builtin_tool_names = _get_builtin_tool_names(request)

        # ADR-0114: structured output. Models that reject forced tool_choice use the
        # native ``output_config.format`` (compatible with thinking); the rest force a
        # single schema tool, which cannot be combined with extended thinking. Caller
        # tools degrade both paths (unconstrained) rather than send a contradictory request.
        wants_thinking = bool(settings.get("enable_thinking", False))
        native_structured = _parse_claude_model(str(model_name)).rejects_forced_tool_choice
        structured_tool = None if native_structured else _structured_output_tool(request)
        structured_format = (
            _native_structured_output_format(request) if native_structured and not anthropic_tools else None
        )
        apply_structured = bool(structured_tool) and not anthropic_tools and not wants_thinking
        contract = request.output_contract
        if contract and contract.format == "json" and contract.json_schema:
            if not apply_structured and structured_format is None:
                logger.warning(
                    "anthropic_structured_output_degraded",
                    model=model_name,
                    reason="tools_present" if anthropic_tools else "thinking_enabled",
                )

        from ...output_limits import resolve_max_output_tokens

        # Anthropic Messages requires max_tokens; do not invent a magic default —
        # resolve from request or ModelSpec, else fail loudly.
        max_tokens = resolve_max_output_tokens(
            settings,
            provider=self.provider,
            model_name=model_name,
            fallback=None,
        )
        if max_tokens is None:
            raise ValueError(
                "Anthropic Messages requires max_tokens; set model_settings.max_tokens "
                f"or register ModelSpec.max_output_tokens for {self.provider}/{model_name}"
            )

        # Build extra headers for beta features
        beta_features: List[str] = []
        if enable_prompt_caching:
            beta_features.append("prompt-caching-2024-07-31")

        extra_headers: Optional[Dict[str, str]] = None
        if beta_features:
            extra_headers = {"anthropic-beta": ",".join(beta_features)}

        client = build_async_anthropic(api_key=api_key, default_headers=extra_headers, base_url=(self.credentials or {}).get("base_url"),
                                       endpoint_ranges=(self.credentials or {}).get("endpoint_ranges"))
        params: Dict[str, Any] = {
            "model": model_name,
            "max_tokens": max_tokens,
            "messages": msgs,
        }
        if system:
            params["system"] = system
        if anthropic_tools:
            params["tools"] = anthropic_tools
        if apply_structured:
            params["tools"] = [structured_tool]
            params["tool_choice"] = {"type": "tool", "name": _STRUCTURED_TOOL_NAME}
            logger.info("anthropic_structured_output_constrained", model=model_name, operation=operation)
        elif structured_format is not None:
            params["output_config"] = {"format": structured_format}
            logger.info(
                "anthropic_structured_output_constrained",
                model=model_name,
                operation=operation,
                mode="output_config.format",
            )

        # Extended/adaptive thinking support. Enable via model_settings.enable_thinking = True.
        enable_thinking = _apply_anthropic_thinking_params(params=params, settings=settings, model_name=str(model_name))
        sampling_body = _anthropic_sampling_body(
            model_name=str(model_name), settings=settings, thinking_enabled=enable_thinking
        )
        if sampling_body:
            params["extra_body"] = sampling_body
        if enable_thinking:
            # Adaptive thinking interleaves on its own; the beta only applies to the
            # fixed-budget shape (pre-4.6 models).
            if (params.get("thinking") or {}).get("type") == "enabled":
                beta_features.append(_ANTHROPIC_INTERLEAVED_THINKING_BETA)
            _log_anthropic_thinking_request(
                operation=operation,
                model_name=str(model_name),
                params=params,
                beta_features=beta_features,
            )

        diagnostics = _anthropic_cache_diagnostics_param(settings)
        use_beta_messages = diagnostics is not None
        # History is trimmed and system text rebuilt between calls, so ask the API to
        # drop thinking that no longer matches instead of refusing the request.
        if enable_thinking and _parse_claude_model(str(model_name)).rejects_changed_thinking_prefix:
            params["thinking"]["block_binding"] = {"prefix_mismatch_behavior": "drop_block"}
            beta_features.append(_ANTHROPIC_THINKING_BINDING_BETA)
            use_beta_messages = True
        if diagnostics is not None:
            params["diagnostics"] = diagnostics
            if _ANTHROPIC_CACHE_DIAGNOSIS_BETA not in beta_features:
                beta_features.append(_ANTHROPIC_CACHE_DIAGNOSIS_BETA)

        if beta_features:
            extra_headers = {"anthropic-beta": ",".join(beta_features)}
            client = build_async_anthropic(api_key=api_key, default_headers=extra_headers, base_url=(self.credentials or {}).get("base_url"),
                                       endpoint_ranges=(self.credentials or {}).get("endpoint_ranges"))

        return _PreparedCall(
            client=client,
            params=params,
            model_name=str(model_name),
            enable_thinking=enable_thinking,
            apply_structured=apply_structured,
            builtin_tool_names=builtin_tool_names,
            use_beta_messages=use_beta_messages,
            beta_features=list(beta_features) if beta_features else None,
        )

    def complete(self, request: LLMRequest) -> LLMResponse:
        prepared = self._prepare_call(request, operation="complete")
        model_name = prepared.model_name
        enable_thinking = prepared.enable_thinking
        apply_structured = prepared.apply_structured

        start = time.perf_counter()
        try:
            if prepared.use_beta_messages:
                create_kwargs: Dict[str, Any] = dict(prepared.params)
                if prepared.beta_features:
                    create_kwargs["betas"] = prepared.beta_features
                result = await_sdk(prepared.client.beta.messages.create(**create_kwargs))
            else:
                result = await_sdk(prepared.client.messages.create(**prepared.params))
        except Exception as exc:
            increment_model_errors(self.provider, model_name, type(exc).__name__)
            mapped = provider_error_from(exc, self.provider)
            if mapped is None:
                raise
            raise mapped from exc
        observe_model_latency(self.provider, model_name, time.perf_counter() - start)
        raw = _as_dict(result)

        output_text, tool_calls, server_tool_calls, thinking_text = _parse_content_blocks(raw)
        if raw.get("stop_reason") in ("refusal", "schema_enforcement_failed"):
            # A declined turn's tool_use blocks are partial; never hand them to execution.
            tool_calls = []
        if enable_thinking:
            logger.debug(
                "anthropic_thinking_response_metadata",
                operation="complete",
                model=model_name,
                final_content_block_types=_anthropic_content_block_types(raw),
                has_thinking_text=bool(thinking_text),
                thinking_text_len=len(thinking_text) if isinstance(thinking_text, str) else 0,
            )
        usage = _parse_usage(raw)

        # Include thinking and server tool calls in raw metadata for observability
        raw_metadata: Dict[str, Any] = {"raw": raw}
        _attach_anthropic_cache_diagnostics_metadata(raw_metadata, raw, result=result)
        if thinking_text:
            raw_metadata["thinking_text"] = thinking_text
        if server_tool_calls:
            # Track server-executed tools for observability (these were already executed by Anthropic)
            raw_metadata["server_tool_calls"] = [tc.model_dump() for tc in server_tool_calls]

        # ADR-0114: unwrap the forced structured-output tool call into plain JSON text
        # so downstream consumers see a normal (schema-conformant) text response.
        refusal_details = _log_anthropic_refusal(raw, model_name=model_name, operation="complete")
        if refusal_details:
            raw_metadata["stop_details"] = refusal_details

        if apply_structured:
            structured_text = _extract_forced_tool_json(tool_calls)
            structured_items: List[Any] = [TextPart(text=structured_text)] if structured_text else []
            return LLMResponse(
                output_text=structured_text or None,
                output_items=structured_items,
                stop_reason=(
                    StopReason.SAFETY_FILTER if raw.get("stop_reason") == "refusal" else StopReason.NATURAL_STOP
                ),
                usage=usage,
                raw_provider_metadata=raw_metadata,
            )

        # Only consider local tool_use blocks for stop_reason (not server_tool_use)
        stop_reason = _stop_reason_to_canonical(raw.get("stop_reason"), has_tool_calls=bool(tool_calls))

        output_items: List[Any] = []
        if output_text:
            output_items.append(TextPart(text=output_text))
        output_items.extend(tool_calls)
        citations = _extract_web_search_citations(raw)

        return LLMResponse(
            output_text=output_text or None,
            output_items=output_items,
            stop_reason=stop_reason,
            usage=usage,
            raw_provider_metadata=raw_metadata,
            citations=citations or None,
            # ADR-0064 R10: Reasoning for persistence + verbatim signed thinking blocks
            # for multi-turn replay (thinking blocks only appear when thinking is enabled).
            reasoning_content=thinking_text,
            reasoning_blocks=_extract_thinking_replay_blocks(raw),
        )

    def stream(self, request: LLMRequest) -> Iterator[LLMStreamEvent]:
        prepared = self._prepare_call(request, operation="stream")
        client = prepared.client
        params = prepared.params
        enable_thinking = prepared.enable_thinking
        apply_structured = prepared.apply_structured
        builtin_tool_names = prepared.builtin_tool_names
        start = time.perf_counter()

        # Best-effort streaming, from the SDK's events:
        # - text deltas, and thinking deltas when extended thinking is enabled
        # - each local tool call's progress while the model writes it
        # - completed tool calls by parsing the final message
        try:
            stream_kwargs: Dict[str, Any] = dict(params)
            if prepared.use_beta_messages:
                if prepared.beta_features:
                    stream_kwargs["betas"] = prepared.beta_features
                stream_cm = client.beta.messages.stream(**stream_kwargs)
            else:
                stream_cm = client.messages.stream(**stream_kwargs)
            with sdk_stream_scope(stream_cm) as stream:
                # ADR-0114: forced structured-output tool. Anthropic streams the tool
                # input as `input_json_delta` chunks; surface them as text deltas so the
                # consumer receives the (schema-shaped) JSON incrementally.
                if apply_structured:
                    emitted_any = False
                    for event in iter_sdk_stream(stream):
                        event_dict = _as_dict(event)
                        if event_dict.get("type") != "content_block_delta":
                            continue
                        delta = event_dict.get("delta", {})
                        if _anthropic_content_type(delta) == "input_json_delta":
                            partial = delta.get("partial_json", "") if isinstance(delta, dict) else ""
                            if partial:
                                emitted_any = True
                                yield TextDeltaEvent(text=str(partial))

                    final_msg = None
                    getter = getattr(stream, "get_final_message", None)
                    if callable(getter):
                        final_msg = await_sdk(getter())
                    raw_final = _as_dict(final_msg) if final_msg is not None else {}
                    if not emitted_any:
                        # Fallback: no deltas captured; emit the final tool input once.
                        _, final_tool_calls, _, _ = _parse_content_blocks(raw_final)
                        structured_text = _extract_forced_tool_json(final_tool_calls)
                        if structured_text:
                            yield TextDeltaEvent(text=structured_text)

                    usage = _parse_usage(raw_final)
                    if usage is not None:
                        yield UsageEvent(usage=usage)
                    _log_anthropic_refusal(raw_final, model_name=prepared.model_name, operation="stream")
                    observe_model_latency(self.provider, prepared.model_name, time.perf_counter() - start)
                    yield StopEvent(
                        reason=(
                            StopReason.SAFETY_FILTER
                            if raw_final.get("stop_reason") == "refusal"
                            else StopReason.NATURAL_STOP
                        )
                    )
                    return

                # Track if we're in a thinking block for streaming
                thinking_accumulated: List[str] = []

                # One pass over the stream's events: text, thinking (when enabled) and
                # the progress of each local tool call while the model writes it.
                # Server tools (``server_tool_use``) run at Anthropic and are not tracked.
                tool_call_by_index: Dict[Any, str] = {}
                for event in iter_sdk_stream(stream):
                    event_dict = _as_dict(event)
                    event_type = event_dict.get("type")
                    block = event_dict.get("content_block", {})
                    delta = event_dict.get("delta", {})
                    block_type = _anthropic_content_type(block)
                    delta_type = _anthropic_content_type(delta)
                    if enable_thinking:
                        logger.debug(
                            "anthropic_stream_event_metadata",
                            event_type=event_type,
                            content_block_type=block_type,
                            delta_type=delta_type,
                            thinking_delta_len=_anthropic_text_len(delta, "thinking"),
                            text_delta_len=_anthropic_text_len(delta, "text"),
                        )

                    if event_type == "content_block_start":
                        if block_type == "thinking":
                            logger.debug("anthropic_thinking_block_started", block_type=block_type)
                        elif block_type == "tool_use" and isinstance(block, dict) and block.get("id"):
                            call_id = str(block["id"])
                            tool_call_by_index[event_dict.get("index")] = call_id
                            raw_name = str(block.get("name") or "")
                            yield ToolCallDeltaEvent(
                                call_id=call_id,
                                tool_name=(
                                    inbound_tool_call_request(
                                        call_id=call_id, tool_name=raw_name, arguments_json="{}"
                                    ).tool_name
                                    if raw_name
                                    else None
                                ),
                                arguments_delta=None,
                            )
                    elif event_type == "content_block_delta":
                        if isinstance(delta, dict):
                            if delta_type == "thinking_delta":
                                thinking_text = delta.get("thinking", "")
                                if thinking_text:
                                    thinking_accumulated.append(thinking_text)
                                    logger.debug(
                                        "anthropic_thinking_delta_received",
                                        delta_len=len(thinking_text),
                                        accumulated_len=sum(len(chunk) for chunk in thinking_accumulated),
                                    )
                                    yield ThinkingEvent(text=thinking_text, is_complete=False)
                            elif delta_type == "text_delta":
                                text = delta.get("text", "")
                                if text:
                                    yield TextDeltaEvent(text=text)
                            elif delta_type == "input_json_delta":
                                fragment_call_id = tool_call_by_index.get(event_dict.get("index"))
                                partial = delta.get("partial_json", "")
                                if fragment_call_id and partial:
                                    yield ToolCallDeltaEvent(
                                        call_id=fragment_call_id, tool_name=None, arguments_delta=str(partial)
                                    )
                    elif event_type == "content_block_stop":
                        # Thinking block complete - emit final event if we had thinking
                        if thinking_accumulated:
                            logger.debug(
                                "anthropic_thinking_block_completed",
                                accumulated_len=sum(len(chunk) for chunk in thinking_accumulated),
                            )
                            yield ThinkingEvent(text="", is_complete=True)

                final_msg = None
                getter = getattr(stream, "get_final_message", None)
                if callable(getter):
                    final_msg = await_sdk(getter())

                raw_final = _as_dict(final_msg) if final_msg is not None else {}
                output_text, tool_calls, server_tool_calls, thinking_text = _parse_content_blocks(raw_final)
                if raw_final.get("stop_reason") in ("refusal", "schema_enforcement_failed"):
                    # A declined turn's tool_use blocks are partial; never hand them to execution.
                    tool_calls = []
                if enable_thinking:
                    logger.debug(
                        "anthropic_stream_final_message_metadata",
                        final_content_block_types=_anthropic_content_block_types(raw_final),
                        thinking_delta_count=len(thinking_accumulated),
                        streamed_thinking_len=sum(len(chunk) for chunk in thinking_accumulated),
                        has_final_thinking_text=bool(thinking_text),
                        final_thinking_text_len=len(thinking_text) if isinstance(thinking_text, str) else 0,
                    )

                # ADR-0064 R10: Deliver verbatim signed thinking blocks on a final
                # ThinkingEvent so orchestration persists them for multi-turn replay.
                if enable_thinking:
                    replay_blocks = _extract_thinking_replay_blocks(raw_final)
                    if replay_blocks:
                        yield ThinkingEvent(text="", is_complete=True, blocks=replay_blocks)

                # Emit ToolUseEvent for server-executed tools (observability only)
                provider_tool_events = _extract_provider_tool_use_events(raw_final, builtin_tool_names)
                for event in provider_tool_events:
                    yield event

                citations = _extract_web_search_citations(raw_final)
                if citations:
                    yield CitationsEvent(citations=citations)

                # Emit ToolCallCompleteEvent for server-executed tools (observability)
                # These have kind="provider" to indicate they were already executed by Anthropic
                for tc in server_tool_calls:
                    yield ToolCallCompleteEvent(
                        call_id=tc.call_id,
                        tool_name=tc.tool_name,
                        arguments_json=tc.arguments_json,
                        kind="provider",  # Server-executed, don't execute locally
                    )

                # Emit ToolCallCompleteEvent for local tool calls (need local execution)
                for tc in tool_calls:
                    yield ToolCallCompleteEvent(
                        call_id=tc.call_id,
                        tool_name=tc.tool_name,
                        arguments_json=tc.arguments_json,
                        kind=None,  # Local tool, needs execution
                    )

                usage = _parse_usage(raw_final)
                if usage is not None:
                    yield UsageEvent(usage=usage)

                # Only consider local tool_use blocks for stop_reason (not server_tool_use)
                _log_anthropic_refusal(raw_final, model_name=prepared.model_name, operation="stream")
                stop_reason = _stop_reason_to_canonical(raw_final.get("stop_reason"), has_tool_calls=bool(tool_calls))
                # The whole call, first byte to final message, as the other adapters time a stream.
                observe_model_latency(self.provider, prepared.model_name, time.perf_counter() - start)
                yield StopEvent(reason=stop_reason)
        except Exception as exc:
            logger.error("anthropic_stream_failed", error=str(exc), error_type=type(exc).__name__, exc_info=True)
            increment_model_errors(self.provider, prepared.model_name, type(exc).__name__)
            yield provider_error_event(exc, self.provider)
            yield StopEvent(reason=StopReason.ERROR)


__all__ = ["AnthropicMessagesAdapter", "_format_messages_for_anthropic"]

