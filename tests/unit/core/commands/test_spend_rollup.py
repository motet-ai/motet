"""
Motet - Command spend roll-up tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-08

Description:
    A command's envelope carries ``metadata.spend_usd``: the estimated USD of
    the priced model calls the command made and of the commands it waited
    for. The model commands add each call they price to their context;
    ``do`` / ``maybe`` add a child's envelope figure, ``join`` / ``apply`` add
    each child's; the wrap writes the total onto the command's own envelope.
    The agent loop adds each tool call's figure to the turn's ``cost_usd``
    and keeps spawned children off the turn's dollar rail.

    The last test holds the two ledgers together: the figure a tree of
    commands rolls up must equal the sum of the calls the spend record was
    given for that tree.

Dependencies:
    - motet.core.commands.context: MotetContext composition helpers
    - motet.core.commands.response_models: CommandMetadata, the merge helpers
    - motet.core.commands.builtin.model: _track_inference_cost
    - motet.core.reasoning.react.loop_results: the loop's tool-spend fold

Usage:
    pytest tests/unit/core/commands/test_spend_rollup.py -q

Notes:
    - The invoker is a mock that returns canned envelopes, or runs the child
      command in process for the two-ledger test. No Redis, no network.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional
from unittest.mock import Mock, patch

import pytest
from pydantic import Field

from motet import motet
from motet.core.commands.base_command_data import BaseCommandData
from motet.core.commands.decorator import MotetContext
from motet.core.commands.response_models import (
    CommandExecutionError,
    GatherExecutionError,
    child_command_envelope,
    merge_spend,
    metadata_spend,
    parse_command_envelope,
    spend_amount,
)
from motet.core.reasoning.react.agentic_loop import _maybe_stop_for_spend
from motet.core.reasoning.react.agentic_loop_data import AgenticLoopData
from motet.core.reasoning.react.loop_results import (
    SPAWN_COST_KEY,
    accumulate_tool_spend,
    empty_usage_accumulator,
    rail_cost_usd,
    usage_stream_fields,
    usage_token_envelope,
)

INVOKER = "motet.core.workers.invoker_context.get_distributed_invoker"


class SpendTestData(BaseCommandData):
    value: str = Field(default="x")


@motet.command()
def _spend_target_cmd(data: SpendTestData, motet: MotetContext) -> dict:
    return {"unused": True}


def _metadata(**kwargs: object) -> dict:
    base: Dict[str, Any] = {"command_id": "cmd-1", "command_type": "spend_test", "execution_time_ms": 1.0}
    base.update(kwargs)
    return base


def _context() -> MotetContext:
    return MotetContext(task_id="t", command_id="c", tenant_id="test-tenant-123", worker_context={})


def _child(command_id: str, spend: Optional[float], *, error: Optional[dict] = None) -> dict:
    child = child_command_envelope(
        command_id=command_id, command_type="spend_test", data=None if error else {"ok": True}, error=error,
    )
    if spend is not None:
        child["metadata"]["spend_usd"] = spend
    return child


def _invoker_returning(result: dict) -> Mock:
    invoker = Mock()
    invoker.execute_command.return_value = {"status": "completed", "result": result}
    return invoker


# ── The merge helpers ───────────────────────────────────────────────────────


@pytest.mark.parametrize("raw", [None, True, "0.5", -0.01, float("nan"), float("inf"), [0.5]])
def test_only_a_finite_number_at_or_above_zero_is_spend(raw: Any) -> None:
    assert spend_amount(raw) is None
    assert merge_spend(0.25, raw) == 0.25
    assert merge_spend(None, raw) is None


def test_merge_keeps_unknown_apart_from_zero() -> None:
    assert merge_spend(None, 0.0) == 0.0
    assert merge_spend(None, 0.5) == 0.5
    assert merge_spend(0.5, 0.25) == 0.75


def test_metadata_spend_reads_a_dict_and_a_model() -> None:
    assert metadata_spend({"spend_usd": 0.5}) == 0.5
    assert metadata_spend({"command_id": "x"}) is None
    assert metadata_spend(None) is None
    envelope = parse_command_envelope({"status": "success", "data": {}, "metadata": _metadata(spend_usd=0.5)})
    assert metadata_spend(envelope.metadata) == 0.5


# ── Composition adds what each child's envelope reports ─────────────────────


def test_do_adds_the_childs_spend() -> None:
    context = _context()
    assert context.spend_usd is None
    with patch(INVOKER) as get_invoker:
        get_invoker.return_value = _invoker_returning(
            {"status": "success", "data": {"ok": True}, "metadata": _metadata(spend_usd=0.02), "warnings": []}
        )
        context.do(_spend_target_cmd, data=SpendTestData())
        context.do(_spend_target_cmd, data=SpendTestData())
    assert context.spend_usd == pytest.approx(0.04)


def test_do_leaves_spend_unknown_when_the_child_priced_nothing() -> None:
    context = _context()
    with patch(INVOKER) as get_invoker:
        get_invoker.return_value = _invoker_returning(
            {"status": "success", "data": {"ok": True}, "metadata": _metadata(), "warnings": []}
        )
        context.do(_spend_target_cmd, data=SpendTestData())
    assert context.spend_usd is None


def test_a_child_that_failed_after_spending_still_counts() -> None:
    context = _context()
    with patch(INVOKER) as get_invoker:
        get_invoker.return_value = _invoker_returning({
            "status": "error",
            "data": None,
            "error": {"type": "ValueError", "message": "boom", "details": {}, "recoverable": False},
            "metadata": _metadata(spend_usd=0.03),
            "warnings": [],
        })
        with pytest.raises(CommandExecutionError):
            context.do(_spend_target_cmd, data=SpendTestData())
        data, error = context.maybe(_spend_target_cmd, data=SpendTestData())
    assert data is None and error is not None
    assert context.spend_usd == pytest.approx(0.06)


def test_join_adds_each_childs_spend_and_not_the_coordinators(in_memory_command_data) -> None:
    context = _context()
    with patch(INVOKER) as get_invoker:
        get_invoker.return_value = _invoker_returning({
            "status": "partial_success",
            "data": {
                "results": [
                    _child("a-1", 0.10),
                    _child("a-2", None),
                    _child("a-3", 0.05, error={"type": "TimeoutError", "message": "late", "details": {}}),
                ],
                "successful": 2,
                "failed": 1,
            },
            "error": {"type": "PartialGroupFailure", "message": "1 of 3 failed", "details": {}, "recoverable": True},
            # A coordinator's own figure is not read: the children's are, once each.
            "metadata": _metadata(command_type="core.gather", spend_usd=99.0),
            "warnings": [],
        })
        with pytest.raises(GatherExecutionError):
            context.join([(_spend_target_cmd, SpendTestData())] * 3, fail_fast=False)
    assert context.spend_usd == pytest.approx(0.15)
    assert [metadata_spend(m) for m in context.last_join_metadata] == [0.10, None, 0.05]


def test_apply_adds_each_childs_spend() -> None:
    context = _context()
    with patch(INVOKER) as get_invoker:
        get_invoker.return_value = _invoker_returning({
            "status": "success",
            "data": {"results": [_child("m-1", 0.01), _child("m-2", 0.02)], "successful": 2, "failed": 0},
            "metadata": _metadata(command_type="core.map"),
            "warnings": [],
        })
        context.apply(_spend_target_cmd, inputs=[{}, {}])
    assert context.spend_usd == pytest.approx(0.03)


# ── A replayed call adds what the live call did ─────────────────────────────


class _ReplayJournal:
    """A journal whose every call is a completed entry: what a re-entered body reads."""

    replaying = True

    def __init__(self, payloads: List[dict]) -> None:
        self._payloads = payloads
        self._next = 0

    def next_index(self) -> int:
        index = self._next
        self._next += 1
        return index

    def lookup(self, index: int, helper: str, command_type: str) -> Optional[dict]:
        return {"payload": self._payloads[index]}


def test_a_replayed_slice_counts_each_child_once() -> None:
    """Every slice runs on a new context, so the journal's envelopes are added once in the slice that returns."""
    do_payload = {"status": "success", "data": {"ok": True}, "metadata": _metadata(spend_usd=0.02), "warnings": []}
    # The gather-shaped envelope a suspended join is rebuilt as: children's envelopes, metadata of its own.
    join_payload = {
        "status": "success",
        "data": {"results": [_child("j-1", 0.10), _child("j-2", 0.20)], "total_commands": 2,
                 "successful_commands": 2, "failed_commands": 0},
        "error": None,
        "metadata": {"command_id": "c", "command_type": "core.gather", "execution_time_ms": 0.0},
    }
    totals = []
    for _slice in range(3):
        context = _context()
        context._continuation_journal = _ReplayJournal([do_payload, join_payload])
        with patch(INVOKER) as get_invoker:
            context.do(_spend_target_cmd, data=SpendTestData())
            context.join([(_spend_target_cmd, SpendTestData())] * 2)
            get_invoker.assert_not_called()
        totals.append(context.spend_usd)
    assert totals == [pytest.approx(0.32)] * 3


