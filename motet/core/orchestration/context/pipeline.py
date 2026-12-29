"""
Motet - Context Preparation Provider Pipeline

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-28

Description:
    Coordinates the ordered context preparation providers used by the
    prepare_context distributed command. The pipeline keeps provider ordering
    explicit so conversation history, memory recall, the Files section,
    the connected-device line, attachment content, token budgeting and the summary of the turns the
    budget leaves out can evolve independently. No stage retrieves file
    passages for the model: it searches and reads with tools.

Dependencies:
    - time for end-to-end pipeline timing
    - context provider modules for each preparation stage
    - context.types for provider protocol and shared state

Usage:
    state = run_context_pipeline(data=data, motet=motet, logger=logger)

Notes:
    - Providers run in-process inside the ``core.prepare_context`` command.
      The earlier-turns summary stage calls the extraction model
      (``core.model_inference``) when a long conversation's history start
      has moved past what its stored summary covers.
"""

from __future__ import annotations

import time
from typing import Any, Iterable, Optional

from .attachment_content import AttachmentContentProvider
from .conversation_history import ConversationHistoryProvider
from .device_context import DeviceContextProvider
from .earlier_summary import EarlierTurnsSummaryProvider
from .files_context import FilesContextProvider
from .memory_context import MemoryRecallProvider
from .token_budget import TokenBudgetProvider
from .types import ContextPipelineState, ContextProvider


DEFAULT_CONTEXT_PROVIDERS: tuple[ContextProvider, ...] = (
    ConversationHistoryProvider(),
    MemoryRecallProvider(),
    FilesContextProvider(),
    DeviceContextProvider(),
    AttachmentContentProvider(),
    TokenBudgetProvider(),
    EarlierTurnsSummaryProvider(),
)


def run_context_pipeline(
    *,
    data: Any,
    motet: Any,
    logger: Any,
    providers: Optional[Iterable[ContextProvider]] = None,
) -> ContextPipelineState:
    """Run context preparation providers in deterministic order."""

    start = time.perf_counter()
    state = ContextPipelineState(messages=list(data.messages))

    for provider in providers or DEFAULT_CONTEXT_PROVIDERS:
        state = provider.apply(state, data=data, motet=motet, logger=logger)

    state.timings["total_s"] = round(time.perf_counter() - start, 3)
    state.context_info["timings"] = state.timings
    return state
