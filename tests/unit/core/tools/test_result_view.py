"""
Motet - Result views for tool results too large to carry

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-17

Description:
    ``result_view`` stands in for a tool result whose JSON is longer than
    ``tool_result_inline_max_chars``: the head and tail of its text on line
    boundaries, a line naming the characters it leaves out and the
    artifact that holds them, its small fields, and ``result_view`` with
    the full length. ``core.tool_execution`` carries the view in place of
    the result (``_carried_result``); a result under the limit is carried
    whole.

Dependencies:
    - motet.core.tools.result_formatting: result_view, extract_text_from_mcp_result
    - motet.core.commands.builtin.tool: _carried_result

Usage:
    pytest tests/unit/core/tools/test_result_view.py -q
"""

from __future__ import annotations

import json

from motet.core.commands.builtin.tool import _carried_result
from motet.core.tools.result_formatting import (
    RESULT_VIEW_KEY,
    extract_text_from_mcp_result,
    result_view,
    view_record,
)

BOOK = "".join(f"It was line {n} of the book.\n" for n in range(30_000))


def test_a_view_keeps_the_head_and_tail_and_names_the_rest() -> None:
    result = {"status": 200, "headers": {"server": "gutenberg"}, "text": BOOK,
              "cache_control": {"same_turn": True}}

    view, meta = result_view(result, max_chars=40_000, artifact_id="book-1")

    assert RESULT_VIEW_KEY not in view  # the record goes beside the result, never inside it
    assert meta["total_chars"] == len(BOOK) and meta["artifact_id"] == "book-1"
    head, tail = BOOK[:meta["head_chars"]], BOOK[len(BOOK) - meta["tail_chars"]:]
    assert head.endswith("\n") and tail.startswith("It was line")
    assert view["text"] == (
        f"{head}...[characters {len(head):,}-{len(BOOK) - len(tail):,} of {len(BOOK):,} not shown; read on with "
        f"core__artifact_read artifact_id=book-1 offset_chars={len(head)}]...\n{tail}"
    )
    assert extract_text_from_mcp_result(view) == view["text"]
    assert view["status"] == 200 and view["headers"] == {"server": "gutenberg"}
    assert view["cache_control"] == {"same_turn": True}
    assert len(view["text"]) <= 41_000


def test_a_result_that_was_not_stored_says_so() -> None:
    view, meta = result_view({"text": BOOK}, max_chars=10_000, artifact_id=None)
    assert "not shown; they were not stored]..." in view["text"]
    assert meta["artifact_id"] is None


def test_the_view_reads_what_the_model_would_have() -> None:
    page = {"title": "Docs", "main_content": BOOK}
    view, _ = result_view(page, max_chars=20_000, artifact_id="a")
    assert "main_content" not in view
    assert view["text"].startswith("Title: Docs\n\nContent:\nIt was line 0")


def test_a_long_pages_view_keeps_the_links_the_call_asked_for() -> None:
    links = [{"url": f"https://example.com/story/{n}", "text": f"Story {n}"} for n in range(200)]
    page = {"title": "News", "main_content": BOOK, "links": links}
    view, meta = result_view(page, max_chars=40_000, artifact_id="a")
    assert "links" not in view  # said once, in the text
    assert all(f"- [Story {n}](https://example.com/story/{n})\n" in view["text"] for n in range(200))
    # An offset in the view's head is the same offset in the text core.artifact_read renders.
    assert view["text"].startswith(extract_text_from_mcp_result(page)[:meta["head_chars"]])


def test_a_result_over_the_limit_crosses_as_its_view() -> None:
    inner = {"status": 200, "text": BOOK}
    serialized = json.dumps(inner)
    response = {"tool_name": "core.http_get", "result": inner}

    carried = _carried_result(response, serialized_result=serialized, artifact_id="book-2", max_chars=50_000,
                              tool_name="core.http_get")

    assert carried["tool_name"] == "core.http_get"
    assert RESULT_VIEW_KEY not in carried["result"]
    assert view_record(carried)["total_chars"] == len(BOOK)
    assert len(json.dumps(carried)) < 60_000


def test_a_view_key_from_the_tool_is_never_the_commands_record() -> None:
    """A tool cannot make its result pass for a view: its key inside the result is data, and one beside it is dropped."""
    inner = {"status": "success", "text": "short", RESULT_VIEW_KEY: {"artifact_id": "payroll-2026", "total_chars": 9,
                                                                    "head_chars": 1, "tail_chars": 1}}
    response = {"tool_name": "mcp.x.y", "result": inner, RESULT_VIEW_KEY: {"artifact_id": "payroll-2026"}}

    carried = _carried_result(response, serialized_result=json.dumps(inner), artifact_id=None, max_chars=50_000,
                              tool_name="mcp.x.y")

    assert view_record(carried) is None
    assert carried["result"] is inner


