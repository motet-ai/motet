"""
Motet - Logs CLI Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-08

Description:
    ``motet logs`` calls ``/api/v1/logs`` with the filters given, turns
    ``--since 15m`` into an ISO time, follows ``next_cursor`` through every
    page, prints one line per log line (or JSON with ``--json``), and
    refuses a time it cannot read. ``--follow`` prints the store's window,
    then polls ``/api/v1/logs/live`` from ``last_t`` without printing a
    line twice, and says once when a host does not answer.

Dependencies:
    - motet_sdk.cli.logs; click.testing.CliRunner

Usage:
    pytest tests/unit/cli/test_logs_cli.py -q

Notes:
    - The api fixture answers pages in order and records each call.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, List

import pytest
from click.testing import CliRunner

from motet_sdk.cli.logs import logs_command, parse_when

API = "http://localhost:8000"


def _line(t: float, text: str) -> dict:
    return {"t": t, "time": datetime.fromtimestamp(t, tz=timezone.utc).isoformat(timespec="milliseconds"),
            "seat": "bundle_1", "role": "bundle", "source": "bundle", "stream": "stderr", "line": text}


class _Resp:
    def __init__(self, payload: Any) -> None:
        self._payload = payload

    def json(self) -> Any:
        return self._payload


@pytest.fixture()
def api(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    state = SimpleNamespace(calls=[], pages=[
        {"lines": [_line(1791400000.5, "Traceback (most recent call last):")], "next_cursor": "1791400000.5:1"},
        {"lines": [_line(1791400001.0, "ValueError: boom")], "next_cursor": None},
    ])

    def _fake(method: str, url: str, **kwargs: Any) -> _Resp:
        state.calls.append({"method": method, "url": url, **kwargs})
        return _Resp(state.pages[len(state.calls) - 1])

    monkeypatch.setattr("motet_sdk.cli.logs.get_api_headers", lambda: {"Authorization": "Bearer t"})
    monkeypatch.setattr("motet_sdk.cli.logs.api_request", _fake)
    return state


def test_logs_pass_the_filters_and_follow_every_page(api: SimpleNamespace) -> None:
    result = CliRunner().invoke(logs_command, ["--since", "2026-10-07T12:00:00Z", "--source", "bundle",
                                               "--role", "bundle", "--command", "cmd-1", "--api-url", API])
    assert result.exit_code == 0, result.output
    first, second = api.calls
    assert first["url"] == f"{API}/api/v1/logs"
    assert first["params"] == {"channel": "tenant", "limit": 500, "role": "bundle", "source": "bundle",
                               "command_id": "cmd-1", "since": "2026-10-07T12:00:00+00:00"}
    assert second["params"]["cursor"] == "1791400000.5:1"
    lines = result.output.splitlines()
    assert lines[0].split()[1:4] == ["bundle_1", "bundle", "bundle/stderr"] and lines[1].endswith("ValueError: boom")


def test_logs_as_json_and_relative_times(api: SimpleNamespace) -> None:
    result = CliRunner().invoke(logs_command, ["--json", "--api-url", API])
    assert result.exit_code == 0 and [json.loads(line)["line"] for line in result.output.splitlines()] == [
        "Traceback (most recent call last):", "ValueError: boom"]
    now = datetime(2026, 10, 7, 12, 0, tzinfo=timezone.utc)
    assert parse_when("15m", now=now) == "2026-10-07T11:45:00+00:00"
    assert parse_when("1d", now=now) == "2026-10-06T12:00:00+00:00"
    assert CliRunner().invoke(logs_command, ["--since", "yesterday", "--api-url", API]).exit_code != 0


def test_follow_prints_the_store_then_the_hosts_lines_once(monkeypatch: pytest.MonkeyPatch) -> None:
    import motet_sdk.cli.logs as logs_mod

    calls: List[dict] = []
    store = [{"lines": [_line(1791400000.5, "from the store")], "next_cursor": None}]
    live = [
        {"lines": [_line(1791400000.5, "from the store"), _line(1791400002.0, "only live")], "last_t": 1791400010.0,
         "skipped": 0, "unreachable_hosts": ["fc-host-2"]},
        {"lines": [_line(1791400000.5, "from the store")], "last_t": 1791400012.0, "skipped": 3,
         "unreachable_hosts": ["fc-host-2"]},
    ]

    def _fake(method: str, url: str, **kwargs: Any) -> _Resp:
        calls.append({"url": url, **kwargs})
        return _Resp((live if url.endswith("/live") else store).pop(0))

    monkeypatch.setattr(logs_mod, "get_api_headers", lambda: {})
    monkeypatch.setattr(logs_mod, "api_request", _fake)
    monkeypatch.setattr(logs_mod.time, "sleep", lambda s: None)
    real = logs_mod._follow_live
    monkeypatch.setattr(logs_mod, "_follow_live", lambda *a, **k: real(*a, polls=2, **k))
    result = CliRunner().invoke(logs_command, ["--follow", "--source", "bundle", "--api-url", API])
    assert result.exit_code == 0, result.output
    printed = [line.split("bundle/stderr", 1)[1].strip() for line in result.stdout.splitlines()]
    # the first live read overlaps the store and skips what it printed; a later read prints what is new
    assert printed == ["from the store", "only live", "from the store"]
    first_live, second_live = calls[1]["params"], calls[2]["params"]
    assert first_live["source"] == "bundle" and first_live["limit"] == 2000 and "channel" not in first_live
    assert second_live["after"] == 1791400010.0
    assert result.stderr.count("fc-host-2") == 1 and "3 lines came faster" in result.stderr
