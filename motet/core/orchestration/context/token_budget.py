"""
Motet - Token Budget Context Provider

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-25

Description:
    The last stage of the context preparation pipeline: it holds a
    conversation's history to the turn's history size, in tokens, and counts
    what the model receives. Every system message is kept (the agent's
    prompt, Motet's memory facts and Files, per-turn notes and protected
    client prompts: all belong to the turn being answered) and counts first.
    When the history does not fit, stored turns' large tool results (a
    sub-agent's, which it holds in full) are first replaced by short notes
    naming the saved copy, and the long texts in its calls' arguments are cut
    to their start, oldest first and at least
    ``SHRINK_BLOCK_SHARE`` of the size at a time, so which results are whole
    changes rarely. Past turns are then kept from the newest back, whole turns only, and the
    turn being answered is always kept. The cut moves in blocks of
    ``HISTORY_BLOCK_TURNS`` turns, so the start of the history a model sees
    stays the same between blocks and a provider's cached prefix stays
    valid; when fewer than twice that many past turns fit, the block is half
    of those that fit, so a small history size never empties the history.
    It also sanitizes tool-call spans the cut leaves orphaned and enforces
    the renderer's image limit. When the oldest kept turn is not the
    conversation's first, one system line before it says how many earlier
    turns there are and how to search them (``note_earlier_turns``).

    ``resolve_history_tokens`` gives a turn's history size: the smallest of
    the setting (``agent_turn`` passes the agent's ``history_tokens``, else
    the organization's memory-policy default, else ``MOTET_HISTORY_TOKENS``,
    100,000, held to the organization's ceiling), half the model's context
    window (``prompt_fit.context_window``: the catalog's, or a smaller window
    a provider's refusal named; 32,000 when none is known), 80% of the model's first price step, half the turn's
    prompt-token rail, and what half the turn's cost rail buys at the model's
    input or cache-write rate.

Dependencies:
    - time for provider timing metrics
    - message_history_sanitizer: post-budget tool-call sanitization (the provider adapters' rules)
    - context.types for shared pipeline state
    - motet.core.types: the skill content kinds the budget never trims
    - motet.core.models.registry: context windows and price steps (resolve_history_tokens)

Usage:
    tokens, limited_by = resolve_history_tokens(100_000, provider="anthropic", model="claude-haiku-5-5",
                                                max_prompt_tokens=500_000, max_cost_usd=2.50)
    state = TokenBudgetProvider().apply(state, data=data, motet=motet, logger=logger)

Notes:
    - A message's tokens are estimated as characters / 4 (its text, text
      parts, tool-call names and arguments) plus 4, and 1,600 for an image.
      The stage multiplies the estimate by ``data.token_ratio``, the turn's
      calibration against the provider's reported prompt tokens for the
      same model (1.0 when there is none); ``context_info["token_ratio"]``
      records it.
    - The size comes from ``data.max_context_tokens`` (``agent_turn`` sets it
      with ``resolve_history_tokens``), else ``MOTET_HISTORY_TOKENS``.
    - Blocks are counted from the first turn ``core.prepare_context`` loaded
      (the newest ``TURN_HISTORY_ENTRIES`` turns or more, from a start that
      moves in blocks of ``HISTORY_START_BLOCK``).
    - The earlier turns are counted from the oldest kept history message's
      ``TURN_SEQUENCE_KEY`` (its turn's sequence less one), whether the
      budget cut them or the history's start left them out. The line's
      ``metadata.source`` is ``earlier_turns``; it is Motet's authored text
      (``AUTHORED_PROMPT_KEY``), counted in ``token_count`` but not in
      ``system_messages_kept``, and ``context_info["earlier_turns"]`` holds
      the count.
    - ``context_info`` reports ``token_budget`` (the size), ``history_tokens``
      (estimated tokens kept), ``results_shortened``, ``turns_kept``, ``turns_dropped``,
      ``token_budget_dropped`` (messages cut, before the tool-call sanitizer),
      ``system_messages_kept`` and ``token_count`` (estimated tokens of
      everything prepared), which the long-conversation evaluation reads.
    - Image budgeting keeps the newest image parts first, because later turns
      are most likely to be relevant to the current request. The cap is the
      renderer's eight-image limit (``RequestContext.max_images``).
"""

