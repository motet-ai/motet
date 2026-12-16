"""
Motet - Audit CLI tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-08

Description:
    ``motet audit list`` GETs ``/api/v1/audit`` with only the filters
    given, prints one line per row naming the principal from the page's
    directory, and prints the next cursor; ``--json`` prints the page.
    ``audit principals`` GETs ``/api/v1/audit/principals`` with ``q``.

Dependencies:
    - motet_sdk.cli.audit: the group
    - click.testing: CliRunner

Usage:
    pytest tests/unit/cli/test_audit_cli.py -q
"""

from __future__ import annotations

import json
from typing import Any, Dict, List

import pytest
from click.testing import CliRunner

from motet_sdk.cli.audit import audit_group

ROW = {
    "created_at": "2026-10-18T09:00:00Z",
    "command_id": "cmd-1",
    "command_type": "core.agent_turn",
    "status": "failed",
    "tenant_id": "acme",
    "principal_id": "user-1",
    "duration_ms": 1200,
    "worker_id": "seat-7",
    "error_class": "ProviderError",
}
PAGE = {
    "events": [ROW],
    "count": 1,
    "next_cursor": "c2",
    "tenant_id": "acme",
    "principals": {"user-1": {"principal_id": "user-1", "display_name": "Ada", "email": "ada@acme.test"}},
}
PEOPLE = {
    "principals": [{"principal_id": "user-1", "display_name": "Ada", "email": "ada@acme.test"}],
    "count": 1,
    "tenant_id": "acme",
}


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
        return _Resp(PEOPLE if url.endswith("/principals") else PAGE)

    monkeypatch.setattr("motet_sdk.cli.audit.api_request", fake)
    monkeypatch.setattr("motet_sdk.cli.audit.get_api_headers", lambda: {})
    return seen


def test_list_prints_rows_with_names_and_the_next_cursor(calls: List[Dict[str, Any]]) -> None:
    out = CliRunner().invoke(
        audit_group,
        [
            "list",
            "--status",
            "failed",
            "--since",
            "2026-10-18T00:00:00Z",
            "--tenant-id",
            "acme",
            "--api-url",
            "http://x",
        ],
    )
    assert out.exit_code == 0, out.output
    assert calls[0]["method"] == "GET" and calls[0]["url"] == "http://x/api/v1/audit"
    assert calls[0]["params"] == {"limit": 50, "status": "failed", "since": "2026-10-18T00:00:00Z", "tenant_id": "acme"}
    assert "core.agent_turn" in out.output and "user-1 (Ada)" in out.output and "ProviderError" in out.output
    assert "1200 ms" in out.output and "1 row(s) in acme" in out.output and "--cursor c2" in out.output


def test_list_json_prints_the_page(calls: List[Dict[str, Any]]) -> None:
    out = CliRunner().invoke(audit_group, ["list", "--cursor", "c1", "--limit", "5", "--json", "--api-url", "http://x"])
    assert out.exit_code == 0, out.output
    assert calls[0]["params"] == {"limit": 5, "cursor": "c1"}
    assert json.loads(out.output) == PAGE


def test_principals_search(calls: List[Dict[str, Any]]) -> None:
    out = CliRunner().invoke(audit_group, ["principals", "ada", "--api-url", "http://x"])
    assert out.exit_code == 0, out.output
    assert calls[0]["url"] == "http://x/api/v1/audit/principals" and calls[0]["params"] == {"limit": 20, "q": "ada"}
    assert "Ada" in out.output and "ada@acme.test" in out.output and "1 person(s)" in out.output
