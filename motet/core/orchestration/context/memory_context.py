"""
Motet - Memory Recall Context Provider

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-22

Description:
    Implements long-term memory recall for the context preparation pipeline.
    The provider derives a query from the latest user message and asks the
    memory manager for the turn's facts (``MemoryManager.recall_for_turn``):
    the principal's and the project's current facts that match, never
    filtered by the current conversation, plus their pinned facts and,
    first, their standing instructions, each under its own budget. A question about the past ("Where did I live
    before?") also gets the facts the injected ones replaced, as
    "previously" lines. It injects them as one labelled block before
    artifact providers run and records what it injected. Turns with no user
    text skip recall (same empty-query rule as artifact RAG).

Dependencies:
    - time for provider timing metrics
    - context.types for shared pipeline state
    - MemoryManager (through ``motet.memory``): ``recall_for_turn`` and
      ``inject_fact_block``

Usage:
    state = MemoryRecallProvider().apply(state, data=data, motet=motet, logger=logger)

Notes:
    - Retrieval keeps keyword matches with coverage >= 0.5 and vector hits
      with cosine similarity >= 0.30 (``motet.core.memory.constants``); at
      most 8 recalled facts in about 600 tokens, plus up to 5 pinned facts
      in 200, are injected (``FACTS_PER_TURN``, ``FACT_TOKENS_PER_TURN``,
      ``PINNED_*``). A weak match (the best fact clearing 0.30 scores
      under 0.35 fused: broad, combined and indirect questions) admits
      facts down to cosine 0.20, at most 12 (``WEAK_MATCH_*``).
    - The block labels each fact: stated, confirmed and project facts are
      true; inferred ones are marked unconfirmed (``motet.core.memory.facts``).
    - A question about the past (English cues, ``asks_about_past``) adds up
      to 4 replaced facts in about 150 tokens (``HISTORY_*``), each under
      the current fact that replaced it; other turns are unchanged.
    - ``context_info["memory_items"]`` lists the injected facts
      (instructions, recalled, pinned, then replaced); ``memory_instructions``,
      ``memory_pinned`` and ``memory_history`` count the instructions,
      the pinned and the replaced ones, ``memory_weak_match`` says whether
      the lower floor applied, and ``memory_injected_tokens`` is the
      block's size.
    - Missing or blank user text sets context_info memory_recall_skipped=empty_query
      and does not call recall. A context without a memory manager sets
      memory_recall_skipped=no_memory.
    - A recall failure (for example a missing tenant vector index) is logged
      as ``memory_recall_context_failed`` and recorded in context_info
      ``memory_error`` / ``memory_error_type``; the turn continues without
      recalled memory.
"""

from __future__ import annotations

import time
from typing import Any

from motet.core.types import is_from_agent

from .types import ContextPipelineState



def _user_recall_query(messages: list[Any]) -> str:
    """Latest user text, stripped. Empty when there is no user message."""
    last_user = next(
        (msg for msg in reversed(messages) if getattr(msg, "role", None) == "user" and not is_from_agent(msg)),
        None,
    )
    if last_user is None:
        return ""
    content = getattr(last_user, "content", None)
    if not isinstance(content, str):
        return ""
    return content.strip()


class MemoryRecallProvider:
    """Retrieve and inject the principal's relevant long-term memory."""

    name = "memory_recall"

    def apply(
        self,
        state: ContextPipelineState,
        *,
        data: Any,
        motet: Any,
        logger: Any,
    ) -> ContextPipelineState:
        if not data.include_memory_recall:
            return state

        query = _user_recall_query(state.messages)
        if not query:
            state.context_info["memory_recall_skipped"] = "empty_query"
            state.context_info.setdefault("memory_items", [])
            return state

        memory = getattr(motet, "memory", None)
        if memory is None:
            state.context_info["memory_recall_skipped"] = "no_memory"
            state.context_info.setdefault("memory_items", [])
            return state

        try:
            t0 = time.perf_counter()
            recall = memory.recall_for_turn(query, motet_context=motet)
            history = list(recall.get("history") or [])
            injected = [*recall["instructions"], *recall["recalled"], *recall["pinned"], *history]
            state.context_info["memory_items"] = [item.model_dump(mode="json") for item in injected]
            state.context_info["memory_pinned"] = len(recall["pinned"])
            state.context_info["memory_instructions"] = len(recall["instructions"])
            state.context_info["memory_history"] = len(history)
            state.context_info["memory_weak_match"] = bool(recall.get("weak_match"))
            state.context_info["memory_injected_tokens"] = recall["tokens"] if recall["block"] else 0
            state.messages = memory.inject_fact_block(state.messages, recall["block"])
            state.timings["memory_recall_s"] = round(time.perf_counter() - t0, 3)
        except Exception as e:
            # Memory is turn enrichment: the turn runs without it, and the
            # failure is logged and recorded rather than read as "no memories".
            logger.error(
                "memory_recall_context_failed",
                conversation_id=getattr(motet, "conversation_id", None),
                tenant_id=getattr(motet, "tenant_id", None),
                error=str(e),
                error_type=type(e).__name__,
                exc_info=True,
            )
            state.context_info["memory_error"] = str(e)
            state.context_info["memory_error_type"] = type(e).__name__

        return state