from __future__ import annotations

import math
import time
from typing import Any, Dict, List, Optional, Tuple

from ...models.adapters.providers.message_history_sanitizer import sanitize_orphan_tool_call_messages
from ...types import (
    AGENT_SKILL_CATALOG_CONTENT_KIND, AGENT_SKILL_CONTENT_KIND, RUN_STEP_KEY, Message, is_inbox_message,
)
from .types import ContextPipelineState

# Matches the renderer's per-request image cap (RequestContext.max_images).
_RENDERER_MAX_IMAGES = 8

CHARS_PER_TOKEN = 4
MESSAGE_OVERHEAD_TOKENS = 4
IMAGE_TOKENS = 1_600
# Past turns are dropped this many at a time, so a cached prefix lasts this many turns.
HISTORY_BLOCK_TURNS = 20
# History for a model whose context window the catalog does not record (some local models take 32,000 tokens).
UNKNOWN_WINDOW_HISTORY_TOKENS = 32_000
MIN_HISTORY_TOKENS = 2_000
_PRICE_STEP_SHARE = 0.8
_RAIL_SHARE = 0.5
_SYSTEM_ROLES = ("system", "developer")
# Stored tool results are shortened at least this share of the history size at a time, so that which are whole
# changes rarely and a provider's cached prefix lasts.
SHRINK_BLOCK_SHARE = 0.4
#: ``metadata.source`` of the line that says how many earlier turns are left out.
EARLIER_TURNS_SOURCE = "earlier_turns"


def message_tokens(msg: Any) -> int:
    """Estimated tokens of one message: characters / 4 of its text and tool calls, plus images."""
    content = getattr(msg, "content", None) or ""
    chars = len(content)
    images = 0
    for part in getattr(msg, "content_parts", None) or []:
        kind = part.get("type") if isinstance(part, dict) else getattr(part, "type", None)
        if kind == "text":
            text = part.get("text") if isinstance(part, dict) else getattr(part, "text", None)
            if isinstance(text, str) and text != content:
                chars += len(text)
        elif kind == "media":
            images += 1
    for call in getattr(msg, "tool_calls_canonical", None) or []:
        chars += len(getattr(call, "tool_name", "") or "") + len(getattr(call, "arguments_json", "") or "")
    return chars // CHARS_PER_TOKEN + MESSAGE_OVERHEAD_TOKENS + images * IMAGE_TOKENS


def approx_tokens(messages: List[Any]) -> int:
    """Estimated tokens of ``messages`` (``message_tokens`` summed)."""
    return sum(message_tokens(msg) for msg in messages)


