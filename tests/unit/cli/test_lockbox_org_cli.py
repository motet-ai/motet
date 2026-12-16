"""
Motet - ``motet lockbox org``: the organization's own entries from a terminal

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-20

Description:
    ``list`` prints each entry with who it acts as, its uses and shares,
    the servers whose key is their own and what needs an admin, and never a
    value; ``add`` reads the token from standard input only; ``share`` and
    ``use`` send the request's switch; ``--tenant-id`` names the
    organization for a platform admin.

Dependencies:
    - click.testing.CliRunner; motet_sdk.cli.lockbox (its api_request replaced)

Usage:
    pytest tests/unit/cli/test_lockbox_org_cli.py -q
"""

from __future__ import annotations

from typing import Any, Dict, List

import pytest
from click.testing import CliRunner

import motet_sdk.cli.lockbox as lockbox_cli
from motet_sdk.cli.lockbox import lockbox_group

TOKEN = "ghp_orgsecretsecretvalue4f2a"
ROW = {"entry": "github", "title": "GitHub", "state": "connected", "kind": "token", "scope": "organization",
       "project_id": None, "account": "acme-bot", "last4": "4f2a", "made_by": "u-admin",
       "used_by": [{"consumer": "mcp:github", "server_id": "github", "title": "GitHub", "acts_as": "caller",
                    "on": True, "recorded": True}],
       "shared_with": [{"principal": "triage/bot", "project_id": "default", "bundle": "triage", "by": "u-admin",
                        "since": 1.0}]}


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
        if url.endswith("/api/v1/lockbox/organization"):
            return _Resp({"tenant_id": "acme", "project_id": "default", "entries": [ROW],
                          "server_keys": [{"entry": "mcp_server:linear:key", "server_id": "linear", "title": "Linear",
                                           "used_by": ["mcp:linear"]}],
                          "needs_you": [{"what": "share", "entry": "github", "title": "GitHub",
                                         "principal": "triage/other", "bundle": "triage", "consumer": "mcp:github",
                                         "project_id": "default", "at": 1.0}],
                          "services": [{"entry": "org_crm", "title": "Acme CRM"}]})
        if url.endswith("/shares"):
            return _Resp({"entry": "github", "principal": kwargs["json"]["principal"],
                          "shared": kwargs["json"]["shared"]})
        return _Resp(ROW)

    monkeypatch.setattr(lockbox_cli, "api_request", fake)
    monkeypatch.setattr(lockbox_cli, "get_api_headers", lambda: {})
    return seen


def test_list_prints_who_each_entry_acts_as_and_what_needs_you(calls: List[Dict[str, Any]]) -> None:
    result = CliRunner().invoke(lockbox_group, ["org", "list", "--tenant-id", "acme"])
    assert result.exit_code == 0, result.output
    assert "as acme-bot" in result.output and "token ending 4f2a" in result.output
    assert "shared with triage/bot (triage)" in result.output
    assert "mcp_server:linear:key: the key of Linear" in result.output
    assert "motet lockbox org share github triage/other" in result.output
    assert "You can also add: org_crm" in result.output
    assert calls[0]["params"] == {"tenant_id": "acme"} and TOKEN not in result.output


def test_add_reads_the_token_from_standard_input(calls: List[Dict[str, Any]]) -> None:
    result = CliRunner().invoke(lockbox_group, ["org", "add", "github", "--this-project"], input=TOKEN)
    assert result.exit_code == 0, result.output
    assert calls[0]["method"] == "PUT" and calls[0]["url"].endswith("/api/v1/lockbox/organization/entries/github")
    assert calls[0]["json"] == {"token": TOKEN, "every_project": False}
    assert TOKEN not in result.output
    empty = CliRunner().invoke(lockbox_group, ["org", "add", "github"], input="")
    assert empty.exit_code != 0


def test_share_and_use_send_the_switch(calls: List[Dict[str, Any]]) -> None:
    shared = CliRunner().invoke(lockbox_group, ["org", "share", "github", "triage/bot"])
    assert shared.exit_code == 0 and "used as triage/bot" in shared.output
    assert "motet lockbox org use github <server>" in shared.output  # a share switches on no server
    assert calls[-1]["json"] == {"principal": "triage/bot", "shared": True}
    stopped = CliRunner().invoke(lockbox_group, ["org", "share", "github", "triage/bot", "--stop"])
    assert stopped.exit_code == 0 and "no longer used as triage/bot" in stopped.output
    used = CliRunner().invoke(lockbox_group, ["org", "use", "github", "github", "--off"])
    assert used.exit_code == 0
    assert calls[-1]["url"].endswith("/entries/github/uses/mcp%3Agithub") and calls[-1]["json"] == {"on": False}
    removed = CliRunner().invoke(lockbox_group, ["org", "remove", "github", "--yes", "--scope", "organization"])
    assert removed.exit_code == 0 and calls[-1]["method"] == "DELETE"
