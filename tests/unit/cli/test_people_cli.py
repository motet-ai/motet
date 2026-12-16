"""
Motet - People CLI tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-17

Description:
    ``motet people`` reads ``/api/v1/people`` (with the tenant when one
    is named) and prints each person with admin or member, their other
    roles, duties and last sign-in; the flags narrow the list.

Dependencies:
    - motet_sdk.cli.people: the command
    - click.testing: CliRunner

Usage:
    pytest tests/unit/cli/test_people_cli.py -q
"""

from __future__ import annotations

from typing import Any, Dict, List

import pytest
from click.testing import CliRunner

from motet_sdk.cli.people import people_command

PEOPLE = {
    "tenant_id": "acme", "truncated": False, "principals": {},
    "people": [
        {"principal_id": "u-admin", "display_name": "Acme Admin", "email": "admin@acme.localhost",
         "roles": ["tenant-admin", "finance"], "admin": True, "signed_in": True,
         "last_seen_at": "2026-10-28T16:00:00Z", "duties": []},
        {"principal_id": "u-ada", "display_name": "Ada", "email": "", "roles": [], "admin": False, "signed_in": True,
         "last_seen_at": "2026-10-27T09:00:00Z",
         "duties": [{"grant_id": "g1", "kind": "approver", "project_id": "default", "agent_id": None}]},
        {"principal_id": "u-ghost", "display_name": "", "email": "", "roles": [], "admin": False, "signed_in": False,
         "last_seen_at": None,
         "duties": [{"grant_id": "g2", "kind": "reviewer", "project_id": None, "agent_id": "core.default"}]},
    ],
}


SERVICES = {
    "tenant_id": "acme", "asked_known": True,
    "people": [{"principal_id": "u-ada", "services": [
        {"service": "github", "title": "GitHub", "state": "connected"},
        {"service": "google_workspace", "title": "Google Workspace", "state": "needs_reconnect"}]}],
    "asked": [{"service": "github", "title": "GitHub"}, {"service": "slack", "title": "Slack"}],
}


class _Resp:
    def __init__(self, payload: Any = None) -> None:
        self.payload = PEOPLE if payload is None else payload

    def json(self) -> Any:
        return self.payload


@pytest.fixture()
def calls(monkeypatch: pytest.MonkeyPatch) -> List[Dict[str, Any]]:
    seen: List[Dict[str, Any]] = []

    def fake(method: str, url: str, **kwargs: Any) -> _Resp:
        seen.append({"method": method, "url": url, **kwargs})
        if url.endswith("/people/services"):
            return _Resp(SERVICES)
        if "/invitations" in url:
            if method == "GET":
                return _Resp({"tenant_id": "acme", "invitations": [
                    {"id": "inv-1", "email": "grace@acme.example", "display_name": "Grace Hopper", "status": "PENDING",
                     "sent_at": "2026-11-11T10:00:00Z", "expires_at": "2026-11-11T22:00:00Z"},
                    {"id": "inv-2", "email": "old@acme.example", "display_name": "", "status": "EXPIRED",
                     "sent_at": "2026-11-01T10:00:00Z", "expires_at": "2026-11-01T22:00:00Z"}]})
            if method == "POST" and url.endswith("/invitations"):
                return _Resp({"tenant_id": "acme", "email": kwargs["json"]["email"],
                              "existing_account": kwargs["json"]["email"].startswith("eve"),
                              "roles": kwargs["json"].get("roles", [])})
            return _Resp({"tenant_id": "acme", "invitation_id": url.split("/invitations/")[1].split("/")[0],
                          "action": "cancelled" if method == "DELETE" else "resent"})
        if method == "GET":
            return _Resp()
        if "/roles/" not in url:
            removed = method == "DELETE"
            return _Resp({"tenant_id": "acme", "principal_id": "u-ada", "removed": removed, "changed": True,
                          "roles_taken": ["approver"] if removed else [], "duties_closed": 1 if removed else 0,
                          "devices_revoked": 0, "incomplete": []})
        gave = method == "PUT"
        return _Resp({"tenant_id": "acme", "principal_id": url.split("/people/")[1].split("/")[0],
                      "roles": ["approver"] if gave else [], "admin": False, "changed": "/roles/held" not in url})

    monkeypatch.setattr("motet_sdk.cli.people.api_request", fake)
    monkeypatch.setattr("motet_sdk.cli.people.get_api_headers", lambda: {})
    return seen


