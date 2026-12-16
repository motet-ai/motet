"""
Motet - Agentic loop observation clipping tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-06

Description:
    Unit tests for clip_observation (loop_observations): tool messages must be
    clipped to a bounded size before entering LLM conversation history.
    Clip side comes from RegisteredTool.presentation.observation_clip
    (head or tail; default head, tail declared by the shell tools). Tail
    prefers the output end. Head keeps the article start. A cut lands on a
    line boundary, and its marker names the characters cut and, when the
    result is stored, the core.artifact_read offset that reads on; offsets
    count in the result text, past the Sources block and across a stored
    view's missing middle. Catalog fetches through core.tool_call unwrap to
    the target name before reading presentation. A tool that declares
    presentation.observation_max_chars owns its ceiling: core.artifact_read
    delivers a whole window and never invites a re-read of itself.

Usage:
    pytest tests/unit/core/test_agentic_loop_observation_clip.py -q
"""

from __future__ import annotations

import pytest

from types import SimpleNamespace

from motet.core.reasoning.react.loop_execution import _get_presentation_for_tool
from motet.core.reasoning.react.loop_observations import (
    _SNAPSHOT_OBSERVATION_MAX_CHARS,
    _TOOL_OBSERVATION_MAX_CHARS,
    clip_observation,
    observation_clip_from_presentation,
    observation_limit_from_presentation,
    dispatched_tool_name,
)
from motet.core.tools.builtin import register_all_builtin_tools
from motet.core.tools.builtin.artifact_read import register as register_artifact_read
from motet.core.tools.builtin.http_get import register as register_http_get
from motet.core.tools.builtin.http_get_browser import register_browser
from motet.core.tools.builtin.tools_list import register as register_tools_list
from motet.core.tools.builtin.web_search import register as register_web_search
from motet.core.tools.registry import ToolRegistry
from motet.core.tools.windowing import (
    FOOTER_RESERVE_CHARS,
    WINDOW_MAX_CHARS,
    char_window,
    paged_observation,
    windowed_presentation,
)


def test_short_observation_unchanged() -> None:
    assert clip_observation("all good") == "all good"


def test_clip_prefers_tail_with_summary() -> None:
    head = "x" * 100_000
    summary = "===== 2344 passed, 61 skipped in 89.92s ====="
    clipped = clip_observation(head + "\n" + summary, limit=4096, observation_clip="tail")
    assert len(clipped) <= 4096
    assert "2344 passed" in clipped
    assert "not shown" in clipped


def test_clip_default_limit_bounded() -> None:
    text = "y" * (_SNAPSHOT_OBSERVATION_MAX_CHARS * 3)
    assert len(clip_observation(text)) <= _SNAPSHOT_OBSERVATION_MAX_CHARS  # head, the default side
    assert len(clip_observation(text, observation_clip="tail")) <= _TOOL_OBSERVATION_MAX_CHARS


def test_clip_nonpositive_limit_disables() -> None:
    text = "z" * 100_000
    assert clip_observation(text, limit=-1) == text


def test_clip_appends_artifact_pointer_when_truncated() -> None:
    text = "y" * 20_000
    clipped = clip_observation(text, limit=4096, artifact_id="art-123", observation_clip="tail")
    assert len(clipped) <= 4096
    assert "artifact_id=art-123" in clipped
    assert "not shown" in clipped
    # The model's tool list shows wire names, so the pointer names that form.
    assert "core__artifact_read" in clipped
    assert "core.artifact_read" not in clipped


def test_head_clip_prefers_article_start() -> None:
    article = "Aurora Serverless v2 pricing starts at $0.12 per ACU-hour.\n"
    body = "paragraph " * 4000
    footer = "\nRelated links cookie settings privacy"
    clipped = clip_observation(
        article + body + footer,
        limit=4096,
        observation_clip="head",
    )
    assert len(clipped) <= 4096
    assert clipped.startswith("Aurora Serverless v2 pricing")
    assert "cookie settings privacy" not in clipped
    assert "not shown" in clipped


