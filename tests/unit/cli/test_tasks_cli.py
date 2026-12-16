"""
Motet - Tasks CLI Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-08

Description:
    Unit tests for ``motet tasks`` live/get/cancel commands.

Dependencies:
    - pytest: Test framework
    - click.testing: CliRunner
    - motet_sdk.cli.tasks: tasks_group
"""

from __future__ import annotations

from typing import Any, Dict, List

import pytest
from click.testing import CliRunner

from motet_sdk.cli.tasks import tasks_group

API = "http://localhost:8000"


class _Resp:
    def __init__(self, payload: Dict[str, Any]) -> None:
        self._payload = payload

    def json(self) -> Dict[str, Any]:
        return self._payload


def _patch_api(
    monkeypatch: pytest.MonkeyPatch,
    payload: Dict[str, Any],
) -> Dict[str, Any]:
    captured: Dict[str, Any] = {}

    def _fake_api_request(*args: Any, **kwargs: Any) -> _Resp:
        captured["args"] = args
        captured["kwargs"] = kwargs
        return _Resp(payload)

    monkeypatch.setattr(
        "motet_sdk.cli.tasks.get_api_headers",
        lambda: {"Authorization": "Bearer t"},
    )
    monkeypatch.setattr("motet_sdk.cli.tasks.api_request", _fake_api_request)
    return captured


def _invoke(args: List[str]) -> Any:
    return CliRunner().invoke(tasks_group, args)


def test_tasks_help_lists_commands() -> None:
    result = _invoke(["--help"])
    assert result.exit_code == 0
    for name in ("live", "get", "cancel"):
        assert name in result.output
    assert sorted(tasks_group.commands) == ["cancel", "get", "live", "result", "watch"]


def test_tasks_live_include_cancelled(monkeypatch: pytest.MonkeyPatch) -> None:
    captured = _patch_api(monkeypatch, {"count": 0, "tasks": []})
    result = _invoke(["live", "--include-cancelled", "--api-url", API])
    assert result.exit_code == 0, result.output
    assert captured["args"][:2] == ("GET", f"{API}/api/v1/tasks/live")
    assert captured["kwargs"]["params"] == {"include_cancelled": True}


def test_tasks_live(monkeypatch: pytest.MonkeyPatch) -> None:
    captured = _patch_api(
        monkeypatch,
        {
            "count": 1,
            "tasks": [
                {
                    "task_id": "task-1",
                    "status": "running",
                    "command_type": "core.agent_turn",
                    "conversation_id": "conv-1",
                }
            ],
        },
    )
    result = _invoke(
        ["live", "--conversation-id", "conv-1", "--api-url", API]
    )
    assert result.exit_code == 0, result.output
    assert captured["args"][:2] == ("GET", f"{API}/api/v1/tasks/live")
    assert captured["kwargs"]["params"] == {"conversation_id": "conv-1"}
    assert "task-1" in result.output
    assert "core.agent_turn" in result.output


def test_tasks_live_json(monkeypatch: pytest.MonkeyPatch) -> None:
    captured = _patch_api(monkeypatch, {"count": 0, "tasks": []})
    result = _invoke(["live", "--json", "--api-url", API])
    assert result.exit_code == 0, result.output
    assert captured["args"][:2] == ("GET", f"{API}/api/v1/tasks/live")
    assert '"count": 0' in result.output


def test_tasks_get(monkeypatch: pytest.MonkeyPatch) -> None:
    captured = _patch_api(
        monkeypatch,
        {"task_id": "task-abc", "status": "running"},
    )
    result = _invoke(["get", "task-abc", "--api-url", API])
    assert result.exit_code == 0, result.output
    assert captured["args"][:2] == ("GET", f"{API}/api/v1/tasks/task-abc")
    assert "task-abc" in result.output


def test_tasks_cancel(monkeypatch: pytest.MonkeyPatch) -> None:
    captured = _patch_api(
        monkeypatch,
        {
            "task_id": "task-abc",
            "status": "cancelled",
            "control": {"action": "cancel"},
        },
    )
    result = _invoke(
        ["cancel", "task-abc", "--reason", "user stop", "--api-url", API]
    )
    assert result.exit_code == 0, result.output
    assert captured["args"][:2] == (
        "POST",
        f"{API}/api/v1/tasks/task-abc/cancel",
    )
    assert captured["kwargs"]["json"] == {"reason": "user stop"}
    assert '"status": "cancelled"' in result.output


def test_tasks_cancel_without_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    captured = _patch_api(
        monkeypatch,
        {"task_id": "task-xyz", "status": "cancelled", "control": {}},
    )
    result = _invoke(["cancel", "task-xyz", "--api-url", API])
    assert result.exit_code == 0, result.output
    assert captured["kwargs"]["json"] == {}


def test_tasks_watch_prints_each_frame_and_resumes_after_an_entry(monkeypatch: pytest.MonkeyPatch) -> None:
    lines = [": keepalive", "", "id: 1-0", "event: token", 'data: {"t": "Hel"}', "",
             "id: 2-0", "event: task_end", 'data: {"status": "completed"}', ""]
    captured: Dict[str, Any] = {}

    class _Stream:
        def iter_lines(self, decode_unicode: bool = False) -> Any:
            return iter(lines)

    def _fake(*args: Any, **kwargs: Any) -> _Stream:
        captured["args"], captured["kwargs"] = args, kwargs
        return _Stream()

    monkeypatch.setattr("motet_sdk.cli.tasks.get_api_headers", lambda: {"Authorization": "Bearer t"})
    monkeypatch.setattr("motet_sdk.cli.tasks.api_request", _fake)
    result = _invoke(["watch", "task-1", "--after", "0-5", "--api-url", API])
    assert result.exit_code == 0, result.output
    assert result.output.splitlines() == ['1-0 token: {"t": "Hel"}', '2-0 task_end: {"status": "completed"}']
    assert captured["args"] == ("GET", f"{API}/api/v1/tasks/task-1/events")
    assert captured["kwargs"]["headers"]["Last-Event-ID"] == "0-5" and captured["kwargs"]["stream"] is True


def test_tasks_result(monkeypatch: pytest.MonkeyPatch) -> None:
    captured = _patch_api(monkeypatch, {"task_id": "task-1", "status": "completed", "result": {"answer": 42}})
    result = _invoke(["result", "task-1", "--api-url", API])
    assert result.exit_code == 0 and '"answer": 42' in result.output
    assert captured["args"] == ("GET", f"{API}/api/v1/tasks/task-1/result")
