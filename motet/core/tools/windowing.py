"""
Motet - Windowed Tool Reads

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-26

Description:
    What the tools that return one window of something longer share. Text
    readers (core.artifact_read, core.docs_read, core.device_file_read) return a
    character window; list tools (core.tools_list, core.commands_list)
    return a page of records sized so it fits the same budget. A window is at
    most one head-clip budget, so a page is exactly what the agentic loop
    keeps of a page-text observation, and it is delivered whole: the tool
    declares the window plus room for its footer as its observation
    ceiling and is never offloaded to a tool artifact. When the text goes
    on past the window, the observation ends with a footer naming the
    next offset, so the model pages instead of re-reading.

Dependencies:
    - motet.core.tools.observation_budget: the head budget a window is sized to

Usage:
    from motet.core.tools.windowing import (
        WINDOW_MAX_CHARS,
        char_window,
        paged_observation,
        windowed_presentation,
    )

    window = char_window(text, offset_chars=0, max_chars=None, default_max_chars=WINDOW_MAX_CHARS)
    result = {**window, "text": paged_observation("device_file_read", window)}
    registry.register(..., presentation=windowed_presentation())

    page, next_offset = budget_page(records, offset=0, limit=100)

Notes:
    - The loop shows the model a result's top-level ``text``; a windowed tool
      puts the window and its footer there. Its other fields keep the window
      arithmetic (offset_chars, returned_chars, total_chars, truncated,
      next_offset_chars) for programmatic callers.
    - The footer is never clipped: the ceiling is the window cap plus
      FOOTER_RESERVE_CHARS, and the footer is far shorter than that.
    - A list page stops before its records would pass the budget as the
      loop renders them (indented JSON), so a page is never clipped and its
      next_offset is true: None only when the list really ended.
"""

from __future__ import annotations

import json
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .observation_budget import HEAD_OBSERVATION_MAX_CHARS

#: The largest window one call returns: one head-clip budget.
WINDOW_MAX_CHARS = HEAD_OBSERVATION_MAX_CHARS

#: Room for the paging footer, so it is never clipped off the end.
FOOTER_RESERVE_CHARS = 256

#: Room a list page leaves for its envelope (status, total, offsets, notes).
PAGE_ENVELOPE_RESERVE_CHARS = 2_048

#: Indentation the loop's JSON rendering adds to each line of a record
#: nested in a result envelope (``{"result": {"items": [ {...} ]}}``).
_NESTED_INDENT_CHARS = 8


def windowed_presentation() -> Dict[str, Any]:
    """Presentation for a tool that returns one window: head, whole, never offloaded."""
    return {
        "observation_clip": "head",
        "observation_max_chars": WINDOW_MAX_CHARS + FOOTER_RESERVE_CHARS,
        "offload_result": False,
    }


def char_window(
    text: str,
    *,
    offset_chars: int,
    max_chars: Optional[int],
    default_max_chars: int,
    cap: int = WINDOW_MAX_CHARS,
) -> Dict[str, Any]:
    """One window of ``text`` and its arithmetic.

    ``max_chars`` None takes ``default_max_chars``; either is held to
    ``[1, cap]``. An offset past the end returns an empty final window.
    """
    total = len(text)
    offset = min(max(int(offset_chars or 0), 0), total)
    limit = default_max_chars if max_chars is None else max_chars
    limit = max(1, min(int(limit), cap))
    window = text[offset : offset + limit]
    next_offset = offset + len(window)
    truncated = next_offset < total
    return {
        "offset_chars": offset,
        "returned_chars": len(window),
        "total_chars": total,
        "truncated": truncated,
        "next_offset_chars": next_offset if truncated else None,
        "text": window,
    }


def _rendered_chars(record: Any) -> int:
    """Characters ``record`` takes in the loop's indented JSON of a result envelope."""
    rendered = json.dumps(record, indent=2, default=str)
    return len(rendered) + _NESTED_INDENT_CHARS * (rendered.count("\n") + 1) + 2


def budget_page(
    records: Sequence[Any],
    *,
    offset: int,
    limit: Optional[int],
    max_chars: int = WINDOW_MAX_CHARS - PAGE_ENVELOPE_RESERVE_CHARS,
) -> Tuple[List[Any], Optional[int]]:
    """``(page, next_offset)``: up to ``limit`` records from ``offset`` that fit ``max_chars``.

    A page always holds at least one record when any remain, so a single
    oversized record still makes progress. ``next_offset`` is None only when
    the page reaches the end of ``records``.
    """
    total = len(records)
    start = min(max(int(offset or 0), 0), total)
    end = total if limit is None else min(start + max(int(limit), 0), total)
    page: List[Any] = []
    used = 0
    for record in records[start:end]:
        size = _rendered_chars(record)
        if page and used + size > max_chars:
            break
        page.append(record)
        used += size
    next_offset = start + len(page)
    return page, (next_offset if next_offset < total else None)


def paged_observation(label: str, window: Mapping[str, Any]) -> str:
    """The window's text, with a footer naming the next offset when the text goes on."""
    text = str(window.get("text") or "")
    if not window.get("truncated"):
        return text
    offset = int(window.get("offset_chars") or 0)
    next_offset = offset + int(window.get("returned_chars") or 0)
    total = int(window.get("total_chars") or 0)
    return (
        f"{text}\n[{label} window: chars {offset}-{next_offset} of {total}; "
        f"continue with offset_chars={next_offset}]"
    )


__all__ = [
    "FOOTER_RESERVE_CHARS",
    "PAGE_ENVELOPE_RESERVE_CHARS",
    "WINDOW_MAX_CHARS",
    "budget_page",
    "char_window",
    "paged_observation",
    "windowed_presentation",
]
