"""
Motet - MCP Presentation Merge Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-09-28

Description:
    Unit tests for merge_mcp_tool_presentation: MCP service YAML supplies a
    service default plus per-tool overrides. Tool keys win. Empty merge is
    None so the registry stores no presentation dict.

Dependencies:
    - motet.core.workers.mcp_watcher.merge_mcp_tool_presentation: the merge
      under test
    - motet.core.reasoning.react.loop_observations:
      observation_clip_from_presentation, observation_media_from_presentation
      read the merged dict the way the loop does
    - motet.core.tools.presentation.drop_arguments_from_presentation

Usage:
    pytest tests/unit/workers/test_mcp_presentation_merge.py -q

Notes:
    - Pure functions: no worker, registry or MCP process is started.
    - The playwright cases pin that page reads clip to head and that a
      screenshot is observation media.
"""

from __future__ import annotations

from motet.core.workers.mcp_watcher import merge_mcp_tool_presentation
from motet.core.reasoning.react.loop_observations import observation_clip_from_presentation
from motet.core.tools.observation_media import observation_media_from_presentation
from motet.core.tools.presentation import drop_arguments_from_presentation


def test_merge_none_and_empty() -> None:
    assert merge_mcp_tool_presentation(None, "browser_snapshot") is None
    assert merge_mcp_tool_presentation({}, "browser_snapshot") is None


def test_per_tool_override_wins_over_service_default() -> None:
    merged = merge_mcp_tool_presentation(
        {
            "default": {"observation_clip": "tail", "requires_llm": True},
            "tools": {
                "browser_snapshot": {"observation_clip": "head"},
                "browser_click": {},
            },
        },
        "browser_snapshot",
    )
    assert merged == {"observation_clip": "head", "requires_llm": True}
    assert observation_clip_from_presentation(merged) == "head"

    click = merge_mcp_tool_presentation(
        {
            "default": {"observation_clip": "tail"},
            "tools": {"browser_snapshot": {"observation_clip": "head"}},
        },
        "browser_click",
    )
    assert click == {"observation_clip": "tail"}
    assert observation_clip_from_presentation(click) == "tail"


def test_playwright_page_reads_are_head() -> None:
    yaml_pres = {
        "default": {"observation_clip": "tail"},
        "tools": {
            "browser_snapshot": {"observation_clip": "head"},
            "browser_navigate": {"observation_clip": "head"},
            "browser_evaluate": {"observation_clip": "head"},
        },
    }
    for name in ("browser_snapshot", "browser_navigate", "browser_evaluate"):
        merged = merge_mcp_tool_presentation(yaml_pres, name)
        assert observation_clip_from_presentation(merged) == "head", name
    assert (
        observation_clip_from_presentation(
            merge_mcp_tool_presentation(yaml_pres, "browser_type")
        )
        == "tail"
    )


def test_playwright_screenshot_is_observation_media() -> None:
    yaml_pres = {
        "default": {"observation_clip": "tail"},
        "tools": {
            "browser_snapshot": {"observation_clip": "head"},
            "browser_take_screenshot": {
            "observation_media": "image",
            "drop_arguments": ["filename"],
        },
        },
    }
    shot = merge_mcp_tool_presentation(yaml_pres, "browser_take_screenshot")
    assert observation_media_from_presentation(shot) == "image"
    assert drop_arguments_from_presentation(shot) == ("filename",)
    assert observation_clip_from_presentation(shot) == "tail"
    assert (
        observation_media_from_presentation(
            merge_mcp_tool_presentation(yaml_pres, "browser_snapshot")
        )
        is None
    )
