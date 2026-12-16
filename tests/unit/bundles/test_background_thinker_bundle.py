"""
Motet - Unit tests for the background-thinker example bundle

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-13

Description:
Unit tests for the background-thinker bundle's knowledge loop and schedule
lifecycle, all kept in the bundle's user-scoped motet.state: reflect reads
the topic's prior insights and appends a new one, check_insights and the
recall_insights tool read them back by topic, and start_thinking /
stop_thinking (and their tool counterparts) keep and drop the schedule id
by topic and change the schedule through motet.schedules.

Dependencies:
- pytest
- motet_sdk.testing.MockMotetContext: SDK test double with in-memory state
- _background_thinker_test_loader: canonical-name bundle module loading

Usage:
  pytest tests/unit/bundles/test_background_thinker_bundle.py -q

Notes:
- No stack or LLM is involved: model inference, schedules and tool execution
  are mocks; state is MockMotetContext's in-memory store.
"""

from __future__ import annotations

import json
from unittest.mock import Mock

import pytest

from motet_sdk.testing import MockMotetContext

from _background_thinker_test_loader import load_command_module, load_tool_module


@pytest.fixture(scope="module")
def store():
    return load_command_module("_insights")


@pytest.fixture(scope="module")
def reflect_mod():
    return load_command_module("reflect")


@pytest.fixture(scope="module")
def check_mod():
    return load_command_module("check_insights")


@pytest.fixture(scope="module")
def start_mod():
    return load_command_module("start_thinking")


@pytest.fixture(scope="module")
def stop_mod():
    return load_command_module("stop_thinking")


@pytest.fixture(scope="module")
def recall_tool():
    return load_tool_module("recall_insights")


@pytest.fixture(scope="module")
def start_tool():
    return load_tool_module("start_thinking_tool")


@pytest.fixture(scope="module")
def stop_tool():
    return load_tool_module("stop_thinking_tool")


def _models(*replies: str) -> Mock:
    models = Mock()
    models.infer = Mock(side_effect=[{"content": r} for r in replies])
    return models


def _reflect(reflect_mod, motet, topic: str = "Edge computing tradeoffs") -> dict:
    return reflect_mod.reflect(reflect_mod.ReflectData(topic=topic), motet)


# --- reflect -----------------------------------------------------------------


def test_reflect_builds_on_prior_insights(reflect_mod):
    motet = MockMotetContext(models=_models("First thesis", "Second thesis"))

    first = _reflect(reflect_mod, motet)
    second = _reflect(reflect_mod, motet)

    assert first["iteration"] == 1 and first["prior_count"] == 0
    assert first["state_key"] == "insights:edge-computing-tradeoffs"
    assert first["store_status"] == "stored"
    assert second["iteration"] == 2 and second["prior_count"] == 1
    prompt = motet.models.infer.call_args_list[1].kwargs["messages"][1]["content"]
    assert "--- Reflection #1 ---\nFirst thesis" in prompt
    stored = motet.state.get("insights:edge-computing-tradeoffs", scope="user")
    assert [i["content"] for i in stored["insights"]] == ["First thesis", "Second thesis"]


def test_insight_list_is_capped(store):
    motet = MockMotetContext()
    for n in range(1, store.MAX_INSIGHTS + 6):
        store.append_insight(motet, "t", "x" * 20_000, n)

    stored = motet.state.get("insights:t", scope="user")
    assert len(stored["insights"]) <= store.MAX_INSIGHTS
    assert stored["insights"][-1]["iteration"] == store.MAX_INSIGHTS + 5
    assert all(len(i["content"]) == store.MAX_INSIGHT_CHARS for i in stored["insights"])
    assert len(json.dumps(stored).encode("utf-8")) <= 256 * 1024
    assert store.next_iteration(store.load_insights(motet, "t")) == store.MAX_INSIGHTS + 6


def test_reflect_reports_a_failed_write(reflect_mod):
    state = Mock()
    state.get = Mock(return_value=None)
    state.set = Mock(side_effect=RuntimeError("state backend down"))
    motet = MockMotetContext(models=_models("Thesis"), state=state)

    result = _reflect(reflect_mod, motet)

    assert result["insight"] == "Thesis"
    assert result["state_key"] is None
    assert result["store_status"] == "error: state backend down"


# --- check_insights / recall_insights ----------------------------------------


def test_check_insights_returns_raw_insights_newest_first(reflect_mod, check_mod):
    motet = MockMotetContext(models=_models("One", "Two"))
    _reflect(reflect_mod, motet)
    _reflect(reflect_mod, motet)

    result = check_mod.check_insights(
        check_mod.CheckInsightsData(topic="edge computing tradeoffs", summarize=False), motet
    )

    assert result["status"] == "raw"
    assert [i["content"] for i in result["insights"]] == ["Two", "One"]
    assert result["insights"][0]["state_key"] == "insights:edge-computing-tradeoffs"


def test_check_insights_with_nothing_stored(check_mod):
    result = check_mod.check_insights(check_mod.CheckInsightsData(topic="nothing yet"), MockMotetContext())

    assert result["status"] == "no_insights_found"
    assert result["insight_count"] == 0


