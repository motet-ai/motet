"""
Motet - Windowed Tool Read Helper Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-09-30

Description:
    The shared helpers behind every windowed tool: a character window and
    its paging footer for the text readers, and a list page sized to the
    observation budget for the list tools. A list page never passes the
    budget as the loop renders it, always makes progress, and reports a
    next_offset that is None only at the real end.

Dependencies:
    - motet.core.tools.windowing: char_window, paged_observation, budget_page
    - motet.core.tools.result_formatting: the loop's rendering of a result

Usage:
    pytest tests/unit/core/tools/test_windowing.py -q
"""

from __future__ import annotations

from motet.core.tools.protocol import ok
from motet.core.tools.result_formatting import extract_text_from_mcp_result
from motet.core.tools.windowing import (
    WINDOW_MAX_CHARS,
    budget_page,
    char_window,
    paged_observation,
    windowed_presentation,
)


def test_char_window_holds_max_chars_to_the_cap() -> None:
    text = "x" * (WINDOW_MAX_CHARS * 2)
    window = char_window(text, offset_chars=0, max_chars=WINDOW_MAX_CHARS * 5, default_max_chars=10)
    assert window["returned_chars"] == WINDOW_MAX_CHARS
    assert window["next_offset_chars"] == WINDOW_MAX_CHARS
    assert char_window("abc", offset_chars=99, max_chars=None, default_max_chars=10)["text"] == ""


def test_footer_only_when_the_text_goes_on() -> None:
    done = char_window("abc", offset_chars=0, max_chars=None, default_max_chars=10)
    assert paged_observation("t", done) == "abc"
    more = char_window("abcdef", offset_chars=1, max_chars=2, default_max_chars=10)
    assert paged_observation("t", more) == "bc\n[t window: chars 1-3 of 6; continue with offset_chars=3]"


def test_windowed_presentation_leaves_room_for_the_footer() -> None:
    presentation = windowed_presentation()
    assert presentation["observation_clip"] == "head" and presentation["offload_result"] is False
    assert presentation["observation_max_chars"] > WINDOW_MAX_CHARS


def _records(count: int, width: int) -> list:
    return [{"name": f"tool_{i}", "description": "d" * width} for i in range(count)]


def test_a_list_page_fits_the_budget_as_the_loop_renders_it() -> None:
    records = _records(500, 400)
    page, next_offset = budget_page(records, offset=0, limit=500)
    rendered = extract_text_from_mcp_result(ok({"tools": page, "total": 500, "next_offset": next_offset}))
    assert len(rendered) <= WINDOW_MAX_CHARS
    assert 0 < len(page) < 500 and next_offset == len(page)


def test_paging_reaches_every_record_once() -> None:
    records = _records(300, 300)
    seen, offset = [], 0
    while offset is not None:
        page, offset = budget_page(records, offset=offset, limit=None)
        seen.extend(page)
    assert seen == records


def test_a_page_always_makes_progress_and_ends_with_none() -> None:
    page, next_offset = budget_page([{"blob": "z" * 100}, {"blob": "y"}], offset=0, limit=10, max_chars=10)
    assert len(page) == 1 and next_offset == 1  # one oversized record still makes progress
    page, next_offset = budget_page([{"a": 1}, {"b": 2}], offset=0, limit=10)
    assert len(page) == 2 and next_offset is None
    page, next_offset = budget_page([{"a": 1}, {"b": 2}], offset=0, limit=1)
    assert len(page) == 1 and next_offset == 1  # the limit, not the budget, ended this page
    assert budget_page([{"a": 1}], offset=5, limit=10) == ([], None)
