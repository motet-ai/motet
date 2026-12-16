"""
Motet - Schedules CLI Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-08

Description:
    ``motet schedules create`` sends --max-executions and --until as
    max_executions and recurring_until, and ``schedules list`` shows runs as
    count/max and the end time.

Dependencies:
    - pytest: Test framework
    - click.testing: CliRunner
    - motet_sdk.cli.schedules: schedules_group

Usage:
    pytest tests/unit/cli/test_schedules_cli.py -q
"""

from __future__ import annotations

from typing import Any, Dict, List

import pytest
from click.testing import CliRunner

from motet_sdk.cli.schedules import schedules_group

API = "http://localhost:8000"


class _Resp:
    def __init__(self, payload: Dict[str, Any]) -> None:
        self._payload = payload

    def json(self) -> Dict[str, Any]:
        return self._payload


def _patch_api(monkeypatch: pytest.MonkeyPatch, payload: Dict[str, Any]) -> Dict[str, Any]:
    captured: Dict[str, Any] = {}

    def _fake_api_request(*args: Any, **kwargs: Any) -> _Resp:
        captured["args"] = args
        captured["kwargs"] = kwargs
        return _Resp(payload)

    monkeypatch.setattr("motet_sdk.cli.schedules.get_api_headers", lambda: {"Authorization": "Bearer t"})
    monkeypatch.setattr("motet_sdk.cli.schedules.api_request", _fake_api_request)
    return captured


def _invoke(args: List[str]) -> Any:
    return CliRunner().invoke(schedules_group, args)


def test_create_sends_both_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    captured = _patch_api(monkeypatch, {"schedule_id": "s1"})
    result = _invoke([
        "create", "--command-type", "core.current_time", "--schedule-type", "recurring",
        "--interval-seconds", "3600", "--max-executions", "24", "--until", "2026-12-31T00:00:00Z",
        "--api-url", API,
    ])
    assert result.exit_code == 0, result.output
    assert captured["args"][:2] == ("POST", f"{API}/api/v1/schedules/")
    payload = captured["kwargs"]["json"]
    assert payload["max_executions"] == 24
    assert payload["recurring_until"] == "2026-12-31T00:00:00Z"


def test_create_without_limits_sends_neither(monkeypatch: pytest.MonkeyPatch) -> None:
    captured = _patch_api(monkeypatch, {"schedule_id": "s1"})
    result = _invoke([
        "create", "--command-type", "core.current_time", "--schedule-type", "recurring",
        "--interval-seconds", "60", "--api-url", API,
    ])
    assert result.exit_code == 0, result.output
    assert "max_executions" not in captured["kwargs"]["json"]
    assert "recurring_until" not in captured["kwargs"]["json"]


def test_create_refuses_max_executions_below_one(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_api(monkeypatch, {"schedule_id": "s1"})
    result = _invoke([
        "create", "--command-type", "core.current_time", "--schedule-type", "recurring",
        "--interval-seconds", "60", "--max-executions", "0", "--api-url", API,
    ])
    assert result.exit_code != 0


def test_list_shows_runs_against_the_limit_and_the_end(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_api(monkeypatch, {
        "total_schedules": 2,
        "schedules": [
            {"schedule_id": "s1", "schedule_type": "recurring", "status": "active", "command_type": "core.current_time",
             "execution_count": 2, "max_executions": 5, "recurring_until": "2026-12-31T00:00:00+00:00"},
            {"schedule_id": "s2", "schedule_type": "recurring", "status": "active", "command_type": "core.current_time",
             "execution_count": 7, "max_executions": None, "recurring_until": None},
        ],
    })
    result = _invoke(["list", "--api-url", API])
    assert result.exit_code == 0, result.output
    lines = result.output.splitlines()
    (s1,) = [line for line in lines if "s1" in line]
    (s2,) = [line for line in lines if "s2" in line]
    assert "runs=2/5" in s1 and "until=2026-12-31T00:00:00+00:00" in s1
    assert "runs=7" in s2 and "until=-" in s2
