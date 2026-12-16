"""
Motet - Unit tests for the expert-panel example bundle

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-12

Description:
Unit tests for the expert-panel bundle's Python surface: the
record_discussion workflow step, which keeps each finished panel in the
bundle's user-scoped motet.state and passes the synthesis through, and the
recall_discussion tool, which reads those panels back by topic. Recall is
where a bundle can silently return nothing, so these tests drive it with
exactly what record_discussion writes.

Dependencies:
- pytest
- motet_sdk.testing.MockMotetContext: SDK test double with in-memory state
- _expert_panel_test_loader: canonical-name bundle module loading

Usage:
  pytest tests/unit/bundles/test_expert_panel_bundle.py -q

Notes:
- No stack or LLM is involved: MockMotetContext's state is in memory and
  get_motet_context is monkeypatched for the tool.
"""

from __future__ import annotations

import json
from unittest.mock import Mock

import pytest

from motet_sdk.testing import MockMotetContext

from _expert_panel_test_loader import load_command_module, load_tool_module


@pytest.fixture(scope="module")
def record_mod():
    return load_command_module("record_discussion")


@pytest.fixture(scope="module")
def recall_mod():
    return load_tool_module("recall_discussion")


def _record(record_mod, motet, topic: str, tag: str = "") -> dict:
    return record_mod.record_discussion(
        record_mod.RecordDiscussionData(
            topic=topic,
            optimist=f"Optimist on {topic}{tag}",
            skeptic=f"Skeptic on {topic}{tag}",
            synthesizer=f"Synthesis of {topic}{tag}",
        ),
        motet,
    )


def _ctx(recall_mod, monkeypatch, motet=None) -> MockMotetContext:
    motet = motet or MockMotetContext()
    monkeypatch.setattr(recall_mod, "get_motet_context", lambda: motet)
    return motet


# --- record_discussion -------------------------------------------------------


def test_record_keeps_the_panel_and_passes_the_synthesis_through(record_mod):
    motet = MockMotetContext(conversation_id="conv-1")

    result = _record(record_mod, motet, "Four-day work week")

    assert result["final_response"] == "Synthesis of Four-day work week"
    assert result["store_status"] == "stored"
    assert result["state_key"] == "panel:four-day-work-week"
    stored = motet.state.get("panel:four-day-work-week", scope="user")
    assert stored["topic"] == "Four-day work week"
    [discussion] = stored["discussions"]
    assert discussion["conversation_id"] == "conv-1"
    assert discussion["contributions"] == {
        "optimist": "Optimist on Four-day work week",
        "skeptic": "Skeptic on Four-day work week",
        "synthesizer": "Synthesis of Four-day work week",
    }


def test_record_keeps_the_latest_three_panels_within_the_value_limit(record_mod):
    motet = MockMotetContext()
    for n in range(5):
        record_mod.record_discussion(
            record_mod.RecordDiscussionData(
                topic="remote work", optimist="o" * 50_000, skeptic=f"run {n}", synthesizer="s" * 50_000
            ),
            motet,
        )

    stored = motet.state.get("panel:remote-work", scope="user")
    assert [d["contributions"]["skeptic"] for d in stored["discussions"]] == ["run 2", "run 3", "run 4"]
    assert all(len(d["contributions"]["optimist"]) == 20_000 for d in stored["discussions"])
    assert len(json.dumps(stored).encode("utf-8")) <= 256 * 1024


def test_record_failure_does_not_fail_the_panel(record_mod):
    state = Mock()
    state.get = Mock(return_value=None)
    state.set = Mock(side_effect=RuntimeError("state backend down"))
    motet = MockMotetContext(state=state)

    result = _record(record_mod, motet, "remote work")

    assert result["final_response"] == "Synthesis of remote work"
    assert result["store_status"] == "error"
    assert "state backend down" in result["store_error"]


# --- recall_discussion -------------------------------------------------------


