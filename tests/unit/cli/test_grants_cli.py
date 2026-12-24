"""
Motet - Grants CLI tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-18

Description:
    ``motet grants`` calls ``/api/v1/grants`` with the tenant when one
    is named: ``disable`` / ``enable`` POST the principal's state,
    ``disabled`` lists the tenant's disabled principals, ``revoke`` POSTs
    the jti.

Dependencies:
    - motet_sdk.cli.grants: the group
    - click.testing: CliRunner

Usage:
    pytest tests/unit/cli/test_grants_cli.py -q
"""

from __future__ import annotations

from typing import Any, Dict, List

import pytest
from click.testing import CliRunner

from motet_sdk.cli.grants import grants_group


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
        tenant = (kwargs.get("params") or {}).get("tenant_id", "acme")
        if url.endswith("/disable"):
            return _Resp({"tenant_id": tenant, "principal_id": "user-1", "disabled": True})
        if url.endswith("/enable"):
            return _Resp({"tenant_id": tenant, "principal_id": "user-1", "disabled": False})
        if url.endswith("/sign-out"):
            return _Resp({"tenant_id": tenant, "principal_id": "user-1", "signed_out": True, "sessions_ended": 2,
                          "seen": url.endswith("/user-1/sign-out")})
        if url.endswith("/disabled"):
            return _Resp({"tenant_id": tenant, "principals": ["user-1", "user-2"]})
        return _Resp({"tenant_id": tenant, "jti": kwargs["json"]["jti"]})

    monkeypatch.setattr("motet_sdk.cli.grants.api_request", fake)
    monkeypatch.setattr("motet_sdk.cli.grants.get_api_headers", lambda: {})
    return seen


def test_disable_enable_disabled_revoke(calls: List[Dict[str, Any]]) -> None:
    runner = CliRunner()
    out = runner.invoke(grants_group, ["disable", "user-1", "--tenant-id", "beta", "--api-url", "http://x"])
    assert out.exit_code == 0, out.output
    assert calls[0]["method"] == "POST" and calls[0]["url"] == "http://x/api/v1/grants/principals/user-1/disable"
    assert calls[0]["params"] == {"tenant_id": "beta"} and "user-1 in beta: grants disabled" in out.output

    out = runner.invoke(grants_group, ["enable", "user-1", "--api-url", "http://x"])
    assert calls[1]["url"] == "http://x/api/v1/grants/principals/user-1/enable" and calls[1]["params"] is None
    assert "grants enabled" in out.output

    out = runner.invoke(grants_group, ["disabled", "--api-url", "http://x"])
    assert calls[2]["method"] == "GET" and calls[2]["url"] == "http://x/api/v1/grants/principals/disabled"
    assert "user-2" in out.output and "2 disabled principal(s) in acme" in out.output

    out = runner.invoke(grants_group, ["revoke", "9f2c", "--api-url", "http://x"])
    assert calls[3]["url"] == "http://x/api/v1/grants/revoke" and calls[3]["json"] == {"jti": "9f2c"}
    assert "Grant 9f2c is denied in acme for the next day." in out.output
    assert "The id was not checked" in out.output  # a jti no grant has is denied like any other


def test_sign_out_says_what_ended_and_warns_on_an_id_nobody_has(calls: List[Dict[str, Any]]) -> None:
    runner = CliRunner()
    out = runner.invoke(grants_group, ["sign-out", "user-1", "--tenant-id", "beta", "--api-url", "http://x"])
    assert out.exit_code == 0, out.output
    assert calls[0]["method"] == "POST" and calls[0]["url"] == "http://x/api/v1/grants/principals/user-1/sign-out"
    assert calls[0]["params"] == {"tenant_id": "beta"}
    assert "user-1 in beta: signed out" in out.output and "2 sign-in session(s) ended" in out.output
    assert "Warning" not in out.output
    unknown = runner.invoke(grants_group, ["sign-out", "typo", "--api-url", "http://x"])
    assert unknown.exit_code == 0 and "no sign-in session was ended" in unknown.output


def test_disabled_json(calls: List[Dict[str, Any]]) -> None:
    out = CliRunner().invoke(grants_group, ["disabled", "--json", "--api-url", "http://x"])
    assert out.exit_code == 0 and '"principals"' in out.output


def _answering(monkeypatch: pytest.MonkeyPatch, payload: Dict[str, Any]) -> None:
    monkeypatch.setattr("motet_sdk.cli.grants.api_request", lambda method, url, **kwargs: _Resp(payload))
    monkeypatch.setattr("motet_sdk.cli.grants.get_api_headers", lambda: {})


def test_disabling_an_id_the_organization_has_never_seen_warns(monkeypatch: pytest.MonkeyPatch) -> None:
    """The id is disabled all the same (someone already removed can be cut off); a typo is not reported as done."""
    _answering(monkeypatch, {"tenant_id": "acme", "principal_id": "user-typo", "disabled": True, "changed": True,
                             "seen": False})
    out = CliRunner().invoke(grants_group, ["disable", "user-typo", "--api-url", "http://x"])
    assert out.exit_code == 0, out.output
    assert "user-typo in acme: grants disabled" in out.output
    assert "Warning: no one with the id user-typo has signed in to acme" in out.output
    assert "motet people list" in out.output

    for seen in (True, None):  # known, or the directory could not say: no warning
        _answering(monkeypatch, {"tenant_id": "acme", "principal_id": "user-1", "disabled": True, "changed": True,
                                 "seen": seen})
        assert "Warning" not in CliRunner().invoke(grants_group, ["disable", "user-1", "--api-url", "http://x"]).output


def test_a_change_that_changed_nothing_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    _answering(monkeypatch, {"tenant_id": "acme", "principal_id": "user-1", "disabled": False, "changed": False})
    out = CliRunner().invoke(grants_group, ["enable", "user-1", "--api-url", "http://x"])
    assert out.exit_code == 0 and "user-1 in acme: grants were not disabled; nothing changed" in out.output

    _answering(monkeypatch, {"tenant_id": "acme", "principal_id": "user-1", "disabled": True, "changed": False,
                             "seen": True})
    out = CliRunner().invoke(grants_group, ["disable", "user-1", "--api-url", "http://x"])
    assert "user-1 in acme: grants were already disabled; nothing changed" in out.output
