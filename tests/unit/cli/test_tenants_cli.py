"""
Motet - Tenants CLI Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-18

Description:
    Unit tests for ``motet tenants seat-budget``: it shows the budget, or
    sets the limit, and with ``--json`` prints the API's answer either way.
    ``motet tenants plan`` reads the plan with no options and sends only
    the values it is given (``default`` as the tier's) otherwise;
    ``motet tenants plans`` lists every organization's plan.

Dependencies:
    - pytest, click.testing: the runner
    - motet_sdk.cli.tenants: the commands under test (API calls faked)

Usage:
    pytest tests/unit/cli/test_tenants_cli.py -q

Notes:
    - ``api_request`` and ``get_api_headers`` are replaced; nothing is sent.
"""

from __future__ import annotations

import json
from typing import Any, Dict, List

import pytest
from click.testing import CliRunner

from motet_sdk.cli.tenants import tenants_group


class _Resp:
    def __init__(self, payload: Any) -> None:
        self._payload = payload

    def json(self) -> Any:
        return self._payload


@pytest.fixture()
def calls(monkeypatch: pytest.MonkeyPatch) -> List[Dict[str, Any]]:
    seen: List[Dict[str, Any]] = []

    def fake(method: str, url: str, **kwargs: Any) -> _Resp:
        seen.append({"method": method, "url": url, **kwargs})
        return _Resp({"tenant_id": "acme", "seat_budget_limit_gib": kwargs.get("json", {}).get("limit_gib")})

    monkeypatch.setattr("motet_sdk.cli.tenants.api_request", fake)
    monkeypatch.setattr("motet_sdk.cli.tenants.get_api_headers", lambda: {})
    return seen


def test_setting_the_seat_budget_prints_the_answer_with_json(calls: List[Dict[str, Any]]) -> None:
    out = CliRunner().invoke(tenants_group, ["seat-budget", "acme", "12", "--json", "--api-url", "http://x"])
    assert out.exit_code == 0, out.output
    assert json.loads(out.output) == {"tenant_id": "acme", "seat_budget_limit_gib": 12}
    assert calls[-1]["method"] == "PUT" and calls[-1]["json"] == {"limit_gib": 12}
    text = CliRunner().invoke(tenants_group, ["seat-budget", "acme", "12", "--api-url", "http://x"])
    assert text.exit_code == 0 and "Seat budget in 'acme': 12 GiB" in text.output


_PLAN = {
    "tenant_id": "acme", "tier": "standard", "seat_budget_gib": 32, "max_size_class": "", "max_package_seats": 0,
    "applies": {"tier": "standard", "seat_budget_gib": 32, "max_size_class": "large", "max_package_seats": 4},
    "seat_budget_limit_gib": 0, "fixed_mib": 5376, "tiers": [], "size_classes": [],
    "notes": ["The organization admin's seat budget limit of 40 GiB was above the new plan and was cleared."],
}


@pytest.fixture()
def plan_calls(monkeypatch: pytest.MonkeyPatch) -> List[Dict[str, Any]]:
    seen: List[Dict[str, Any]] = []

    def fake(method: str, url: str, **kwargs: Any) -> _Resp:
        seen.append({"method": method, "url": url, **kwargs})
        return _Resp(_PLAN)

    monkeypatch.setattr("motet_sdk.cli.tenants.api_request", fake)
    monkeypatch.setattr("motet_sdk.cli.tenants.get_api_headers", lambda: {})
    return seen


def test_the_plan_is_read_with_no_options(plan_calls: List[Dict[str, Any]]) -> None:
    out = CliRunner().invoke(tenants_group, ["plan", "acme", "--api-url", "http://x"])
    assert out.exit_code == 0, out.output
    assert plan_calls[-1]["method"] == "GET" and "json" not in plan_calls[-1]
    assert plan_calls[-1]["url"] == "http://x/api/v1/tenants/acme/plan"
    assert "seat budget:        32 GiB (its own)" in out.output
    assert "largest class:      large (its tier's)" in out.output
    assert "seats always run:   5.25 GiB" in out.output


def test_a_plan_change_sends_only_what_it_is_given(plan_calls: List[Dict[str, Any]]) -> None:
    out = CliRunner().invoke(tenants_group, ["plan", "acme", "--seat-budget-gib", "32", "--max-size-class", "default",
                                             "--api-url", "http://x"])
    assert out.exit_code == 0, out.output
    assert plan_calls[-1]["method"] == "PATCH"
    assert plan_calls[-1]["json"] == {"seat_budget_gib": 32, "max_size_class": ""}
    assert "Note: The organization admin's seat budget limit of 40 GiB" in out.output
    raw = CliRunner().invoke(tenants_group, ["plan", "acme", "--tier", "pro", "--json", "--api-url", "http://x"])
    assert raw.exit_code == 0 and json.loads(raw.output) == _PLAN
    assert plan_calls[-1]["json"] == {"tier": "pro"}


