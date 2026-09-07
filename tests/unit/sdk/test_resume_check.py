"""
Motet - run_resume_check Harness Unit Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-09-04

Description:
    Unit coverage for the SDK resume-check harness: a contract-compliant
    resumable body passes with one forced suspend/resume per suspend=True
    call and exactly-once child execution; unstable call order fails closed
    with ResumeCheckError; recorded child errors replay at the same call
    site (do raises, maybe returns the error tuple); dispatch is journaled
    so replay does not re-fire; and canned child_results short-circuit
    child execution.

Dependencies:
    - pytest
    - motet_sdk.resume_check
"""

from __future__ import annotations

import itertools
from typing import Any, Dict

import pytest

from motet_sdk import (
    CommandExecutionError,
    ResumeCheckError,
    ResumeCheckReport,
    run_resume_check,
)


# --- child command bodies (plain functions, SDK-style) ----------------------


def fetch_item(data: Dict[str, Any]) -> Dict[str, Any]:
    return {"item": data["name"].upper()}


def flaky_child(data: Dict[str, Any]) -> Dict[str, Any]:
    raise RuntimeError("upstream unavailable")


def notify(data: Dict[str, Any]) -> Dict[str, Any]:
    return {"sent": True}


# --- resumable bodies under test ---------------------------------------------


def compliant_body(data: Dict[str, Any], motet: Any) -> Dict[str, Any]:
    first = motet.do(fetch_item, {"name": "a"}, suspend=True)
    second = motet.do(fetch_item, {"name": first["item"].lower() + "b"},
                      suspend=True)
    batch = motet.apply(fetch_item, inputs=[{"name": f"i{n}"} for n in range(3)],
                        suspend=True)
    ids = motet.dispatch([(notify, {"msg": "done"})])
    return {
        "first": first["item"],
        "second": second["item"],
        "batch": [b["item"] for b in batch],
        "dispatched": ids,
    }


def test_compliant_body_passes() -> None:
    report = run_resume_check(compliant_body, {"seed": 1})
    assert isinstance(report, ResumeCheckReport)
    assert report.resume_count == 3  # one per suspend=True call
    assert report.journal_entries == 4  # 2 do + 1 apply + 1 dispatch
    # 2 do children + 3 apply children + 1 dispatch child, each exactly once
    assert report.child_executions == 6
    assert report.result["first"] == "A"
    assert report.result["second"] == "AB"
    assert report.result["batch"] == ["I0", "I1", "I2"]
    assert len(report.result["dispatched"]) == 1


def test_unstable_call_order_fails_closed() -> None:
    flip = itertools.count()

    def unstable_body(data: Dict[str, Any], motet: Any) -> Dict[str, Any]:
        # Branch on out-of-journal state: call order differs across re-entry.
        if next(flip) == 0:
            motet.do(fetch_item, {"name": "a"}, suspend=True)
        else:
            motet.apply(fetch_item, inputs=[{"name": "a"}], suspend=True)
        return {"ok": True}

    with pytest.raises(ResumeCheckError, match="journal mismatch at call #0"):
        run_resume_check(unstable_body, {})


def test_child_error_replays_at_same_call_site() -> None:
    observed: Dict[str, int] = {"handled": 0}

    def body(data: Dict[str, Any], motet: Any) -> Dict[str, Any]:
        try:
            motet.do(flaky_child, {"x": 1}, suspend=True)
        except CommandExecutionError:
            observed["handled"] += 1
        after = motet.do(fetch_item, {"name": "z"}, suspend=True)
        return {"after": after["item"], "handled": observed["handled"]}

    report = run_resume_check(body, {})
    # The error was raised live once and replayed once (second re-entry),
    # both times through the author's except clause.
    assert report.result["after"] == "Z"
    assert report.result["handled"] == 2
    # flaky_child ran exactly once despite two raises observed.
    assert report.child_executions == 2


def test_maybe_returns_error_tuple_live_and_on_replay() -> None:
    def body(data: Dict[str, Any], motet: Any) -> Dict[str, Any]:
        value, error = motet.maybe(flaky_child, {"x": 1}, suspend=True)
        assert value is None
        assert error is not None and error["type"] == "RuntimeError"
        after = motet.do(fetch_item, {"name": "q"}, suspend=True)
        return {"after": after["item"]}

    report = run_resume_check(body, {})
    assert report.result["after"] == "Q"
    assert report.resume_count == 2


def test_dispatch_not_refired_on_replay() -> None:
    fired: Dict[str, int] = {"count": 0}

    def counted_notify(data: Dict[str, Any]) -> Dict[str, Any]:
        fired["count"] += 1
        return {"sent": True}

    def body(data: Dict[str, Any], motet: Any) -> Dict[str, Any]:
        ids = motet.dispatch([(counted_notify, {"msg": "hi"})])
        motet.do(fetch_item, {"name": "a"}, suspend=True)
        return {"ids": ids}

    report = run_resume_check(body, {})
    assert fired["count"] == 1  # replay returned journaled ids, no re-fire
    assert len(report.result["ids"]) == 1
    assert report.resume_count == 1


def test_canned_child_results_by_label() -> None:
    def body(data: Dict[str, Any], motet: Any) -> Dict[str, Any]:
        page = motet.do(fetch_item, {"name": "a"}, suspend=True)
        return {"page": page}

    report = run_resume_check(
        body, {}, child_results={"fetch_item": {"item": "CANNED"}}
    )
    assert report.result["page"] == {"item": "CANNED"}


def test_body_without_context_param_rejected() -> None:
    def data_only_body(data: Dict[str, Any]) -> Dict[str, Any]:
        return {}

    with pytest.raises(ResumeCheckError, match="second parameter"):
        run_resume_check(data_only_body, {})


def test_parked_calls_do_not_suspend() -> None:
    def body(data: Dict[str, Any], motet: Any) -> Dict[str, Any]:
        cheap = motet.do(fetch_item, {"name": "c"})  # parked, no suspend
        slow = motet.do(fetch_item, {"name": "s"}, suspend=True)
        return {"cheap": cheap["item"], "slow": slow["item"]}

    report = run_resume_check(body, {})
    assert report.resume_count == 1
    assert report.result == {"cheap": "C", "slow": "S"}


def test_replaying_gates_side_effects_exactly_once() -> None:
    """``motet.replaying`` is True while re-entry fast-forwards the journal:
    an emit gated on it fires once per glue segment across all slices."""
    emitted: list = []

    def body(data: Dict[str, Any], motet: Any) -> Dict[str, Any]:
        if not motet.replaying:
            emitted.append("before-first")
        first = motet.do(fetch_item, {"name": "a"}, suspend=True)
        if not motet.replaying:
            emitted.append("between")
        second = motet.do(fetch_item, {"name": "b"}, suspend=True)
        if not motet.replaying:
            emitted.append("after-last")
        return {"first": first["item"], "second": second["item"]}

    report = run_resume_check(body, {})
    assert report.resume_count == 2
    # Each segment emitted exactly once despite three body entries.
    assert emitted == ["before-first", "between", "after-last"]
