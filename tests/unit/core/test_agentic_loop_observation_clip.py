"""
Motet - Agentic loop observation clipping tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-09-08

Description:
    Unit tests for clip_observation (loop_observations): tool messages must be
    clipped to a bounded size before entering LLM conversation history.
    Clip side comes from RegisteredTool.presentation.observation_clip
    (head or tail; default tail). Tail prefers the output end. Head keeps
    the article start and only invites artifact_read when the discarded
    remainder is large. Catalog fetches through core.tool_call unwrap to
    the target name before reading presentation.

Usage:
    pytest tests/unit/core/test_agentic_loop_observation_clip.py -q
"""

from __future__ import annotations

from types import SimpleNamespace

from motet.core.reasoning.react.loop_execution import _get_presentation_for_tool
from motet.core.reasoning.react.loop_observations import (
    _SNAPSHOT_ARTIFACT_POINTER_MIN_DISCARDED,
    _SNAPSHOT_OBSERVATION_MAX_CHARS,
    _TOOL_OBSERVATION_MAX_CHARS,
    clip_observation,
    observation_clip_from_presentation,
    resolve_clip_tool_name,
)
from motet.core.tools.builtin.http_get import register as register_http_get
from motet.core.tools.builtin.http_get_browser import register_browser
from motet.core.tools.builtin.web_search import register as register_web_search
from motet.core.tools.registry import ToolRegistry


def test_short_observation_unchanged() -> None:
    assert clip_observation("all good") == "all good"


def test_clip_prefers_tail_with_summary() -> None:
    head = "x" * 100_000
    summary = "===== 2344 passed, 61 skipped in 89.92s ====="
    clipped = clip_observation(head + "\n" + summary, limit=4096)
    assert len(clipped) <= 4096
    assert "2344 passed" in clipped
    assert "...[observation truncated]..." in clipped


def test_clip_default_limit_bounded() -> None:
    text = "y" * (_TOOL_OBSERVATION_MAX_CHARS * 3)
    clipped = clip_observation(text)
    assert len(clipped) <= _TOOL_OBSERVATION_MAX_CHARS


def test_clip_nonpositive_limit_disables() -> None:
    text = "z" * 100_000
    assert clip_observation(text, limit=-1) == text


def test_clip_appends_artifact_pointer_when_truncated() -> None:
    text = "y" * 20_000
    clipped = clip_observation(text, limit=4096, artifact_id="art-123")
    assert len(clipped) <= 4096
    assert "artifact_id=art-123" in clipped
    assert "...[observation truncated]..." in clipped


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
    assert "...[observation truncated]..." in clipped


def test_head_default_budget_keeps_more_than_tail() -> None:
    text = "A" * (_SNAPSHOT_OBSERVATION_MAX_CHARS + 8_000)
    cli = clip_observation(text)
    snap = clip_observation(text, observation_clip="head")
    assert len(cli) <= _TOOL_OBSERVATION_MAX_CHARS
    assert len(snap) <= _SNAPSHOT_OBSERVATION_MAX_CHARS
    assert len(snap) > len(cli)
    assert snap.startswith("A" * 100)


def test_head_pointer_only_when_discarded_is_large() -> None:
    small_discard = _SNAPSHOT_OBSERVATION_MAX_CHARS + (
        _SNAPSHOT_ARTIFACT_POINTER_MIN_DISCARDED - 1
    )
    clipped = clip_observation(
        "h" * small_discard,
        observation_clip="head",
        artifact_id="art-small",
    )
    assert "artifact_read" not in clipped
    assert "...[observation truncated]..." in clipped

    large_discard = _SNAPSHOT_OBSERVATION_MAX_CHARS + (
        _SNAPSHOT_ARTIFACT_POINTER_MIN_DISCARDED + 1
    )
    clipped = clip_observation(
        "h" * large_discard,
        observation_clip="head",
        artifact_id="art-large",
    )
    assert "artifact_id=art-large" in clipped
    assert len(clipped) <= _SNAPSHOT_OBSERVATION_MAX_CHARS


def test_resolve_clip_tool_name_unwraps_tool_call() -> None:
    assert (
        resolve_clip_tool_name(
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
        resolve_clip_tool_name(
            "core.tool_call",
            result={"meta": {"tool_name": "core.web_search"}},
        )
        == "core.web_search"
    )
    assert resolve_clip_tool_name("core.worker_exec") == "core.worker_exec"


def test_unknown_observation_clip_is_tail() -> None:
    head = "x" * 100_000
    summary = "===== clicked Submit ====="
    for value in (None, "tail", "TAIL", "sideways", 1):
        clipped = clip_observation(
            head + "\n" + summary,
            limit=4096,
            observation_clip=value,  # type: ignore[arg-type]
        )
        assert "clicked Submit" in clipped, value
        assert "...[observation truncated]..." in clipped, value


def test_observation_clip_from_presentation() -> None:
    assert observation_clip_from_presentation(None) == "tail"
    assert observation_clip_from_presentation({}) == "tail"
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
    subject = resolve_clip_tool_name(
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