def test_recall_returns_all_three_perspectives(record_mod, recall_mod, monkeypatch):
    motet = _ctx(recall_mod, monkeypatch)
    _record(record_mod, motet, "remote work")

    result = recall_mod.recall_discussion({"topic": "Remote work"})

    assert result["recall_path"] == "exact"
    assert result["result_count"] == 3
    assert result["perspectives_found"] == ["optimist", "skeptic", "synthesizer"]
    assert [r["perspective"] for r in result["results"]] == ["optimist", "skeptic", "synthesizer"]
    assert {r["state_key"] for r in result["results"]} == {"panel:remote-work"}


def test_recall_lists_the_newest_panel_first(record_mod, recall_mod, monkeypatch):
    motet = _ctx(recall_mod, monkeypatch)
    _record(record_mod, motet, "remote work", " (first)")
    _record(record_mod, motet, "remote work", " (second)")

    result = recall_mod.recall_discussion({"topic": "remote work", "perspective": "synthesizer"})

    assert [r["content"] for r in result["results"]] == [
        "Synthesis of remote work (second)",
        "Synthesis of remote work (first)",
    ]


def test_perspective_filter_narrows_to_one_agent(record_mod, recall_mod, monkeypatch):
    motet = _ctx(recall_mod, monkeypatch)
    _record(record_mod, motet, "remote work")

    result = recall_mod.recall_discussion({"topic": "remote work", "perspective": "skeptic"})

    assert result["perspectives_found"] == ["skeptic"]
    assert result["result_count"] == 1


@pytest.mark.parametrize("alias,expected", [("synthesis", "synthesizer"), ("moderator", "synthesizer"),
                                            ("critic", "skeptic")])
def test_perspective_aliases(record_mod, recall_mod, monkeypatch, alias, expected):
    motet = _ctx(recall_mod, monkeypatch)
    _record(record_mod, motet, "remote work")

    result = recall_mod.recall_discussion({"topic": "remote work", "perspective": alias})

    assert result["perspectives_found"] == [expected]


def test_recall_matches_topics_covering_the_query(record_mod, recall_mod, monkeypatch):
    motet = _ctx(recall_mod, monkeypatch)
    _record(record_mod, motet, "AI and the future of jobs")
    _record(record_mod, motet, "remote work")

    result = recall_mod.recall_discussion({"topic": "future jobs AI"})

    assert result["recall_path"] == "topic_match"
    assert {r["topic"] for r in result["results"]} == {"AI and the future of jobs"}


def test_recall_does_not_invent_hits(record_mod, recall_mod, monkeypatch):
    """A topic sharing one word of the query is not a match."""
    motet = _ctx(recall_mod, monkeypatch)
    _record(record_mod, motet, "remote work")

    result = recall_mod.recall_discussion({"topic": "remote sensing satellites"})

    assert result["result_count"] == 0
    assert result["recall_path"] == "none"


def test_recall_is_per_user(record_mod, recall_mod, monkeypatch):
    motet = MockMotetContext()
    _record(record_mod, motet, "remote work")
    _ctx(recall_mod, monkeypatch, MockMotetContext(principal_id="someone-else", state=motet.state))

    assert recall_mod.recall_discussion({"topic": "remote work"})["result_count"] == 0


def test_limit_caps_results(record_mod, recall_mod, monkeypatch):
    motet = _ctx(recall_mod, monkeypatch)
    _record(record_mod, motet, "remote work")

    result = recall_mod.recall_discussion({"topic": "remote work", "limit": 2})

    assert result["result_count"] == 2


def test_reports_missing_context(recall_mod, monkeypatch):
    monkeypatch.setattr(recall_mod, "get_motet_context", lambda: None)

    result = recall_mod.recall_discussion({"topic": "remote work"})

    assert result["result_count"] == 0
    assert result["error"]


def test_reports_state_failure(recall_mod, monkeypatch):
    state = Mock()
    state.get = Mock(side_effect=RuntimeError("state backend down"))
    _ctx(recall_mod, monkeypatch, MockMotetContext(state=state))

    result = recall_mod.recall_discussion({"topic": "remote work"})

    assert result["result_count"] == 0
    assert "state backend down" in result["error"]
