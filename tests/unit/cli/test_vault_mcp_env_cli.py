"""
Motet - Vault CLI mcp-env tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-13

Description:
    ``motet vault mcp-env --server <id>`` prints one line a variable: its
    name, ``set`` or ``missing``, and which credential fills it (the
    person's own lockbox entry with its scope, last four and account; the
    organization's; the platform's) or why it is missing, with the command
    that would set it. ``--json`` prints the route's ``variables``. Nothing
    it prints is a value.

Dependencies:
    - click.testing.CliRunner
    - motet_sdk.cli.vault: the group

Usage:
    pytest tests/unit/cli/test_vault_mcp_env_cli.py -q

Notes:
    - ``api_request`` is replaced; no network is used.
"""

from __future__ import annotations

import json
from typing import Any, Dict, List

import pytest
from click.testing import CliRunner

import motet_sdk.cli.vault as vault_cli
from motet_sdk.cli.vault import vault_group


def _variable(name: str, status: str = "set", reason: Any = None, **credential: Any) -> Dict[str, Any]:
    return {"name": name, "status": status, "reason": reason,
            "credential": {"whose": "person", "kind": "token", "entry": None, "scope": None, "last4": None,
                           "account": None, **credential}}


class _Resp:
    def __init__(self, payload: Any) -> None:
        self._payload = payload

    def json(self) -> Any:
        return self._payload


def _answer(monkeypatch: pytest.MonkeyPatch, variables: List[Dict[str, Any]], **more: Any) -> List[Dict[str, Any]]:
    calls: List[Dict[str, Any]] = []

    def fake(method: str, url: str, **kwargs: Any) -> _Resp:
        calls.append({"method": method, "url": url, **kwargs})
        return _Resp({"mcp_server_id": kwargs["json"]["mcp_server_id"], "variables": variables, "success": True,
                      "error_message": None, **more})

    monkeypatch.setattr(vault_cli, "api_request", fake)
    monkeypatch.setattr(vault_cli, "get_api_headers", lambda: {})
    return calls


def _lines(args: List[str]) -> List[str]:
    out = CliRunner().invoke(vault_group, ["mcp-env", *args, "--api-url", "http://x"])
    assert out.exit_code == 0, out.output
    return [" ".join(line.split()) for line in out.output.splitlines()]


def test_a_set_variable_says_which_credential_fills_it(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _answer(monkeypatch, [
        _variable("GITHUB_PERSONAL_ACCESS_TOKEN", entry="github", scope="organization", last4="4f2a",
                  account="ada-lovelace"),
        _variable("GOOGLE_ACCESS_TOKEN", kind="sign_in", entry="google_workspace", scope="project",
                  account="ada@example.com"),
        _variable("MOTET_REMOTE_MCP_CREDENTIAL", whose="organization", kind="key"),
        _variable("PLATFORM_FED_TOKEN", whose="platform", kind="key"),
        _variable("ZOOM_KEY", kind="key"),
    ])
    assert _lines(["--server", "github"]) == [
        "GITHUB_PERSONAL_ACCESS_TOKEN set your token ending 4f2a, as ada-lovelace, every project",
        "GOOGLE_ACCESS_TOKEN set your sign-in, as ada@example.com, this project's own",
        "MOTET_REMOTE_MCP_CREDENTIAL set set by your organization",
        "PLATFORM_FED_TOKEN set the platform's",
        "ZOOM_KEY set a credential you stored",
    ]
    assert calls[0]["method"] == "POST" and calls[0]["url"] == "http://x/api/v1/vault/mcp/environment"
    assert calls[0]["json"] == {"mcp_server_id": "github"}


def test_a_missing_variable_says_why_and_what_would_set_it(monkeypatch: pytest.MonkeyPatch) -> None:
    _answer(monkeypatch, [
        _variable("A", "missing", "not_connected", entry="github"),
        _variable("B", "missing", "not_connected", kind="sign_in", entry="google_workspace"),
        _variable("C", "missing", "not_allowed", entry="github", scope="organization", last4="4f2a"),
        _variable("D", "missing", "needs_reconnect", kind="sign_in", entry="linear", scope="project"),
        _variable("E", "missing", "not_set_up", whose="organization", kind="key"),
        _variable("F", "missing", "not_set_up", whose="platform", kind="key"),
        _variable("G", "missing", "not_a_person", entry="github"),
    ])
    assert _lines(["--server", "srv"]) == [
        "A missing not connected (motet lockbox add github)",
        "B missing not connected (motet lockbox connect google_workspace)",
        "C missing not allowed: your token ending 4f2a, every project (motet lockbox allow github srv)",
        "D missing needs reconnecting: your sign-in, this project's own (motet lockbox connect linear)",
        "E missing not set up by your organization",
        "F missing not set up by the platform",
        "G missing only a signed-in person has an entry for it",
    ]


def test_json_prints_the_variables_and_a_server_without_credentials_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    variables = [_variable("GITHUB_PERSONAL_ACCESS_TOKEN", entry="github", scope="organization", last4="4f2a")]
    _answer(monkeypatch, variables)
    out = CliRunner().invoke(vault_group, ["mcp-env", "--server", "github", "--json", "--api-url", "http://x"])
    assert out.exit_code == 0 and json.loads(out.output) == variables

    _answer(monkeypatch, [])
    assert _lines(["--server", "plain"]) == ["No credential fills a variable of plain."]


def test_an_older_answer_with_values_prints_none_of_them(monkeypatch: pytest.MonkeyPatch) -> None:
    # A server that still answers the earlier shape: the command reads ``variables`` only.
    _answer(monkeypatch, [], environment_variables={"GITHUB_PERSONAL_ACCESS_TOKEN": "ghp_secret_value_4f2a"})
    out = CliRunner().invoke(vault_group, ["mcp-env", "--server", "github", "--api-url", "http://x"])
    assert out.exit_code == 0 and "ghp_secret_value_4f2a" not in out.output

    def failed(method: str, url: str, **kwargs: Any) -> _Resp:
        return _Resp({"mcp_server_id": "github", "variables": [], "success": False, "error_message": "vault unavailable"})

    monkeypatch.setattr(vault_cli, "api_request", failed)
    out = CliRunner().invoke(vault_group, ["mcp-env", "--server", "github", "--api-url", "http://x"])
    assert out.exit_code != 0 and "vault unavailable" in out.output
