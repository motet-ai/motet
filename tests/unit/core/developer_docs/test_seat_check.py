"""
Motet - Tests for the developer docs seat check

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-10

Description:
    Unit tests for ``motet.core.developer_docs.seat_check``: reading the
    page ids out of a ``core.tool_execution`` answer of ``core.docs_read``,
    comparing them with the pages this process holds, the command it
    dispatches, and the report line and exit status of ``main``.

Dependencies:
    - pytest: the runner, monkeypatch and capsys
    - motet.core.developer_docs.seat_check: the module under test

Usage:
    pytest tests/unit/core/developer_docs/test_seat_check.py -q

Notes:
    - No seat and no Valkey: the dispatch is replaced by a function that
      keeps the command it was given.
"""

from __future__ import annotations

import json
from typing import Any, Dict, List

import pytest

from motet.core.developer_docs import seat_check


def _answer(ids: List[str], **over: Any) -> Dict[str, Any]:
    """The data of a tool_execution answer whose tool listed ``ids``."""
    return {"tool_name": "core.docs_read", "tool_outcome": {"status": "success"},
            "result": {"status": "success", "result": {"mode": "list", "hint": "", "items": [{"id": i} for i in ids], **over}}}


def test_the_catalog_ids_are_read_from_the_tools_answer() -> None:
    assert seat_check.catalog_ids(_answer(["workspaces", "credentials"])) == ["credentials", "workspaces"]
    assert seat_check.catalog_ids(_answer([])) == []  # a seat with no pages answers an empty catalog, not an error


def test_an_answer_that_is_no_catalog_is_raised_with_what_the_seat_said() -> None:
    with pytest.raises(RuntimeError, match="outcome 'denied'"):
        seat_check.catalog_ids({"tool_outcome": {"status": "denied", "code": "policy"}})
    with pytest.raises(RuntimeError, match="answered an error: Developer docs not available"):
        seat_check.catalog_ids({"result": {"status": "error", "result": {"status": "error", "error": "Developer docs not available"}}})
    with pytest.raises(RuntimeError, match="answered no catalog"):
        seat_check.catalog_ids({"result": {"result": {"mode": "search", "items": []}}})
    with pytest.raises(RuntimeError, match="answered no catalog"):
        seat_check.catalog_ids({"result": "text"})


def test_a_seat_with_every_page_passes_and_extra_pages_are_no_failure() -> None:
    report = seat_check.compare(["a", "b"], ["a", "b", "c"])
    assert report == {"ok": True, "pages_here": 2, "pages_on_seat": 3, "missing": [], "missing_count": 0, "problem": ""}


def test_a_seat_with_no_pages_fails_and_says_what_it_means() -> None:
    report = seat_check.compare(["a", "b"], [])
    assert not report["ok"] and report["missing_count"] == 2
    assert "lists no documentation pages (2 here)" in report["problem"] and "docs/developer_onboarding" in report["problem"]


def test_missing_pages_are_named_up_to_a_few_and_counted() -> None:
    here = [f"page-{n:02d}" for n in range(12)]
    report = seat_check.compare(here, here[:4])
    assert not report["ok"] and report["missing_count"] == 8 and report["missing"] == here[4:9]
    assert "4 of the 12" in report["problem"] and "page-04" in report["problem"] and "and 3 more" in report["problem"]


def test_a_container_without_pages_cannot_hold_a_seat_to_anything() -> None:
    report = seat_check.compare([], [])
    assert not report["ok"] and "this container holds no documentation pages" in report["problem"]


def test_the_check_runs_the_docs_tool_untargeted_as_the_deploy_check(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.workers import command_invoker

    sent: Dict[str, Any] = {}

    class _Invoker:
        def initialize(self) -> None:
            sent["initialized"] = True

        def execute_command(self, command: Any, **kwargs: Any) -> Dict[str, Any]:
            sent["command"], sent["kwargs"] = command, kwargs
            return {"status": "completed", "worker_id": "core_w1",
                    "result": {"status": "success", "data": _answer(["credentials", "workspaces"])}}

    monkeypatch.setattr(command_invoker, "new_global_invoker", _Invoker())
    monkeypatch.setattr(seat_check, "pages_here", lambda: ["credentials", "workspaces"])
    report = seat_check.check_seat_docs()
    assert report["ok"] and report["worker_id"] == "core_w1" and report["tenant_id"] == "operator"
    command = sent["command"]
    assert sent["initialized"] and sent["kwargs"] == {}  # no target: routed like any tool call, a seat started on demand
    context = command.distributed_context
    assert context.tenant_id == "operator" and context.principal_id == "system:deploy-check"
    assert command.data.tool_name == "core.docs_read" and command.data.parameters == {}


def test_main_prints_the_report_and_exits_by_it(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    def _line() -> Dict[str, Any]:
        out = capsys.readouterr().out.strip().splitlines()[-1]
        assert out.startswith(seat_check.REPORT_MARKER + " ")
        return json.loads(out[len(seat_check.REPORT_MARKER) + 1:])

    monkeypatch.setattr(seat_check, "pages_here", lambda: ["a", "b"])
    monkeypatch.setattr(seat_check, "pages_on_seat", lambda tenant: {"ids": ["a", "b"], "worker_id": "core_w1"})
    assert seat_check.main([]) == 0 and _line()["ok"] is True
    monkeypatch.setattr(seat_check, "pages_on_seat", lambda tenant: {"ids": [], "worker_id": "core_w1"})
    assert seat_check.main(["--tenant", "acme"]) == 1
    failed = _line()
    assert failed["ok"] is False and failed["tenant_id"] == "acme" and failed["pages_on_seat"] == 0

    def _raises(tenant: str) -> Dict[str, Any]:
        raise RuntimeError("no worker answered")

    monkeypatch.setattr(seat_check, "pages_on_seat", _raises)
    assert seat_check.main([]) == 2
    assert _line() == {"tenant_id": "operator", "ok": False, "error": "RuntimeError: no worker answered"}
