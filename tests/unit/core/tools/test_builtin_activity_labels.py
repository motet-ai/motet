"""
Motet - Built-in Tool Activity Label Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-29

Description:
    Holds every built-in tool exposed to agents to a plain-word row label:
    ``presentation["activity"]`` is set and passes the label rule
    (``motet_sdk.streams.activity_label_problem``: plain text, one line, at
    most 80 characters). A client's activity rail shows that label in place
    of the tool's name, so a new tool cannot ship without one. Also covers
    ``activity_label_from_presentation`` on short, known inputs.

Dependencies:
    - motet.core.tools.builtin.register_all_builtin_tools: the built-in set
    - motet.core.tools.presentation.activity_label_from_presentation: the reader
    - motet_sdk.streams.activity_label_problem: the label rule

Usage:
    pytest tests/unit/core/tools/test_builtin_activity_labels.py -q

Notes:
    - Pure unit test: no Redis or distributed stack.
    - The set is the agent audience of ``ToolRegistry.describe``, the same
      set the description standard test checks.
"""

from __future__ import annotations

from typing import List

import pytest

from motet.core.tools.builtin import register_all_builtin_tools
from motet.core.tools.presentation import activity_label_from_presentation
from motet.core.tools.registry import ToolRegistry
from motet_sdk.streams import activity_label_problem

_REGISTRY = ToolRegistry()
register_all_builtin_tools(_REGISTRY, strict=True)
_NAMES: List[str] = sorted(item["name"] for item in _REGISTRY.describe(audience="agent"))


def test_the_built_in_set_is_not_empty() -> None:
    assert "core.search_artifacts" in _NAMES and "motet_admin.get_worker_summary" in _NAMES


@pytest.mark.parametrize("name", _NAMES)
def test_builtin_tool_has_a_plain_word_label(name: str) -> None:
    tool = _REGISTRY.get(name)
    assert tool is not None
    label = (tool.presentation or {}).get("activity")
    assert label is not None, (
        f"{name} has no row label; add presentation={{'activity': '...'}} to its registration "
        "(present-progressive, plain words, like 'Searching your files')"
    )
    problem = activity_label_problem(label)
    assert not problem, f"{name} activity label {problem}"


def test_search_artifacts_label() -> None:
    assert activity_label_from_presentation(_REGISTRY.get("core.search_artifacts").presentation) == (
        "Searching your files"
    )


def test_label_reader_strips_and_drops_a_bad_label() -> None:
    assert activity_label_from_presentation({"activity": "  Reading a web page "}) == "Reading a web page"
    assert activity_label_from_presentation({"activity": "<b>loud</b>"}) is None
    assert activity_label_from_presentation({"activity": "x" * 81}) is None
    assert activity_label_from_presentation({"activity": ""}) is None
    assert activity_label_from_presentation({"observation_clip": "head"}) is None
    assert activity_label_from_presentation(None) is None