def test_people_prints_roles_duties_and_sign_ins(calls: List[Dict[str, Any]]) -> None:
    out = CliRunner().invoke(people_command, ["--tenant-id", "acme", "--api-url", "http://x"])
    assert out.exit_code == 0, out.output
    assert calls[0]["method"] == "GET" and calls[0]["url"] == "http://x/api/v1/people"
    assert calls[0]["params"] == {"tenant_id": "acme"}
    lines = out.output.splitlines()
    assert lines[0] == "Acme Admin <admin@acme.localhost>: admin, finance; last seen 2026-10-28T16:00:00Z"
    assert lines[1] == "Ada: member; approver in project default; last seen 2026-10-27T09:00:00Z"
    assert lines[2] == "u-ghost: member; reviewer in every project, agent core.default; never signed in"


def test_the_flags_narrow_the_list(calls: List[Dict[str, Any]]) -> None:
    runner = CliRunner()
    assert runner.invoke(people_command, ["--admins", "--api-url", "http://x"]).output.startswith("Acme Admin")
    assert runner.invoke(people_command, ["--approvers", "--api-url", "http://x"]).output.startswith("Ada:")
    out = runner.invoke(people_command, ["--reviewers", "--admins", "--api-url", "http://x"])
    assert out.output == "No one in acme matches.\n" and calls[-1]["params"] == {}



def test_grant_names_a_person_by_email_and_says_what_changed(calls: List[Dict[str, Any]]) -> None:
    out = CliRunner().invoke(people_command, ["grant", "ADMIN@acme.localhost", "approver", "--tenant-id", "acme",
                                              "--api-url", "http://x"])
    assert out.exit_code == 0, out.output
    assert [(c["method"], c["url"]) for c in calls] == [
        ("GET", "http://x/api/v1/people"), ("PUT", "http://x/api/v1/people/u-admin/roles/approver")]
    assert calls[1]["params"] == {"tenant_id": "acme"}
    assert out.output.splitlines() == ["Gave approver to ADMIN@acme.localhost in acme.", "Roles now: approver"]


def test_revoke_names_a_person_by_id_and_reports_no_change(calls: List[Dict[str, Any]]) -> None:
    runner = CliRunner()
    out = runner.invoke(people_command, ["revoke", "u-ada", "approver", "--api-url", "http://x"])
    assert out.exit_code == 0, out.output
    assert calls[-1]["method"] == "DELETE" and calls[-1]["url"] == "http://x/api/v1/people/u-ada/roles/approver"
    assert out.output.splitlines() == ["Took approver from u-ada in acme.", "Roles now: none"]
    same = runner.invoke(people_command, ["revoke", "u-ada", "held", "--api-url", "http://x"])
    assert same.output.splitlines()[0] == "u-ada does not have held in acme."


def test_a_person_no_one_matches_changes_nothing(calls: List[Dict[str, Any]]) -> None:
    out = CliRunner().invoke(people_command, ["grant", "nobody@acme.localhost", "approver", "--api-url", "http://x"])
    assert out.exit_code != 0 and "No one in the organization" in out.output
    assert [c["method"] for c in calls] == ["GET"]


def test_grant_json_prints_the_api_answer(calls: List[Dict[str, Any]]) -> None:
    out = CliRunner().invoke(people_command, ["grant", "u-ada", "approver", "--json", "--api-url", "http://x"])
    assert out.exit_code == 0 and '"changed": true' in out.output and '"roles"' in out.output


def test_remove_asks_first_and_says_what_went(calls: List[Dict[str, Any]]) -> None:
    runner = CliRunner()
    declined = runner.invoke(people_command, ["remove", "u-ada", "--api-url", "http://x"], input="n\n")
    assert declined.exit_code != 0 and [c["method"] for c in calls] == ["GET"]

    out = runner.invoke(people_command, ["remove", "u-ada", "--yes", "--tenant-id", "acme", "--api-url", "http://x"])
    assert out.exit_code == 0, out.output
    assert (calls[-1]["method"], calls[-1]["url"]) == ("DELETE", "http://x/api/v1/people/u-ada")
    assert calls[-1]["params"] == {"tenant_id": "acme"}
    assert out.output.splitlines() == ["Removed u-ada from acme.",
                                       "Roles taken: approver; duties closed: 1; devices revoked: 0"]


