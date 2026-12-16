"""
Motet - Help Tool Documentation Pointer Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-10

Description:
    Unit tests for the documentation pages core.help names beside its tool
    recommendations: a how-to question that the documentation answers gets
    the matching pages and the tool that reads them, in both output modes,
    and a question no page covers gets none.

Dependencies:
    - pytest
    - motet.core.tools.builtin.help
    - motet.core.tools.registry.ToolRegistry

Usage:
    pytest tests/unit/core/tools/test_help_documentation.py
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List

import pytest

from motet.core.tools.builtin import help as help_module
from motet.core.tools.name_hints import model_tool_name
from motet.core.tools.registry import ToolRegistry


@pytest.fixture
def docs_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / "connect-your-machine-as-a-device.md").write_text(
        "# Connect your machine as a device\n\n## Pair the device\n\nRun the device command and approve it.\n",
        encoding="utf-8",
    )
    (tmp_path / "spend-and-budgets.md").write_text(
        "# Spend and budgets\n\n## Set a budget\n\nAn admin sets a monthly budget.\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("MOTET_DEVELOPER_DOCS_DIR", str(tmp_path))
    return tmp_path


@pytest.fixture
def device_tools_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tool search answers with device tools and never with core.docs_read."""

    def _search(**_kwargs: Any) -> List[Dict[str, Any]]:
        return [{"kind": "tool", "name": "core.device_list", "category": "system", "score": 0.61}]

    monkeypatch.setattr(help_module, "_search_with_vector_store", _search)


def test_a_how_to_question_gets_the_pages_that_answer_it(docs_dir: Path, device_tools_only: None) -> None:
    out = help_module.run(ToolRegistry(), {"query": "How do I connect a device?"})
    assert out["status"] == "success"
    documentation = out["result"]["documentation"]
    assert documentation["read_with"] == model_tool_name("core.docs_read")
    assert documentation["read_with"] in documentation["note"]
    # The page's title answers the question, so the page is read from its start: no section is named.
    assert documentation["pages"] == [
        {"doc_id": "connect-your-machine-as-a-device", "title": "Connect your machine as a device"}
    ]
    budget = help_module.run(ToolRegistry(), {"query": "who sets the monthly amount?"})
    assert budget["result"]["documentation"]["pages"] == [
        {"doc_id": "spend-and-budgets", "title": "Spend and budgets", "section": "Set a budget"}
    ]
    # The tool recommendations are unchanged.
    assert out["result"]["recommendations"][0]["name"] == "core.device_list"


def test_human_mode_lists_the_pages_in_its_summary(docs_dir: Path, device_tools_only: None) -> None:
    out = help_module.run(ToolRegistry(), {"query": "how do I set a budget", "mode": "human"})
    result = out["result"]
    assert [page["doc_id"] for page in result["documentation"]["pages"]] == ["spend-and-budgets"]
    assert "In the documentation:" in result["summary"]
    assert "Spend and budgets (`spend-and-budgets`)" in result["summary"]


def test_a_question_no_page_covers_names_no_documentation(docs_dir: Path, device_tools_only: None) -> None:
    out = help_module.run(ToolRegistry(), {"query": "translate this paragraph into French"})
    assert "documentation" not in out["result"]
    human = help_module.run(ToolRegistry(), {"query": "translate this paragraph into French", "mode": "human"})
    assert "documentation" not in human["result"]
    assert "In the documentation:" not in human["result"]["summary"]