def resolve_history_tokens(setting: int, *, provider: Optional[str], model: Optional[str],
                           max_prompt_tokens: Optional[int] = None,
                           max_cost_usd: Optional[float] = None,
                           setting_label: str = "setting",
                           learned_window: Optional[int] = None) -> Tuple[int, str]:
    """The turn's history size in tokens and which limit set it.

    The smallest of ``setting`` (named ``setting_label``), half the model's
    context window (``prompt_fit.context_window``: the catalog's, a local
    model's ``n_ctx``, lowered to ``learned_window``, the window a
    provider's refusal named), 80% of its first price step, half the
    prompt-token rail and what half the cost rail buys; never under
    ``MIN_HISTORY_TOKENS``.
    """
    from ...models.registry import get_model_spec
    from .prompt_fit import context_window

    limits: List[Tuple[int, str]] = [(int(setting), setting_label)]
    spec = get_model_spec(provider, model) if provider and model else None
    window = context_window(provider, model, learned_window)
    limits.append((int(window) // 2, "context_window") if window else
                  (UNKNOWN_WINDOW_HISTORY_TOKENS, "context_window_unknown"))
    pricing = getattr(spec, "pricing", None) if spec is not None else None
    tiers = list(getattr(pricing, "prompt_tiers", None) or [])
    if tiers:
        step = min(int(tier.above_prompt_tokens) for tier in tiers)
        limits.append((int(step * _PRICE_STEP_SHARE), "price_step"))
    if max_prompt_tokens and max_prompt_tokens > 0:
        limits.append((int(max_prompt_tokens * _RAIL_SHARE), "max_prompt_tokens"))
    if max_cost_usd and max_cost_usd > 0 and pricing is not None and pricing.input_per_1k:
        per_1k = max(float(pricing.input_per_1k), float(pricing.cache_write_per_1k or 0))
        limits.append((int(max_cost_usd * _RAIL_SHARE / per_1k * 1000), "max_cost_usd"))
    tokens, limited_by = min(limits, key=lambda item: item[0])
    return max(tokens, MIN_HISTORY_TOKENS), limited_by


def _token_ratio(value: Any) -> float:
    """The turn's calibration ratio (``PrepareContextData.token_ratio``); 1.0 when it has none."""
    if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 < value <= 10:
        return float(value)
    return 1.0


def earlier_turns_text(earlier: int) -> str:
    """The line before the oldest kept turn: how many earlier turns there are and how to find them."""
    turns = "1 earlier turn is" if earlier == 1 else f"{earlier:,} earlier turns are"
    return (f"Earlier in this conversation: {turns} left out here to fit. "
            "When the user refers to something from them that is not here, look it up before you answer: call "
            "core.tool_call with tool_name \"core.conversation_search\" and parameters {\"query\": the user's "
            "question, \"include_current\": true}.")


def note_earlier_turns(messages: List[Any]) -> int:
    """Put the earlier-turns line before the oldest kept history turn; returns how many turns are left out.

    The oldest kept turn is the first message that carries ``TURN_SEQUENCE_KEY``
    (stored history only); the turns before it are its sequence less one. The
    count changes only when the history's start moves, so the line keeps a
    provider's cached prefix between blocks. A conversation whose first turn is
    kept, or with no stored history, gets no line.
    """
    from ...conversations.transcript_replay import TURN_SEQUENCE_KEY
    from ...types import AUTHORED_PROMPT_KEY, Message

    for index, msg in enumerate(messages):
        sequence = (getattr(msg, "metadata", None) or {}).get(TURN_SEQUENCE_KEY)
        if sequence is None or getattr(msg, "role", None) in _SYSTEM_ROLES:
            continue
        earlier = int(sequence) - 1
        if earlier > 0:
            messages.insert(index, Message(role="system", content=earlier_turns_text(earlier), metadata={
                "source": EARLIER_TURNS_SOURCE, AUTHORED_PROMPT_KEY: True}))
        return max(earlier, 0)
    return 0


def _turns(messages: List[Any]) -> List[List[Any]]:
    """Messages grouped into turns: a turn starts at each user message but one that joined it while it ran.

    Messages before the first user message join the first turn.
    """
    turns: List[List[Any]] = []
    for msg in messages:
        if (getattr(msg, "role", None) == "user" and not is_inbox_message(msg)) or not turns:
            turns.append([])
        turns[-1].append(msg)
    return turns


def _shorten_stored_results(turns: List[List[Any]], *, over: int, budget: int, ratio: float) -> Dict[int, Any]:
    """Shorten stored turns' large tool results and arguments, oldest first, until at least ``over`` tokens are freed.

    A result becomes a stub, and a sub-agent's call keeps the start of its long arguments. What is freed is
    rounded up to a whole ``SHRINK_BLOCK_SHARE`` of ``budget``. ``turns`` is changed in place;
    a message is replaced, never edited. Returns each replaced message's stub by the message's ``id``.
    """
    from ...conversations.transcript_replay import TURN_SEQUENCE_KEY
    from .prompt_fit import CLEAR_MIN_CHARS, CLEARED_KEY, is_large_output, left_out_arguments, left_out_output_text

    step = max(1, int(budget * SHRINK_BLOCK_SHARE))
    goal = math.ceil(over / step) * step
    freed = 0
    replaced: Dict[int, Any] = {}
    for turn in turns:
        for index, msg in enumerate(turn):
            if freed >= goal:
                return replaced
            metadata = getattr(msg, "metadata", None) or {}
            if TURN_SEQUENCE_KEY not in metadata:
                continue
            stub: Message
            calls = (getattr(msg, "tool_calls_canonical", None) or []) if metadata.get(RUN_STEP_KEY) else []
            if any(len(call.arguments_json) >= CLEAR_MIN_CHARS for call in calls):
                stub = msg.model_copy(update={"tool_calls_canonical": [
                    call if len(call.arguments_json) < CLEAR_MIN_CHARS else call.model_copy(
                        update={"arguments_json": left_out_arguments(call.arguments_json), "arguments": None})
                    for call in calls]})
            elif is_large_output(msg):
                stub = msg.model_copy(update={"content": left_out_output_text(msg), "content_parts": None,
                                              "metadata": {**metadata, CLEARED_KEY: True}})
            else:
                continue
            freed += int((message_tokens(msg) - message_tokens(stub)) * ratio)
            turn[index] = stub
            replaced[id(msg)] = stub
    return replaced


class TokenBudgetProvider:
    """Apply context token budget and final token accounting."""

    name = "token_budget"

    def apply(
        self,
        state: ContextPipelineState,
        *,
        data: Any,
        motet: Any,
        logger: Any,
    ) -> ContextPipelineState:
        t0 = time.perf_counter()
        cfg = getattr(getattr(motet, "stack", None), "config", None)
        ratio = _token_ratio(getattr(data, "token_ratio", None))
        budget = 0
        try:
            if data.max_context_tokens is not None:
                budget = int(data.max_context_tokens)
            else:
                budget = int(getattr(cfg, "history_tokens", 0) or 0)
        except (TypeError, ValueError):
            logger.warning("prepare_context_history_tokens_invalid", conversation_id=motet.conversation_id,
                           max_context_tokens=getattr(data, "max_context_tokens", None))
            budget = 0

        if budget > 0:
            from motet.core.agents.prompt_policy import is_prompt_policy_protected

            protected_kinds = {AGENT_SKILL_CONTENT_KIND, AGENT_SKILL_CATALOG_CONTENT_KIND}

            def _kept_always(msg: Any) -> bool:
                return (getattr(msg, "role", None) in _SYSTEM_ROLES
                        or (getattr(msg, "metadata", None) or {}).get("content_kind") in protected_kinds
                        or is_prompt_policy_protected(msg))

            always = [msg for msg in state.messages if _kept_always(msg)]
            turns = _turns([msg for msg in state.messages if not _kept_always(msg)])
            fixed = int(approx_tokens(always) * ratio)
            turn_tokens = [int(approx_tokens(turn) * ratio) for turn in turns]
            history = sum(turn_tokens)
            shortened: Dict[int, Any] = {}
            if fixed + history > budget:
                shortened = _shorten_stored_results(turns, over=fixed + history - budget, budget=budget, ratio=ratio)
                if shortened:
                    state.messages = [shortened.get(id(msg), msg) for msg in state.messages]
                    turn_tokens = [int(approx_tokens(turn) * ratio) for turn in turns]
                    history = sum(turn_tokens)
            state.context_info["results_shortened"] = len(shortened)
            dropped_turns = 0
            while dropped_turns < len(turns) - 1 and fixed + history > budget:
                history -= turn_tokens[dropped_turns]
                dropped_turns += 1
            if dropped_turns:
                # A block never costs more than half the turns that fit, so a small size keeps some history.
                block = max(1, min(HISTORY_BLOCK_TURNS, (len(turns) - dropped_turns - 1) // 2))
                dropped_turns = min(math.ceil(dropped_turns / block) * block, len(turns) - 1)
            cut_ids = {id(msg) for turn in turns[:dropped_turns] for msg in turn}
            before = len(state.messages)
            state.messages = [msg for msg in state.messages if id(msg) not in cut_ids]
            state.context_info["token_budget_dropped"] = before - len(state.messages)
            state.context_info["turns_kept"] = len(turns) - dropped_turns
            state.context_info["turns_dropped"] = dropped_turns
            state.context_info["history_tokens"] = fixed + sum(turn_tokens[dropped_turns:])
            state.messages, budget_sanitize_stats = sanitize_orphan_tool_call_messages(state.messages)
            if budget_sanitize_stats["removed_assistant_calls"] > 0 or budget_sanitize_stats["removed_tool_messages"] > 0:
                logger.warning(
                    "prepare_context_orphan_tool_calls_pruned_after_budgeting",
                    conversation_id=motet.conversation_id,
                    removed_assistant_calls=budget_sanitize_stats["removed_assistant_calls"],
                    removed_tool_messages=budget_sanitize_stats["removed_tool_messages"],
                )
            state.context_info["token_budget"] = budget
            state.context_info["token_budget_applied"] = True
        else:
            state.context_info["token_budget_applied"] = False

        self._apply_image_budget(state, motet=motet, logger=logger)
        state.context_info["system_messages_kept"] = sum(
            1 for msg in state.messages if getattr(msg, "role", None) in _SYSTEM_ROLES)
        state.context_info["earlier_turns"] = note_earlier_turns(state.messages)
        state.context_info["token_count"] = int(approx_tokens(state.messages) * ratio)
        state.context_info["token_ratio"] = ratio
        state.timings["token_budgeting_s"] = round(time.perf_counter() - t0, 3)
        return state

    def _apply_image_budget(
        self,
        state: ContextPipelineState,
        *,
        motet: Any,
        logger: Any,
    ) -> None:
        max_images = _RENDERER_MAX_IMAGES
        image_refs = self._collect_image_refs(state.messages)
        image_count = len(image_refs)

        if image_count <= max_images:
            state.context_info["image_count"] = image_count
            state.context_info["image_budget_applied"] = False
            state.context_info["max_images"] = max_images
            return

        keep_ids = {part_id for part_id, _msg_idx in image_refs[-max_images:]} if max_images > 0 else set()
        removed = 0
        for msg in state.messages:
            parts = getattr(msg, "content_parts", None) or []
            if not parts:
                continue
            filtered_parts: List[Any] = []
            changed = False
            for part in parts:
                if self._is_image_part(part) and id(part) not in keep_ids:
                    removed += 1
                    changed = True
                    continue
                filtered_parts.append(part)
            if changed:
                msg.content_parts = filtered_parts  # type: ignore[attr-defined]

        state.context_info["image_count"] = image_count - removed
        state.context_info["image_budget_applied"] = True
        state.context_info["image_parts_pruned"] = removed
        state.context_info["max_images"] = max_images
        logger.info(
            "prepare_context_image_budget_applied",
            conversation_id=getattr(motet, "conversation_id", None),
            original_image_count=image_count,
            retained_image_count=image_count - removed,
            removed_image_count=removed,
            max_images=max_images,
        )

    def _collect_image_refs(self, messages: List[Any]) -> List[tuple[int, int]]:
        refs: List[tuple[int, int]] = []
        for msg_idx, msg in enumerate(messages):
            for part in getattr(msg, "content_parts", None) or []:
                if self._is_image_part(part):
                    refs.append((id(part), msg_idx))
        return refs

    def _is_image_part(self, part: Any) -> bool:
        part_type = getattr(part, "type", None) if not isinstance(part, dict) else part.get("type")
        if part_type != "media":
            return False
        media_type = getattr(part, "media_type", None) if not isinstance(part, dict) else part.get("media_type")
        return media_type == "image"