# ── A command's own envelope ────────────────────────────────────────────────


def _run(command: Any) -> Any:
    cmd = command(data=SpendTestData(), task_id="t", conversation_id="c")
    return parse_command_envelope(cmd._do_execute({}))


def test_the_envelope_carries_what_the_command_added() -> None:
    @motet.command()
    def spend_two_calls(data: SpendTestData, motet: MotetContext) -> dict:
        motet.add_spend(0.004)
        motet.add_spend(0.006)
        return {"ok": True}

    envelope = _run(spend_two_calls)
    assert envelope.metadata.spend_usd == pytest.approx(0.01)


def test_the_envelope_has_no_spend_when_nothing_was_priced() -> None:
    @motet.command()
    def spend_nothing(data: SpendTestData, motet: MotetContext) -> dict:
        motet.add_spend(None)
        return {"ok": True}

    envelope = _run(spend_nothing)
    assert envelope.metadata.spend_usd is None
    assert "spend_usd" not in envelope.model_dump(mode="json", exclude_none=True)["metadata"]


def test_a_command_that_raises_still_reports_its_spend() -> None:
    @motet.command()
    def spend_then_raise(data: SpendTestData, motet: MotetContext) -> dict:
        motet.add_spend(0.5)
        raise ValueError("boom")

    envelope = _run(spend_then_raise)
    assert envelope.status == "error"
    assert envelope.metadata.spend_usd == pytest.approx(0.5)


