"""
Motet - Tests: the turn's history-sent record

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-05

Description:
    Holds the record that says how much of a conversation a turn's model was
    sent (``history_sent``):

      - it is built from ``core.prepare_context``'s ``context_info`` and the
        turn's usage: history tokens, the history size and its limit, the
        earlier turns sent, the turns left out (the count the model's
        earlier-turns line gives), prompt and cached tokens;
      - a stored or framed record keeps only its known fields;
      - ``complete_agent_turn`` puts it on the ``end`` frame and the result.

Dependencies:
    - motet.core.conversations.history_sent: the record and its coercion
    - motet.core.orchestration.turn.complete: the terminal frame

Usage:
    pytest tests/unit/core/orchestration/test_history_sent.py -q
"""

from __future__ import annotations

from typing import Any, Dict
from unittest.mock import Mock

import pytest

from motet.core.conversations.history_sent import coerce_history_sent, history_sent_record


def _context_info(**extra: Any) -> Dict[str, Any]:
    info: Dict[str, Any] = {
        "token_budget": 80_000,
        "history_tokens": 24_100,
        "token_count": 24_050,
        "turns_kept": 13,
        "turns_dropped": 0,
        "system_messages_kept": 2,
    }
    info.update(extra)
    return info


def test_record_reads_context_info_and_usage() -> None:
    record = history_sent_record(
        _context_info(),
        limited_by="setting",
        usage={"prompt_tokens": 51_000, "cache_read_tokens": 49_980, "completion_tokens": 300},
    )
    assert record == {
        "tokens": 24_100,
        "size": 80_000,
        "limited_by": "setting",
        "turns_sent": 12,
        "turns_left_out": 0,
        "prompt_tokens": 51_000,
        "cache_read_tokens": 49_980,
    }


def test_record_turns_left_out_is_the_earlier_turns_count() -> None:
    record = history_sent_record(
        _context_info(turns_dropped=40, turns_kept=61, earlier_turns=59),
        limited_by="price_step",
        usage=None,
    )
    assert record is not None
    assert record["turns_sent"] == 60
    assert record["turns_left_out"] == 59
    assert "prompt_tokens" not in record and "cache_read_tokens" not in record


def test_record_first_turn_sends_no_earlier_turns() -> None:
    record = history_sent_record(_context_info(turns_kept=1, history_tokens=900), limited_by="setting", usage={})
    assert record is not None
    assert record["turns_sent"] == 0
    assert record["turns_left_out"] == 0


def test_record_without_a_size_has_no_limit() -> None:
    info = {"token_count": 1_200, "token_budget_applied": False}
    record = history_sent_record(info, limited_by="setting", usage={"prompt_tokens": 1_300})
    assert record == {"tokens": 1_200, "turns_left_out": 0, "prompt_tokens": 1_300}


@pytest.mark.parametrize("info", [None, {}, {"history_tokens": "many"}, {"token_count": -1}])
def test_record_is_none_without_a_token_count(info: Any) -> None:
    assert history_sent_record(info, limited_by="setting", usage={"prompt_tokens": 10}) is None


def test_coerce_keeps_known_fields_only() -> None:
    raw = {
        "tokens": 24_100.0,
        "size": 80_000,
        "limited_by": " setting ",
        "turns_sent": 12,
        "turns_left_out": True,
        "prompt_tokens": -5,
        "cache_read_tokens": 49_980,
        "secret": "x",
    }
    assert coerce_history_sent(raw) == {
        "tokens": 24_100,
        "size": 80_000,
        "limited_by": "setting",
        "turns_sent": 12,
        "cache_read_tokens": 49_980,
    }
    assert coerce_history_sent({"size": 80_000}) is None
    assert coerce_history_sent("24k") is None


def _complete(monkeypatch: pytest.MonkeyPatch, *, parent: Any, history_sent: Any) -> tuple[Mock, Dict[str, Any]]:
    from motet.core.orchestration.turn import complete
    import motet.core.oversight.checks as checks

    monkeypatch.setattr(checks, "check_reply", lambda *a, **k: None)
    motet = Mock()
    motet.artifact_store = None
    turn_result = {"final_response": "hello", "cost_usd": 0.01, "usage": {"prompt_tokens": 100}}
    response = complete.complete_agent_turn(
        motet, turn_result, "hello", "core.default", parent, {"token_count": 10}, {},
        history_sent=history_sent,
    )
    return motet, response


def test_end_frame_and_result_carry_history_sent(monkeypatch: pytest.MonkeyPatch) -> None:
    record = {"tokens": 24_100, "size": 80_000, "limited_by": "setting", "turns_sent": 12, "turns_left_out": 0}
    motet, response = _complete(monkeypatch, parent=None, history_sent=record)
    args, kwargs = motet.stream_event.call_args
    assert args == ("end",)
    assert kwargs["history_sent"] == record
    assert kwargs["cost_usd"] == pytest.approx(0.01)
    assert response["history_sent"] == record


def test_nested_turn_frame_carries_history_sent(monkeypatch: pytest.MonkeyPatch) -> None:
    record = {"tokens": 900, "turns_left_out": 0}
    motet, _ = _complete(monkeypatch, parent="cmd-parent", history_sent=record)
    args, kwargs = motet.stream_event.call_args
    assert args == ("agent_turn_complete",)
    assert kwargs["history_sent"] == record


def test_end_frame_omits_history_sent_when_none(monkeypatch: pytest.MonkeyPatch) -> None:
    motet, response = _complete(monkeypatch, parent=None, history_sent=None)
    _, kwargs = motet.stream_event.call_args
    assert "history_sent" not in kwargs
    assert "history_sent" not in response
