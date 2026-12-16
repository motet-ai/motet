"""
Motet - Services CLI tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-20

Description:
    ``motet services`` reads ``/api/v1/services`` (with the tenant when one
    is named) and prints one line per service: whose it is, what it takes,
    where a workspace sends it, what asks for it, its people and the
    organization's switches. ``motet services narrow`` sends the whole set
    of switches, each off unless given.

Dependencies:
    - click.testing: CliRunner
    - motet_sdk.cli.services: the commands under test

Usage:
    pytest tests/unit/cli/test_services_cli.py -q
"""

from __future__ import annotations

from typing import Any, Dict, List

import pytest
from click.testing import CliRunner

from motet_sdk.cli.services import services_command

OFF = {"not_offered": False, "read_only": False, "not_for_agent_code": False, "not_for_skills_bundles": False}
LISTING = {
    "tenant_id": "acme", "askers_known": True, "people_known": True, "reconnect_known": True,
    "services": [
        {"service": "github", "title": "GitHub", "source": "platform", "kinds": ["token", "sign_in"],
         "hosts": ["github.com", "api.github.com"], "reaches": "", "connected": 4, "needs_reconnect": 1,
         "asked_by": [{"kind": "mcp_server", "id": "github", "title": "GitHub"},
                      {"kind": "skills_bundle", "id": "gh-skills", "title": "gh-skills"}],
         "narrowable": True, "narrowed": {**OFF, "read_only": True}, "narrowed_by": "", "narrowed_at": ""},
        {"service": "supabase", "title": "Supabase", "source": "remote", "kinds": ["sign_in"], "hosts": [],
         "reaches": "", "connected": 0, "needs_reconnect": 0, "asked_by": [], "narrowable": False,
         "narrowed": OFF, "narrowed_by": "", "narrowed_at": ""},
    ],
}


class _Resp:
    def __init__(self, payload: Any) -> None:
        self.payload = payload

    def json(self) -> Any:
        return self.payload


@pytest.fixture()
def calls(monkeypatch: pytest.MonkeyPatch) -> List[Dict[str, Any]]:
    seen: List[Dict[str, Any]] = []

    def fake(method: str, url: str, **kwargs: Any) -> _Resp:
        seen.append({"method": method, "url": url, **kwargs})
        if method == "PUT":
            return _Resp({**LISTING["services"][0], "narrowed": kwargs["json"]})
        return _Resp(LISTING)

    monkeypatch.setattr("motet_sdk.cli.services.api_request", fake)
    monkeypatch.setattr("motet_sdk.cli.services.get_api_headers", lambda: {})
    return seen


def test_the_list_prints_a_line_per_service_and_nothing_secret(calls: List[Dict[str, Any]]) -> None:
    result = CliRunner().invoke(services_command, ["--tenant-id", "acme", "--api-url", "http://x"])
    assert result.exit_code == 0, result.output
    assert calls[0]["url"] == "http://x/api/v1/services" and calls[0]["params"] == {"tenant_id": "acme"}
    lines = result.output.strip().splitlines()
    assert lines[0] == ("GitHub (github, platform): takes a sign-in or a token; sent to github.com, api.github.com; "
                        "asked for by GitHub (mcp server), gh-skills (skills bundle); 4 connected, 1 to reconnect; "
                        "read only")
    assert lines[1] == ("Supabase (supabase, remote): takes a sign-in; not used from workspaces; nothing installed "
                        "asks for it; 0 connected")


def test_narrow_sends_every_switch_each_off_unless_given(calls: List[Dict[str, Any]]) -> None:
    result = CliRunner().invoke(services_command, ["narrow", "github", "--read-only", "--not-for-skills",
                                                   "--api-url", "http://x"])
    assert result.exit_code == 0, result.output
    put = calls[0]
    assert (put["method"], put["url"]) == ("PUT", "http://x/api/v1/services/github/narrowing")
    assert put["json"] == {**OFF, "read_only": True, "not_for_skills_bundles": True}
    assert result.output.strip() == "GitHub: not for skills, read only."
    cleared = CliRunner().invoke(services_command, ["narrow", "github", "--api-url", "http://x"])
    assert calls[1]["json"] == OFF and cleared.output.strip() == "GitHub: as the platform allows."


@pytest.fixture()
def org_calls(monkeypatch: pytest.MonkeyPatch) -> List[Dict[str, Any]]:
    seen: List[Dict[str, Any]] = []
    row = {"service": "org_acme_crm", "title": "Acme CRM", "hosts": ["api.crm.example"], "revision": 1}

    def fake(method: str, url: str, **kwargs: Any) -> _Resp:
        seen.append({"method": method, "url": url, **kwargs})
        if url.endswith("/removal"):
            return _Resp({"service": "org_acme_crm", "title": "Acme CRM", "people": 3, "entries": 4})
        if method == "DELETE":
            return _Resp({"service": "org_acme_crm", "title": "Acme CRM", "people": 3, "entries": 4})
        return _Resp({**row, "hosts": kwargs["json"]["hosts"], "revision": 2 if method == "PUT" else 1})

    monkeypatch.setattr("motet_sdk.cli.services.api_request", fake)
    monkeypatch.setattr("motet_sdk.cli.services.get_api_headers", lambda: {})
    return seen