def test_a_priced_model_call_joins_the_commands_spend() -> None:
    from motet.core.commands.builtin import model as model_mod

    context = _context()
    with patch("motet.core.cost.track_model_result", side_effect=[0.0061, None]):
        priced = model_mod._track_inference_cost({"provider": "openai", "model_name": "gpt-image-2"}, context)
        unpriced = model_mod._track_inference_cost({"provider": "local", "model_name": "m"}, context)
    assert priced["cost_usd"] == 0.0061
    assert unpriced["cost_usd"] is None
    assert context.spend_usd == pytest.approx(0.0061)


# ── The turn's cost and its dollar rail ─────────────────────────────────────


def test_tool_spend_joins_the_turns_cost() -> None:
    usage = empty_usage_accumulator()
    usage["cost_usd"] = 0.0018  # the loop's own model calls
    added = accumulate_tool_spend(
        usage,
        ["core.image_generation", "core.http_get", "core.web_search"],
        [{"spend_usd": 0.00596}, {"command_id": "no-spend"}, {"spend_usd": 0.001}],
    )
    assert added == pytest.approx(0.00696)
    assert usage["cost_usd"] == pytest.approx(0.00876)
    assert SPAWN_COST_KEY not in usage
    assert rail_cost_usd(usage) == pytest.approx(0.00876)


def test_unpriced_tools_create_no_cost() -> None:
    usage = empty_usage_accumulator()
    assert accumulate_tool_spend(usage, ["core.http_get"], [{"command_id": "x"}, None]) == 0.0
    assert accumulate_tool_spend(usage, ["core.http_get"], Mock()) == 0.0
    assert "cost_usd" not in usage
    assert "cost_usd" not in usage_stream_fields(usage)