def test_recall_insights_tool_exact_then_topic_match(reflect_mod, recall_tool, monkeypatch):
    motet = MockMotetContext(models=_models("Edge thesis", "Python thesis"))
    _reflect(reflect_mod, motet, "Edge computing tradeoffs")
    _reflect(reflect_mod, motet, "python packaging")
    monkeypatch.setattr(recall_tool, "get_motet_context", lambda: motet)

    exact = recall_tool.recall_insights({"topic": "edge computing tradeoffs"})
    matched = recall_tool.recall_insights({"topic": "edge computing"})
    missed = recall_tool.recall_insights({"topic": "edge biology"})

    assert exact["recall_path"] == "exact" and exact["result_count"] == 1
    assert matched["recall_path"] == "topic_match"
    assert [r["content"] for r in matched["results"]] == ["Edge thesis"]
    assert missed["recall_path"] == "none" and missed["result_count"] == 0


def test_recall_insights_is_per_user(reflect_mod, recall_tool, monkeypatch):
    motet = MockMotetContext(models=_models("Thesis"))
    _reflect(reflect_mod, motet)
    other = MockMotetContext(principal_id="someone-else", state=motet.state)
    monkeypatch.setattr(recall_tool, "get_motet_context", lambda: other)

    assert recall_tool.recall_insights({"topic": "edge computing tradeoffs"})["result_count"] == 0


def test_recall_insights_without_context(recall_tool, monkeypatch):
    monkeypatch.setattr(recall_tool, "get_motet_context", lambda: None)

    result = recall_tool.recall_insights({"topic": "anything"})

    assert result["result_count"] == 0 and result["error"]


# --- schedules ---------------------------------------------------------------


def _schedule_ctx(schedule_id: str = "sch_1") -> MockMotetContext:
    schedules = Mock()
    schedules.create = Mock(return_value={"schedule_id": schedule_id})
    for change in ("suspend", "resume", "cancel"):
        setattr(schedules, change, Mock(return_value={"schedule_id": schedule_id}))
    return MockMotetContext(schedules=schedules)


def test_start_then_stop_by_topic(start_mod, stop_mod):
    motet = _schedule_ctx()

    started = start_mod.start_thinking(start_mod.StartThinkingData(topic="Distributed consensus"), motet)
    assert started["state_key"] == "schedule:distributed-consensus"
    assert motet.state.get("schedule:distributed-consensus", scope="user")["schedule_id"] == "sch_1"

    suspended = stop_mod.stop_thinking(
        stop_mod.StopThinkingData(topic="distributed consensus", action="suspend"), motet
    )
    assert suspended["status"] == "success" and suspended["schedule_id"] == "sch_1"
    motet.schedules.suspend.assert_called_once_with("sch_1")
    assert motet.state.get("schedule:distributed-consensus", scope="user") is not None

    cancelled = stop_mod.stop_thinking(stop_mod.StopThinkingData(topic="distributed consensus"), motet)
    assert cancelled["status"] == "success"
    motet.schedules.cancel.assert_called_once_with("sch_1")
    assert motet.state.get("schedule:distributed-consensus", scope="user") is None


def test_stop_without_a_stored_schedule(stop_mod):
    result = stop_mod.stop_thinking(stop_mod.StopThinkingData(topic="never started"), _schedule_ctx())

    assert result["status"] == "not_found"


def test_refused_cancel_fails_and_keeps_the_record(start_mod, stop_mod):
    motet = _schedule_ctx()
    start_mod.start_thinking(start_mod.StartThinkingData(topic="t"), motet)
    motet.schedules.cancel = Mock(side_effect=RuntimeError("schedule sch_1 is not this bundle's"))

    with pytest.raises(RuntimeError, match="not this bundle's"):
        stop_mod.stop_thinking(stop_mod.StopThinkingData(topic="t"), motet)

    assert motet.state.get("schedule:t", scope="user") is not None


def test_unknown_action_is_refused(start_mod, stop_mod):
    motet = _schedule_ctx()
    start_mod.start_thinking(start_mod.StartThinkingData(topic="t"), motet)

    with pytest.raises(ValueError, match="Unknown schedule action"):
        stop_mod.stop_thinking(stop_mod.StopThinkingData(topic="t", action="pause"), motet)

    assert motet.state.get("schedule:t", scope="user") is not None


def test_schedule_tools_round_trip(start_tool, stop_tool, monkeypatch):
    motet = _schedule_ctx("sch_tool")
    monkeypatch.setattr(start_tool, "get_motet_context", lambda: motet)
    monkeypatch.setattr(stop_tool, "get_motet_context", lambda: motet)

    started = start_tool.start_thinking_tool({"topic": "durable workflows", "interval_minutes": 60})
    assert started["status"] == "created" and "warning" not in started

    stopped = stop_tool.stop_thinking_tool({"topic": "Durable workflows"})
    assert stopped["status"] == "success" and stopped["schedule_id"] == "sch_tool"
    motet.schedules.cancel.assert_called_once_with("sch_tool")
    assert motet.state.get("schedule:durable-workflows", scope="user") is None

    again = stop_tool.stop_thinking_tool({"topic": "durable workflows"})
    assert again["status"] == "error"


def test_schedule_tool_reports_a_refused_change(start_tool, stop_tool, monkeypatch):
    motet = _schedule_ctx("sch_tool")
    motet.schedules.suspend = Mock(side_effect=RuntimeError("status does not allow it"))
    monkeypatch.setattr(start_tool, "get_motet_context", lambda: motet)
    monkeypatch.setattr(stop_tool, "get_motet_context", lambda: motet)
    start_tool.start_thinking_tool({"topic": "durable workflows", "interval_minutes": 60})

    result = stop_tool.stop_thinking_tool({"topic": "durable workflows", "action": "suspend"})

    assert result["status"] == "error" and "status does not allow it" in result["error"]
    assert motet.state.get("schedule:durable-workflows", scope="user") is not None