def test_head_default_budget_keeps_more_than_tail() -> None:
    text = "A" * (_SNAPSHOT_OBSERVATION_MAX_CHARS + 8_000)
    cli = clip_observation(text, observation_clip="tail")
    snap = clip_observation(text)  # head, the default side
    assert len(cli) <= _TOOL_OBSERVATION_MAX_CHARS
    assert len(snap) <= _SNAPSHOT_OBSERVATION_MAX_CHARS
    assert len(snap) > len(cli)
    assert snap.startswith("A" * 100)


def test_a_head_cut_names_the_offset_to_read_on_from() -> None:
    text = "".join(f"line {n} of the page\n" for n in range(10_000))
    clipped = clip_observation(text, limit=4096, artifact_id="art-1", observation_clip="head")
    head, marker = clipped.rsplit("\n", 1)
    assert len(clipped) <= 4096
    assert head.endswith("of the page")  # cut after a whole line
    offset = len(head) + 1
    assert text[:offset] == head + "\n"
    assert marker == (
        f"...[characters {offset:,}-{len(text):,} of {len(text):,} not shown; "
        f"read on with core__artifact_read artifact_id=art-1 offset_chars={offset}]..."
    )


def test_a_tail_cut_names_the_gap_and_keeps_whole_lines() -> None:
    text = "".join(f"line {n}\n" for n in range(20_000))
    clipped = clip_observation(text, limit=2000, artifact_id="art-2", observation_clip="tail")
    head, marker, tail = clipped.split("\n...[", 1)[0], *clipped.split("\n...[", 1)[1].split("]...\n", 1)
    assert len(clipped) <= 2000
    assert text.startswith(head) and text.endswith(tail) and tail.startswith("line ")
    gap_end = len(text) - len(tail)
    assert marker == (
        f"characters {len(head) + 1:,}-{gap_end:,} of {len(text):,} not shown; "
        f"read on with core__artifact_read artifact_id=art-2 offset_chars={len(head) + 1}"
    )


def test_a_result_that_was_not_stored_says_so() -> None:
    clipped = clip_observation("x\n" * 50_000, limit=4096)
    assert clipped.endswith("not shown; they were not stored]...")
    assert "artifact_read" not in clipped


def test_offsets_skip_the_sources_block() -> None:
    sources = "Sources:\n- A page <https://example.com>\n\n"
    body = "".join(f"row {n}\n" for n in range(20_000))
    clipped = clip_observation(sources + body, limit=4096, artifact_id="a", prefix_chars=len(sources))
    shown = clipped.rsplit("\n", 1)[0] + "\n"
    offset = len(shown) - len(sources)
    assert body[:offset] == shown[len(sources):]
    assert clipped.endswith(f"offset_chars={offset}]...")
    assert f"of {len(body):,} not shown" in clipped


def test_a_stored_view_is_cut_in_the_full_results_offsets() -> None:
    from motet.core.tools.result_formatting import result_view

    full = "".join(f"chapter line {n}\n" for n in range(40_000))
    view, record = result_view({"status": 200, "text": full}, max_chars=100_000, artifact_id="big")
    assert record["total_chars"] == len(full)
    ends = {"total_chars": len(full), "head_chars": record["head_chars"], "tail_chars": record["tail_chars"]}
    head_clip = clip_observation(view["text"], artifact_id="big", **ends)
    shown = head_clip.rsplit("\n", 1)[0] + "\n"
    assert full.startswith(shown)
    assert head_clip.endswith(f"of {len(full):,} not shown; read on with core__artifact_read artifact_id=big "
                              f"offset_chars={len(shown)}]...")
    tail_clip = clip_observation(view["text"], artifact_id="big", observation_clip="tail", **ends)
    tail = tail_clip.split("]...\n", 1)[1]
    assert full.endswith(tail)
    assert f"-{len(full) - len(tail):,} of {len(full):,} not shown" in tail_clip