def test_restore_undoes_a_removal(calls: List[Dict[str, Any]]) -> None:
    out = CliRunner().invoke(people_command, ["restore", "u-ada", "--api-url", "http://x"])
    assert out.exit_code == 0, out.output
    assert (calls[-1]["method"], calls[-1]["url"]) == ("POST", "http://x/api/v1/people/u-ada/restore")
    assert out.output == "Restored u-ada in acme. Give back any role they need.\n"


def test_invite_mails_a_person_and_says_how_they_join(calls: List[Dict[str, Any]]) -> None:
    runner = CliRunner()
    out = runner.invoke(people_command, ["invite", "grace@acme.example", "--first-name", "Grace", "--tenant-id", "acme",
                                         "--api-url", "http://x"])
    assert out.exit_code == 0, out.output
    assert (calls[-1]["method"], calls[-1]["url"]) == ("POST", "http://x/api/v1/people/invitations")
    assert calls[-1]["json"] == {"email": "grace@acme.example", "first_name": "Grace", "last_name": "", "roles": []}
    assert calls[-1]["params"] == {"tenant_id": "acme"}
    assert out.output == "Invited grace@acme.example to acme; they register through the link.\n"
    existing = runner.invoke(people_command, ["invite", "eve@other.example", "--api-url", "http://x"])
    assert "already have an account" in existing.output


def test_invitations_lists_the_open_ones(calls: List[Dict[str, Any]]) -> None:
    out = CliRunner().invoke(people_command, ["invitations", "--api-url", "http://x"])
    assert out.exit_code == 0, out.output
    assert out.output.splitlines() == [
        "Grace Hopper <grace@acme.example>: pending; sent 2026-11-11T10:00:00Z; link ends 2026-11-11T22:00:00Z; id inv-1",
        "old@acme.example: expired; sent 2026-11-01T10:00:00Z; link ends 2026-11-01T22:00:00Z; id inv-2",
    ]


def test_resend_and_cancel_name_an_invitation_by_email_or_id(calls: List[Dict[str, Any]]) -> None:
    runner = CliRunner()
    out = runner.invoke(people_command, ["resend", "GRACE@acme.example", "--api-url", "http://x"])
    assert out.exit_code == 0, out.output
    assert (calls[-1]["method"], calls[-1]["url"]) == ("POST", "http://x/api/v1/people/invitations/inv-1/resend")
    assert out.output == "Mailed the invitation to grace@acme.example again.\n"
    out = runner.invoke(people_command, ["cancel", "inv-2", "--api-url", "http://x"])
    assert (calls[-1]["method"], calls[-1]["url"]) == ("DELETE", "http://x/api/v1/people/invitations/inv-2")
    assert out.output == "Cancelled the invitation to old@acme.example.\n"
    missing = runner.invoke(people_command, ["cancel", "nobody@acme.example", "--api-url", "http://x"])
    assert missing.exit_code != 0 and "No open invitation" in missing.output


def test_invite_names_the_roles_given_on_joining(calls: List[Dict[str, Any]]) -> None:
    out = CliRunner().invoke(people_command, ["invite", "grace@acme.example", "--role", "approver", "--role", "finance",
                                              "--admin", "--api-url", "http://x"])
    assert out.exit_code == 0, out.output
    assert calls[-1]["json"]["roles"] == ["approver", "finance", "tenant-admin"]
    assert out.output.splitlines()[1] == "Roles on joining: approver, finance, tenant-admin"


def test_services_prints_each_persons_services_and_what_they_have_not_connected(calls: List[Dict[str, Any]]) -> None:
    out = CliRunner().invoke(people_command, ["services", "--tenant-id", "acme", "--api-url", "http://x"])
    assert out.exit_code == 0, out.output
    assert (calls[0]["method"], calls[0]["url"], calls[0]["params"]) == (
        "GET", "http://x/api/v1/people/services", {"tenant_id": "acme"})
    assert out.output.splitlines() == [
        "Acme Admin: none; not connected: GitHub, Slack",
        "Ada: GitHub (connected), Google Workspace (needs reconnect); not connected: Slack",
        "u-ghost: none; not connected: GitHub, Slack",
    ]
    assert [c["method"] for c in calls] == ["GET", "GET"]  # read only