def test_spawned_children_are_shown_and_kept_off_the_rail() -> None:
    usage = empty_usage_accumulator()
    usage["cost_usd"] = 0.40
    accumulate_tool_spend(
        usage, ["core.spawn_agents", "core.web_search"], [{"spend_usd": 3.20}, {"spend_usd": 0.10}],
    )
    assert usage["cost_usd"] == pytest.approx(3.70)
    assert usage[SPAWN_COST_KEY] == pytest.approx(3.20)
    assert rail_cost_usd(usage) == pytest.approx(0.50)
    # The person sees the whole figure; the spawn bucket is the loop's own bookkeeping.
    assert usage_stream_fields(usage)["cost_usd"] == pytest.approx(3.70)
    assert SPAWN_COST_KEY not in usage_stream_fields(usage)
    assert SPAWN_COST_KEY not in usage_token_envelope(usage)


class _FakeMotet:
    def __init__(self) -> None:
        self.events: List[Dict[str, Any]] = []

    def stream_event(self, name: str, **fields: Any) -> None:
        self.events.append({"name": name, **fields})


def _loop_data(max_cost_usd: float) -> AgenticLoopData:
    return AgenticLoopData(
        input="research this", conversation_history=[], max_cost_usd=max_cost_usd, stream_key="task:t:response",
    )


def test_the_rail_stops_a_turn_on_its_tools_spend() -> None:
    usage = empty_usage_accumulator()
    usage["cost_usd"] = 0.30
    accumulate_tool_spend(usage, ["core.web_search"], [{"spend_usd": 0.25}])
    result = _maybe_stop_for_spend(
        _FakeMotet(), _loop_data(0.50), iterations_used=3, accumulated_usage=usage, accumulated_media=[],
    )
    assert result is not None and result["stop_reason"] == "max_cost"


def test_the_rail_does_not_stop_a_turn_on_its_spawned_childrens_spend() -> None:
    usage = empty_usage_accumulator()
    usage["cost_usd"] = 0.30
    accumulate_tool_spend(usage, ["core.spawn_agents"], [{"spend_usd": 5.00}])
    result = _maybe_stop_for_spend(
        _FakeMotet(), _loop_data(0.50), iterations_used=3, accumulated_usage=usage, accumulated_media=[],
    )
    assert result is None


# ── The two ledgers agree ───────────────────────────────────────────────────


def test_the_rolled_up_figure_equals_the_calls_the_spend_record_was_given() -> None:
    """A turn-shaped tree: a root that prices its own calls and waits for tools that price theirs.

    Every priced call goes to the spend record through ``track_model_result``
    (patched to keep the calls it was given). The root's envelope must report
    the same total, whatever the depth the call was made at.
    """
    from motet.core.commands.builtin import model as model_mod

    recorded: List[float] = []
    prices = iter([0.0005, 0.0009, 0.00596, 0.0004, 0.0125, 0.0003])

    def record(result: Dict[str, Any], **_kwargs: Any) -> Optional[float]:
        if result.get("model_name") == "unpriced":
            return None
        cost = next(prices)
        recorded.append(cost)
        return cost

    @motet.command()
    def ledger_model_call(data: SpendTestData, motet: MotetContext) -> dict:
        return model_mod._track_inference_cost({"provider": "p", "model_name": data.value}, motet)

    @motet.command()
    def ledger_tool(data: SpendTestData, motet: MotetContext) -> dict:
        motet.do(ledger_model_call, data=SpendTestData(value="image"))
        motet.do(ledger_model_call, data=SpendTestData(value="unpriced"))
        if data.value == "nested":
            motet.do(ledger_tool, data=SpendTestData(value="leaf"))
        return {"ok": True}

    @motet.command()
    def ledger_turn(data: SpendTestData, motet: MotetContext) -> dict:
        motet.do(ledger_model_call, data=SpendTestData(value="loop"))
        motet.do(ledger_tool, data=SpendTestData(value="nested"))
        motet.do(ledger_model_call, data=SpendTestData(value="loop"))
        motet.do(ledger_tool, data=SpendTestData(value="leaf"))
        return {"ok": True}

    def run_in_process(cmd: Any) -> Dict[str, Any]:
        return {"status": "completed", "result": cmd._do_execute({})}

    with patch(INVOKER) as get_invoker, patch("motet.core.cost.track_model_result", side_effect=record):
        get_invoker.return_value.execute_command.side_effect = run_in_process
        envelope = _run(ledger_turn)

    assert envelope.status == "success"
    assert len(recorded) == 5
    assert envelope.metadata.spend_usd == pytest.approx(sum(recorded))
