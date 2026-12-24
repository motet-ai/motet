"""
Motet - Tool Summary Label Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-20

Description:
    A tool's plain-word row label (``presentation.activity``) is stored on
    its tool summary row and kept by the conversation display rows, so a
    reloaded chat's activity rail reads "Reading a web page" as the live
    turn did, not the registry name. A ``core.tool_call`` row is labelled by
    the tool it dispatched. A tool without a label has no ``label``.

Dependencies:
    - motet.core.reasoning.react.loop_results: summarize_tool_results
    - motet.core.conversations.transcript_storage: coerce_tool_summaries
    - motet.core.tools.presentation: tool_activity_label

Usage:
    pytest tests/unit/core/test_tool_summary_labels.py -q
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, Optional

from motet.core.conversations.transcript_storage import coerce_tool_summaries
from motet.core.reasoning.react.loop_results import summarize_tool_results
from motet.core.tools.presentation import tool_activity_label


class _Registry:
    """A tool registry that knows two tools, one with a row label."""

    def __init__(self) -> None:
        self._tools: Dict[str, Any] = {
            "core.http_get_browser": SimpleNamespace(presentation={"activity": "Reading a web page"}),
            "core.plain": SimpleNamespace(presentation={}),
        }

    def get(self, name: str) -> Optional[Any]:
        return self._tools.get(name)


def _label_for(name: str) -> Optional[str]:
    return tool_activity_label(_Registry(), name)


def test_tool_activity_label_reads_the_registered_tools_label() -> None:
    registry = _Registry()
    assert tool_activity_label(registry, "core.http_get_browser") == "Reading a web page"
    assert tool_activity_label(registry, "core.plain") is None
    assert tool_activity_label(registry, "core.unknown") is None
    assert tool_activity_label(None, "core.http_get_browser") is None


def test_a_labelled_tool_row_keeps_its_label_through_history() -> None:
    rows = summarize_tool_results(
        [
            {"tool_call_id": "c1", "tool_name": "core.http_get_browser", "result": "ok", "status": "success"},
            {"tool_call_id": "c2", "tool_name": "core.plain", "result": "ok", "status": "success"},
        ],
        step=2,
        label_for=_label_for,
    )
    assert rows[0]["label"] == "Reading a web page"
    assert "label" not in rows[1]
    shown = coerce_tool_summaries(rows)
    assert shown[0]["label"] == "Reading a web page"
    assert shown[0]["tool_name"] == "core.http_get_browser"
    assert "label" not in shown[1]


def test_a_dispatched_call_is_labelled_by_its_target() -> None:
    rows = summarize_tool_results(
        [{"tool_call_id": "c1", "tool_name": "core.tool_call", "result": "ok", "status": "success"}],
        tool_calls=[
            {
                "call_id": "c1",
                "tool_name": "core.tool_call",
                "arguments": {"tool_name": "core.http_get_browser", "parameters": {}},
            }
        ],
        label_for=_label_for,
    )
    assert rows[0]["tool_name"] == "core.http_get_browser"
    assert rows[0]["label"] == "Reading a web page"


def test_rows_without_a_label_lookup_have_no_label() -> None:
    rows = summarize_tool_results(
        [{"tool_call_id": "c1", "tool_name": "core.http_get_browser", "result": "ok", "status": "success"}]
    )
    assert "label" not in rows[0]


def test_a_workflow_row_reads_by_its_title_direct_or_dispatched(monkeypatch: Any) -> None:
    """Live (``tool_execution_started`` for ``core.tool_call``) and stored rows name the workflow, not its id."""
    from motet.core.workflow import user_catalog

    titles = {"user.acme.bing_search": "Bing Search", "user.acme.untitled": ""}
    # The one lookup: a saved workflow the running command's caller may run, read from the catalog.
    monkeypatch.setattr(user_catalog, "find_visible_workflow",
                        lambda wid, caller=None: SimpleNamespace(name=titles[wid]) if wid in titles else None)
    registry = _Registry()
    assert tool_activity_label(registry, "workflow_user.acme.bing_search") == "Running the Bing Search workflow"
    dispatched = {"tool_name": "workflow_user.acme.bing_search", "parameters": {"query": "motet"}}
    assert tool_activity_label(registry, "core.tool_call", dispatched) == "Running the Bing Search workflow"
    assert tool_activity_label(registry, "workflow_user.acme.untitled") is None
    assert tool_activity_label(registry, "workflow_user.acme.gone") is None
    assert tool_activity_label(registry, "core.http_get_browser", dispatched) == "Reading a web page"