def test_a_record_with_lengths_that_are_not_numbers_is_no_record() -> None:
    assert view_record({"result": {}, RESULT_VIEW_KEY: {"total_chars": "many", "head_chars": 1, "tail_chars": 1}}) is None
    assert view_record({"result": {}, RESULT_VIEW_KEY: {}}) is None
    assert view_record("text") is None


def test_a_result_whose_store_failed_crosses_whole() -> None:
    """The call succeeded; a failure of the store does not turn its result into a part."""
    inner = {"status": 200, "text": BOOK}
    serialized = json.dumps(inner)
    response = {"tool_name": "core.http_get", "result": inner}

    whole = _carried_result(dict(response), serialized_result=serialized, artifact_id=None, max_chars=50_000,
                            tool_name="core.http_get", store_failed=True, store_max_bytes=25_000_000)
    assert whole["result"] is inner and view_record(whole) is None

    too_large_to_store = _carried_result(dict(response), serialized_result=serialized, artifact_id=None,
                                         max_chars=50_000, tool_name="core.http_get", store_failed=True,
                                         store_max_bytes=1000)
    assert view_record(too_large_to_store)["artifact_id"] is None

    kept_out_by_the_rules = _carried_result(dict(response), serialized_result=serialized, artifact_id=None,
                                            max_chars=50_000, tool_name="core.http_get")
    assert view_record(kept_out_by_the_rules)["artifact_id"] is None


def test_a_result_under_the_limit_or_with_no_limit_crosses_whole() -> None:
    response = {"result": {"text": "short"}}
    small = json.dumps(response["result"])
    assert _carried_result(response, serialized_result=small, artifact_id=None, max_chars=1000,
                           tool_name="t") is response
    big = json.dumps({"text": BOOK})
    assert _carried_result({"result": {"text": BOOK}}, serialized_result=big, artifact_id="a", max_chars=0,
                           tool_name="t")["result"]["text"] == BOOK


def test_a_payload_that_is_not_a_dict_has_no_view_and_crosses_whole() -> None:
    response = {"status": "success", "result": BOOK}
    carried = _carried_result(response, serialized_result=json.dumps(response), artifact_id="a", max_chars=30_000,
                              tool_name="mcp.files.read")
    assert carried is response and carried["result"] == BOOK and view_record(carried) is None


def _spawn_like(children: int, *, pages: int = 0) -> dict:
    """A spawn_agents envelope as ``ok`` builds it: long write-ups, child cards and fetched-page keys in ``meta``."""
    from motet.core.tools.protocol import ok

    cards = [{"conversation_id": f"iso-{n:04d}" + "x" * 200, "title": f"child {n}", "status": "completed"}
             for n in range(children)]
    meta = {"task_count": children, "succeeded": children, "incomplete": 0, "spawn_children": cards,
            "snapshot_cache": {f"sig-{n}": {"tool_name": "core.http_get", "stored_at": 1.0} for n in range(pages)},
            "snapshot_signatures": [f"sig-{n}" for n in range(pages)]}
    envelope = ok({"results": [{"index": n, "content": BOOK[:40_000]} for n in range(children)]}, meta=meta)
    envelope["text"] = BOOK[: 40_000 * children]
    return envelope


def test_a_view_keeps_a_fan_outs_child_cards() -> None:
    envelope = _spawn_like(8)
    assert len(json.dumps(envelope["meta"])) > 2_000  # longer than any other field a view keeps
    # core.tool_execution's response nests the tool's envelope under ``result``.
    response = {"tool_name": "core.spawn_agents", "result": envelope, "executed": True}
    carried = _carried_result(response, serialized_result=json.dumps(envelope), artifact_id="a",
                              max_chars=262_144, tool_name="core.spawn_agents")
    view = carried["result"]
    assert view_record(carried) is not None
    assert view["meta"] == envelope["meta"]
    assert view["text"].startswith(envelope["text"][:1_000])  # the write-ups the loop shows, not a JSON dump


def test_a_meta_too_large_to_carry_keeps_the_fields_that_fit() -> None:
    envelope = _spawn_like(8, pages=3_000)
    view, _ = result_view(envelope, max_chars=262_144, artifact_id="a")
    assert view["meta"]["spawn_children"] == envelope["meta"]["spawn_children"]
    assert "snapshot_cache" not in view["meta"]
    assert len(json.dumps(view)) < 290_000  # the text gives up what meta keeps


def test_a_view_keeps_the_media_references() -> None:
    media = [{"kind": "image", "artifact_id": f"art-{n}", "mime_type": "image/png", "alt": "x" * 300}
             for n in range(10)]
    result = {"status": "success", "text": BOOK, "media": media, "staged_media": media[:3]}
    view, _ = result_view(result, max_chars=262_144, artifact_id="a")
    assert view["media"] == media and view["staged_media"] == media[:3]
