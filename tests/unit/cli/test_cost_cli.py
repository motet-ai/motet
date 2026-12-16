"""
Motet - Cost CLI Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-08

Description:
    ``motet cost seats``: calls ``/api/v1/cost/seats`` with the days,
    start and tenant asked, prints one line per day, tenant and role with
    seat-hours, GiB-hours, wakes and cold wakes and a total line, says so
    when there are no runs, and prints the raw response with ``--json``.

Dependencies:
    - motet_sdk.cli.cost: the cost_group Click group
    - click.testing.CliRunner: drives the command and captures its output

Usage:
    pytest tests/unit/cli/test_cost_cli.py -q

Notes:
    - The api fixture replaces api_request and get_api_headers and records each call.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest
from click.testing import CliRunner

from motet_sdk.cli.cost import cost_group

API = "http://localhost:8000"

SEATS = {
    "tenant_id": "acme", "start": "2026-10-01", "days": 7,
    "rows": [
        {"date": "2026-10-06", "tenant_id": "acme", "role": "manager", "seat_hours": 1.5, "seat_gib_hours": 1.5,
         "seat_wakes": 3, "seat_cold_wakes": 0},
        {"date": "2026-10-07", "tenant_id": "acme", "role": "worker", "seat_hours": 2.25, "seat_gib_hours": 4.5,
         "seat_wakes": 5, "seat_cold_wakes": 1},
    ],
    "totals": {"seat_hours": 3.75, "seat_gib_hours": 6.0, "seat_wakes": 8, "seat_cold_wakes": 1},
}


class _Resp:
    def __init__(self, payload: Any) -> None:
        self._payload = payload

    def json(self) -> Any:
        return self._payload


@pytest.fixture()
def api(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """``calls``: every request made; ``payload``: what the next request answers."""
    state = SimpleNamespace(calls=[], payload=SEATS)

    def _fake(method: str, url: str, **kwargs: Any) -> _Resp:
        state.calls.append({"method": method, "url": url, **kwargs})
        return _Resp(state.payload)

    monkeypatch.setattr("motet_sdk.cli.cost.get_api_headers", lambda: {"Authorization": "Bearer t"})
    monkeypatch.setattr("motet_sdk.cli.cost.api_request", _fake)
    return state


def test_seats_prints_a_line_per_day_and_role_and_the_total(api: SimpleNamespace) -> None:
    result = CliRunner().invoke(cost_group, ["seats", "--days", "7", "--start", "2026-10-01", "--tenant-id", "acme",
                                             "--api-url", API])
    assert result.exit_code == 0, result.output
    call = api.calls[-1]
    assert (call["method"], call["url"]) == ("GET", f"{API}/api/v1/cost/seats")
    assert call["params"] == {"days": 7, "start": "2026-10-01", "tenant_id": "acme"}
    lines = result.output.splitlines()
    assert lines[0] == "Seat time for acme, 7 day(s) from 2026-10-01"
    assert lines[2].split() == ["2026-10-06", "acme", "manager", "1.50", "1.50", "3", "0"]
    assert lines[3].split() == ["2026-10-07", "acme", "worker", "2.25", "4.50", "5", "1"]
    assert lines[4].split() == ["TOTAL", "3.75", "6.00", "8", "1"]


def test_seats_with_no_runs_and_as_json(api: SimpleNamespace) -> None:
    runner = CliRunner()
    raw = runner.invoke(cost_group, ["seats", "--json", "--api-url", API])
    assert raw.exit_code == 0 and json.loads(raw.output) == SEATS
    assert api.calls[-1]["params"] == {"days": 7}
    api.payload = {"tenant_id": "acme", "start": "2026-10-07", "days": 1, "rows": [], "totals": {}}
    empty = runner.invoke(cost_group, ["seats", "--days", "1", "--api-url", API])
    assert empty.exit_code == 0 and empty.output.splitlines()[-1] == "No seat runs."
    assert runner.invoke(cost_group, ["seats", "--days", "93", "--api-url", API]).exit_code != 0