def test_every_plan_is_listed_with_own_values_marked(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: List[Dict[str, Any]] = []
    listing = {"plans": [{**_PLAN, "seat_budget_limit_gib": 12}], "tiers": []}

    def fake(method: str, url: str, **kwargs: Any) -> _Resp:
        seen.append({"method": method, "url": url, **kwargs})
        return _Resp(listing)

    monkeypatch.setattr("motet_sdk.cli.tenants.api_request", fake)
    monkeypatch.setattr("motet_sdk.cli.tenants.get_api_headers", lambda: {})
    out = CliRunner().invoke(tenants_group, ["plans", "--api-url", "http://x"])
    assert out.exit_code == 0, out.output
    assert seen[-1]["method"] == "GET" and seen[-1]["url"] == "http://x/api/v1/tenants/plans"
    row = out.output.splitlines()[1].split()
    assert row == ["acme", "standard", "32", "GiB*", "large", "4", "12", "GiB"]
    raw = CliRunner().invoke(tenants_group, ["plans", "--json", "--api-url", "http://x"])
    assert json.loads(raw.output) == listing


def test_create_names_the_first_admin(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: List[Dict[str, Any]] = []

    class _Created:
        def json(self) -> Dict[str, Any]:
            return {"id": "newco", "identity_organization": "created", "admin_invitation": "sent"}

    def fake(method: str, url: str, **kwargs: Any) -> _Created:
        sent.append({"method": method, "url": url, **kwargs})
        return _Created()

    monkeypatch.setattr("motet_sdk.cli.tenants.api_request", fake)
    monkeypatch.setattr("motet_sdk.cli.tenants.get_api_headers", lambda: {})
    from motet_sdk.cli.tenants import tenants_group

    out = CliRunner().invoke(tenants_group, ["create", "newco", "--admin-email", "ada@newco.example", "--api-url", "http://x"])
    assert out.exit_code == 0, out.output
    assert sent[0]["json"] == {"id": "newco", "status": "active", "admin_email": "ada@newco.example"}
    assert '"admin_invitation": "sent"' in out.output
    sent.clear()
    CliRunner().invoke(tenants_group, ["create", "quiet", "--api-url", "http://x"])
    assert "admin_email" not in sent[0]["json"]


def _rotate(monkeypatch: pytest.MonkeyPatch, report: Dict[str, Any], args: List[str]) -> Any:
    seen: List[Dict[str, Any]] = []

    def fake(method: str, url: str, **kwargs: Any) -> _Resp:
        seen.append({"method": method, "url": url, **kwargs})
        return _Resp(report)

    monkeypatch.setattr("motet_sdk.cli.tenants.api_request", fake)
    monkeypatch.setattr("motet_sdk.cli.tenants.get_api_headers", lambda: {})
    out = CliRunner().invoke(tenants_group, ["rotate-key", "acme", *args, "--api-url", "http://x"])
    assert out.exit_code == 0, out.output
    return out, seen[-1]


def test_rotate_key_posts_the_reason_and_says_which_versions(monkeypatch: pytest.MonkeyPatch) -> None:
    report = {"tenant_id": "acme", "emergency": False, "previous_version": 1, "version": 2,
              "derivation_version": 1, "seconds": 0.03}
    out, call = _rotate(monkeypatch, report, ["--reason", "yearly"])
    assert call["method"] == "POST" and call["url"] == "http://x/api/v1/tenants/acme/key/rotate"
    assert call["json"] == {"emergency": False, "reason": "yearly", "timeout_seconds": 1800}
    assert "Rotated of 'acme': key version 1 -> 2, search on version 1 (0.03 s)" in out.output
    missing = CliRunner().invoke(tenants_group, ["rotate-key", "acme", "--api-url", "http://x"])
    assert missing.exit_code != 0 and "--reason" in missing.output


def test_rotate_key_says_when_the_rekey_is_not_finished_and_when_a_run_finished_one(
        monkeypatch: pytest.MonkeyPatch) -> None:
    report = {"tenant_id": "acme", "emergency": True, "previous_version": 1, "version": 2, "derivation_version": 2,
              "seconds": 4.4, "rekey_unfinished": "tenant_key_rekey: boom", "rekey_failed": True}
    out, call = _rotate(monkeypatch, report, ["--reason", "leak", "--emergency"])
    assert call["json"]["emergency"] is True
    assert "Emergency rotation of 'acme': key version 1 -> 2" in out.output
    assert "Re-key not finished: tenant_key_rekey: boom. Run the emergency rotation again" in out.output

    resumed = {**report, "previous_version": 2, "resumed": True, "rekey_unfinished": None, "rekey_failed": False}
    out, _ = _rotate(monkeypatch, resumed, ["--reason", "finish", "--emergency"])
    assert "Finished the re-key of 'acme' (no new key): key version 2, search on version 2" in out.output
    assert "Re-key not finished" not in out.output