def test_add_and_change_send_the_whole_form(org_calls: List[Dict[str, Any]]) -> None:
    added = CliRunner().invoke(services_command, [
        "add", "--title", "Acme CRM", "--host", "api.crm.example", "--header", "X-API-Key", "--help-text", "Ask IT",
        "--check-url", "https://api.crm.example/me", "--api-url", "http://x"])
    assert added.exit_code == 0, added.output
    post = org_calls[0]
    assert (post["method"], post["url"]) == ("POST", "http://x/api/v1/services")
    assert post["json"] == {"id": "", "title": "Acme CRM", "hosts": ["api.crm.example"], "header_format": "named",
                            "header_name": "X-API-Key", "help": "Ask IT", "description": "",
                            "check_url": "https://api.crm.example/me", "account_field": ""}
    assert added.output.strip() == "Added Acme CRM (org_acme_crm): sent to api.crm.example."
    changed = CliRunner().invoke(services_command, [
        "change", "org_acme_crm", "--title", "Acme CRM", "--host", "api.crm.example", "--host", "files.crm.example",
        "--api-url", "http://x"])
    put = org_calls[1]
    assert (put["method"], put["url"]) == ("PUT", "http://x/api/v1/services/org_acme_crm")
    assert put["json"]["header_format"] == "bearer" and put["json"]["hosts"] == ["api.crm.example", "files.crm.example"]
    assert "revision 2" in changed.output


def test_remove_says_who_loses_it_and_removes_only_with_yes(org_calls: List[Dict[str, Any]]) -> None:
    asked = CliRunner().invoke(services_command, ["remove", "org_acme_crm", "--api-url", "http://x"])
    assert asked.exit_code == 0 and "3 people lose their connection" in asked.output and "--yes" in asked.output
    assert [c["method"] for c in org_calls] == ["GET"]
    done = CliRunner().invoke(services_command, ["remove", "org_acme_crm", "--yes", "--api-url", "http://x"])
    assert done.exit_code == 0, done.output
    delete = org_calls[-1]
    assert (delete["method"], delete["params"]) == ("DELETE", {"people": 3})
    assert done.output.strip() == "Removed Acme CRM (org_acme_crm): 3 people lose their connection."


SIGN_IN_ARGS = ["--title", "Acme CRM", "--auth-url", "https://login.crm.example/oauth/authorize",
                "--token-url", "https://login.crm.example/oauth/token", "--scope", "contacts.read",
                "--param", "access_type=offline", "--client-id", "motet-acme", "--host", "api.crm.example",
                "--api-url", "http://x"]


@pytest.fixture()
def sign_in_calls(monkeypatch: pytest.MonkeyPatch) -> List[Dict[str, Any]]:
    seen: List[Dict[str, Any]] = []

    def fake(method: str, url: str, **kwargs: Any) -> _Resp:
        seen.append({"method": method, "url": url, **kwargs})
        return _Resp({"service": "org_acme_crm", "title": "Acme CRM", "hosts": ["api.crm.example"],
                      "signs_in_at": "login.crm.example", "revision": 2 if method == "PUT" else 1,
                      "callback_urls": ["https://motet.example/api/v1/oauth/org_acme_crm/callback"]})

    monkeypatch.setattr("motet_sdk.cli.services.api_request", fake)
    monkeypatch.setattr("motet_sdk.cli.services.get_api_headers", lambda: {})
    return seen


def test_add_sign_in_asks_for_the_secret_hidden_and_prints_the_callback(sign_in_calls: List[Dict[str, Any]]) -> None:
    added = CliRunner().invoke(services_command, ["add-sign-in", *SIGN_IN_ARGS], input="fake-secret-1\n")
    assert added.exit_code == 0, added.output
    post = sign_in_calls[0]
    assert (post["method"], post["url"]) == ("POST", "http://x/api/v1/services/sign-ins")
    assert post["json"]["client_secret"] == "fake-secret-1" and "fake-secret-1" not in added.output
    assert (post["json"]["scopes"], post["json"]["params"], post["json"]["client_auth"]) == (
        ["contacts.read"], {"access_type": "offline"}, "client_secret_post")
    assert "Register this callback with the provider: https://motet.example/api/v1/oauth/org_acme_crm/callback" \
        in added.output
    piped = CliRunner().invoke(services_command, ["add-sign-in", *SIGN_IN_ARGS, "--client-secret-stdin"],
                               input="fake-secret-2\n")
    assert piped.exit_code == 0 and sign_in_calls[1]["json"]["client_secret"] == "fake-secret-2"
    bad = CliRunner().invoke(services_command, ["add-sign-in", *SIGN_IN_ARGS, "--param", "nokey"], input="s\n")
    assert bad.exit_code != 0 and "KEY=VALUE" in bad.output


def test_change_sign_in_keeps_the_secret_unless_a_new_one_is_given(sign_in_calls: List[Dict[str, Any]]) -> None:
    kept = CliRunner().invoke(services_command, ["change-sign-in", "org_acme_crm", *SIGN_IN_ARGS])
    assert kept.exit_code == 0, kept.output
    put = sign_in_calls[0]
    assert (put["method"], put["url"]) == ("PUT", "http://x/api/v1/services/org_acme_crm/sign-in")
    assert put["json"]["client_secret"] == "" and "revision 2" in kept.output
    CliRunner().invoke(services_command, ["change-sign-in", "org_acme_crm", *SIGN_IN_ARGS, "--new-client-secret"],
                       input="rotated\n")
    assert sign_in_calls[1]["json"]["client_secret"] == "rotated"