@pytest.mark.parametrize("limit", [250_000, 5_000_000])
@pytest.mark.parametrize("side", ["head", "tail"])
def test_a_clip_larger_than_the_view_stays_inside_the_ends_the_view_holds(limit: int, side: str) -> None:
    """Whatever the tool's limit, the model reads one marker and its offsets are the result text's."""
    from motet.core.tools.result_formatting import result_view

    full = "".join(f"chapter line {n}\n" for n in range(60_000))
    view, record = result_view({"status": 200, "text": full}, max_chars=100_000, artifact_id="big")
    prefix = "Sources:\n- https://x.example/a\n\n"

    clipped = clip_observation(prefix + view["text"], limit, artifact_id="big", observation_clip=side,
                               total_chars=record["total_chars"], head_chars=record["head_chars"],
                               tail_chars=record["tail_chars"], prefix_chars=len(prefix))

    assert clipped.count("...[characters") == 1 and "not shown; read on with" in clipped
    head, rest = clipped.split("...[characters ", 1)
    span, tail = rest.split("]...", 1)
    start, end = (int(n.replace(",", "")) for n in span.split(" of ")[0].split("-"))
    assert head == prefix + full[:start]
    assert f"offset_chars={start}" in span
    assert full[end:] == tail.lstrip("\n") if tail.strip() else end == len(full)


def test_a_view_that_left_no_text_out_is_clipped_like_any_result() -> None:
    text = "a short page\n" * 10
    assert clip_observation(text, total_chars=len(text), head_chars=len(text), tail_chars=0) == text


def test_dispatched_tool_name_unwraps_tool_call() -> None:
    assert (
        dispatched_tool_name(
            "core.tool_call",
            tool_call={
                "parameters": {
                    "tool_name": "core.http_get_browser",
                    "parameters": {"url": "https://example.com"},
                }
            },
        )
        == "core.http_get_browser"
    )
    assert (
        dispatched_tool_name(
            "core.tool_call",
            result={"meta": {"tool_name": "core.web_search"}},
        )
        == "core.web_search"
    )
    assert dispatched_tool_name("core.code_shell") == "core.code_shell"
    # A target the model wrote in wire form still selects the target's policy.
    assert (
        dispatched_tool_name(
            "core.tool_call",
            tool_call={"parameters": {"tool_name": "core__http_get_browser"}},
        )
        == "core.http_get_browser"
    )


def test_only_an_explicit_tail_is_tail() -> None:
    lead = "===== first match =====\n"
    summary = "===== clicked Submit ====="
    text = lead + ("x" * 100_000) + "\n" + summary
    for value in ("tail", "TAIL", " Tail "):
        clipped = clip_observation(text, limit=4096, observation_clip=value)
        assert "clicked Submit" in clipped, value
    for value in (None, "head", "sideways", 1):
        clipped = clip_observation(text, limit=4096, observation_clip=value)  # type: ignore[arg-type]
        assert clipped.startswith(lead) and "clicked Submit" not in clipped, value


def test_observation_clip_from_presentation() -> None:
    assert observation_clip_from_presentation(None) == "head"
    assert observation_clip_from_presentation({}) == "head"
    assert observation_clip_from_presentation({"observation_clip": "sideways"}) == "head"
    assert observation_clip_from_presentation({"observation_clip": "head"}) == "head"
    assert observation_clip_from_presentation({"observation_clip": "HEAD"}) == "head"
    assert observation_clip_from_presentation({"observation_clip": "tail"}) == "tail"


