"""
Motet - Docs Read Tool Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-10

Description:
    Unit tests for the core.docs_read built-in: the catalog of every
    numbered page, search by words, section windows, and registration.

Dependencies:
    - pytest
    - motet.core.tools.builtin.docs_read
    - motet.core.tools.registry.ToolRegistry

Usage:
    pytest tests/unit/core/tools/test_docs_read.py
"""

from __future__ import annotations

from pathlib import Path

import pytest

from motet.core.tools.builtin import docs_read as docs_read_module
from motet.core.tools.registry import ToolRegistry

_WORKFLOW_MD = """# Workflow System

#### YAML structure

required_inputs is a list of parameter names.
command_type plus command_data.

### Runtime-authored workflows (`user.*`)

Register via core.workflow_builder.
"""


@pytest.fixture
def docs_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / "home.md").write_text("# Landing\nnope\n", encoding="utf-8")
    (tmp_path / "workflow-system.md").write_text(_WORKFLOW_MD, encoding="utf-8")
    (tmp_path / "building-workflows.md").write_text(
        "# Building Workflows\n\n## Runtime register via API or CLI\nbuilder\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("MOTET_DEVELOPER_DOCS_DIR", str(tmp_path))
    return tmp_path


def test_docs_read_lists_catalog(docs_dir: Path) -> None:
    result = docs_read_module.run({})
    assert result["status"] == "success"
    items = {item["id"]: item for item in result["result"]["items"]}
    assert set(items) == {"home", "workflow-system", "building-workflows"}
    expected = ["YAML structure", "Runtime-authored workflows (`user.*`)"]
    assert items["workflow-system"]["suggested_sections"] == expected
    assert "summary" not in items["home"] and items["home"]["section"] == "home"
    assert "query" in result["result"]["hint"]


def test_docs_read_search_finds_pages_by_words(docs_dir: Path) -> None:
    result = docs_read_module.run({"query": "yaml structure"})
    assert result["status"] == "success" and result["result"]["mode"] == "search"
    hits = result["result"]["items"]
    assert [hit["id"] for hit in hits] == ["workflow-system"]
    assert hits[0]["heading"] == "YAML structure" and hits[0]["section"] == "build-guides"
    assert "yaml structure" in hits[0]["snippet"].lower()
    assert "doc_id" in result["result"]["hint"]
    # No worker, so no embedding service and no docs index: the search says it ranked by words.
    assert result["result"]["ranked_by"] == "words"

    nothing = docs_read_module.run({"query": "zebra quartz"})
    assert nothing["status"] == "success" and nothing["result"]["items"] == []
    assert "No page" in nothing["result"]["hint"]


def test_docs_read_section(docs_dir: Path) -> None:
    result = docs_read_module.run(
        {"doc_id": "workflow-system", "section": "YAML structure"}
    )
    assert result["status"] == "success"
    text = result["text"]  # what the loop shows the model
    assert text.splitlines()[0].endswith("(workflow-system) § YAML structure")
    assert "required_inputs is a list" in text
    assert "Runtime-authored" not in text
    assert "text" not in result["result"]  # the window travels once
    assert result["result"]["truncated"] is False


def test_docs_read_pages_with_a_footer(docs_dir: Path) -> None:
    first = docs_read_module.run({"doc_id": "workflow-system", "max_chars": 40})
    window = first["result"]
    assert window["truncated"] is True and window["returned_chars"] == 40
    footer = first["text"].splitlines()[-1]
    assert footer == (
        f"[docs_read window: chars 0-40 of {window['total_chars']}; continue with offset_chars=40]"
    )
    second = docs_read_module.run({"doc_id": "workflow-system", "offset_chars": 40, "max_chars": 40})
    assert second["result"]["offset_chars"] == 40


def test_docs_read_window_is_one_head_budget(docs_dir: Path) -> None:
    from motet.core.tools.windowing import WINDOW_MAX_CHARS

    assert docs_read_module.run({"doc_id": "workflow-system", "max_chars": WINDOW_MAX_CHARS + 1})["status"] == "error"


def test_docs_read_reads_any_numbered_page(docs_dir: Path) -> None:
    result = docs_read_module.run({"doc_id": "home"})
    assert result["status"] == "success"
    assert result["text"].startswith("Landing (home)") and "nope" in result["text"]
    assert result["result"]["summary"] is None

    missing = docs_read_module.run({"doc_id": "99-nope"})
    assert missing["status"] == "error" and "not found" in missing["error"].lower()


def test_docs_read_unknown_section_includes_headings(docs_dir: Path) -> None:
    result = docs_read_module.run(
        {"doc_id": "workflow-system", "section": "missing"}
    )
    assert result["status"] == "error"
    assert "YAML structure" in result["error"]
    assert "YAML structure" in result["meta"]["available_sections"]


def test_docs_read_invalid_params() -> None:
    result = docs_read_module.run({"offset_chars": -1})
    assert result["status"] == "error"
    assert "validation error" in result["error"]


def test_docs_read_registers() -> None:
    registry = ToolRegistry()
    docs_read_module.register(registry)
    tool = registry.get("core.docs_read")
    assert tool is not None
    assert "workflow-system" in tool.description and "query" in tool.description
    assert "artifact" in tool.description.lower()
    assert "query" in tool.tool_schema.model_json_schema()["properties"]


def test_the_loop_shows_the_model_the_window_not_a_json_dump(docs_dir: Path) -> None:
    from motet.core.reasoning.react.loop_observations import extract_text_from_mcp_result

    seen = extract_text_from_mcp_result(docs_read_module.run({"doc_id": "workflow-system", "max_chars": 40}))
    assert not seen.lstrip().startswith("{")
    assert seen.splitlines()[-1].startswith("[docs_read window: chars 0-40 of ")