def test_loop_reads_registry_after_tool_call_unwrap() -> None:
    class FakeTools:
        def get(self, name: str) -> object:
            if name == "core.http_get_browser":
                return SimpleNamespace(presentation={"observation_clip": "head"})
            if name == "core.tool_call":
                return SimpleNamespace(presentation=None)
            return None

    motet = SimpleNamespace(tools=FakeTools())
    subject = dispatched_tool_name(
        "core.tool_call",
        tool_call={"parameters": {"tool_name": "core.http_get_browser"}},
    )
    clip = observation_clip_from_presentation(
        _get_presentation_for_tool(motet, subject)
    )
    assert subject == "core.http_get_browser"
    assert clip == "head"
    clipped = clip_observation(
        "Article lead.\n" + ("x" * 20_000) + "\nfooter chrome",
        limit=4096,
        observation_clip=clip,
    )
    assert clipped.startswith("Article lead.")
    assert "footer chrome" not in clipped


def test_snapshot_builtins_register_head_clip() -> None:
    registry = ToolRegistry()
    register_http_get(registry)
    register_browser(registry)
    register_web_search(registry)
    for name in ("core.http_get", "core.http_get_browser", "core.web_search"):
        tool = registry.get(name)
        assert tool is not None, name
        assert observation_clip_from_presentation(tool.presentation) == "head", name


def test_observation_limit_from_presentation() -> None:
    assert observation_limit_from_presentation(None) == 0
    assert observation_limit_from_presentation({}) == 0
    assert observation_limit_from_presentation({"observation_max_chars": 120_000}) == 120_000
    assert observation_limit_from_presentation({"observation_max_chars": 0}) == 0
    assert observation_limit_from_presentation({"observation_max_chars": -5}) == 0
    assert observation_limit_from_presentation({"observation_max_chars": "12"}) == 0
    assert observation_limit_from_presentation({"observation_max_chars": True}) == 0


def test_artifact_read_registers_the_windowed_presentation() -> None:
    registry = ToolRegistry()
    register_artifact_read(registry)
    presentation = registry.get("core.artifact_read").presentation
    assert presentation == {**windowed_presentation(), "activity": "Reading a file"}
    # One window is one head budget: the same number the loop keeps of a page.
    assert WINDOW_MAX_CHARS == _SNAPSHOT_OBSERVATION_MAX_CHARS
    assert observation_limit_from_presentation(presentation) == WINDOW_MAX_CHARS + FOOTER_RESERVE_CHARS
    assert presentation["offload_result"] is False


def test_a_full_window_with_its_footer_is_never_clipped() -> None:
    """The largest window any windowed tool returns, plus its footer, arrives whole."""
    text = "lead paragraph\n" + ("x" * (WINDOW_MAX_CHARS * 3))
    window = char_window(text, offset_chars=0, max_chars=None, default_max_chars=WINDOW_MAX_CHARS)
    observation = paged_observation("artifact_read", window)
    assert len(observation) > WINDOW_MAX_CHARS
    presentation = windowed_presentation()
    clipped = clip_observation(
        observation,
        limit=observation_limit_from_presentation(presentation),
        artifact_id="copy-of-the-same-window",
        observation_clip=observation_clip_from_presentation(presentation),
    )
    assert clipped == observation
    assert clipped.endswith(f"continue with offset_chars={WINDOW_MAX_CHARS}]")
    assert "use core.artifact_read" not in clipped


def test_only_shell_tools_are_tail_among_builtins() -> None:
    registry = ToolRegistry()
    register_all_builtin_tools(registry)
    tails = sorted(
        name for name, tool in registry.list_items().items()
        if observation_clip_from_presentation(tool.presentation) == "tail"
    )
    assert tails == ["core.code_shell", "core.device_shell", "core.skill_shell"]


def test_tools_list_registers_head_clip() -> None:
    registry = ToolRegistry()
    register_tools_list(registry)
    tool = registry.get("core.tools_list")
    assert tool is not None
    assert observation_clip_from_presentation(tool.presentation) == "head"
    assert tool.presentation["offload_result"] is False
