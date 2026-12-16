"""
Motet - People Sweep Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-11

Description:
    Unit tests for the platform workers' people sweep: every managed member
    of every organization becomes unmanaged; removed people keep their
    membership unless the stack asks for it to be ended, and even then a
    member who is still managed is never dropped (that would delete their
    account); one organization's failure does not stop the others; and
    without the platform service account the pass is skipped. A person
    invited with roles gets them once they have joined, each with an Audit
    row first; nothing is given to someone who has not joined, was removed,
    or whose role cannot be given; and a row with neither an invitation nor
    a member behind it is dropped only once it is old. The scheduled
    task runs every five minutes on the platform's lifecycle queue and
    never lets a failure escape.

Dependencies:
    - motet.core.security.people_sweep: sweep_people, run_people_sweep, give_invited_roles
    - motet.core.security.people_invitations: the roles kept for invited people (in memory here)
    - motet.core.workers.schedule_tasks: sweep_people_memberships (the Taskiq task)

Usage:
    pytest tests/unit/core/security/test_people_sweep.py -q

Notes:
    - The client is an in-memory stand-in for ``KeycloakOrganizations``.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, Dict, List, Set, Tuple

import pytest

from motet.core.security import people_sweep
from motet.core.security.keycloak_organizations import KeycloakNotMember, KeycloakPeopleError
from motet.core.security.people_invitations import InvitedRoles
from motet.core.security.people_sweep import give_invited_roles, run_people_sweep, sweep_people


class _Client:
    def __init__(self) -> None:
        self.orgs: Dict[str, Dict[str, Any]] = {
            "o-acme": {"alias": "acme", "members": {"ada": False, "newbie": True, "grace": True}, "removed": {"newbie"}},
            "o-demo": {"alias": "demo-org", "members": {"grace": False}, "removed": set()},
        }
        self.broken_orgs: Set[str] = set()
        self.stuck: Set[str] = set()      # people whose type cannot be changed
        self.dropped: List[Tuple[str, str]] = []
        self.emails = {"ada": "ada@acme.example", "newbie": "newbie@acme.example", "grace": "grace@acme.example"}
        self.open_invitations: Dict[str, List[str]] = {"o-acme": [], "o-demo": []}
        self.given: List[Tuple[str, str, str]] = []

    def organizations(self) -> List[Tuple[str, str]]:
        return sorted((org_id, org["alias"]) for org_id, org in self.orgs.items())

    def members(self, org_id: str) -> List[Any]:
        if org_id in self.broken_orgs:
            raise KeycloakPeopleError("boom", status=500)
        return [SimpleNamespace(id=p, managed=m, email=self.emails.get(p, ""))
                for p, m in sorted(self.orgs[org_id]["members"].items())]

    def invitations(self, org_id: str) -> List[Any]:
        return [SimpleNamespace(email=e) for e in self.open_invitations[org_id]]

    def give_role(self, org_id: str, person_id: str, role: str) -> None:
        self.given.append((org_id, person_id, role))

    def member(self, org_id: str, person_id: str) -> Any:
        members = self.orgs[org_id]["members"]
        if person_id not in members:
            raise KeycloakNotMember("gone", status=404)
        return SimpleNamespace(id=person_id, managed=members[person_id])

    def make_unmanaged(self, org_id: str, person_id: str) -> None:
        if person_id in self.stuck:
            raise KeycloakPeopleError("refused", status=403)
        self.orgs[org_id]["members"][person_id] = False

    def removed_members(self, org_id: str) -> List[str]:
        return sorted(self.orgs[org_id]["removed"])

    def end_membership(self, org_id: str, alias: str, person_id: str) -> None:
        assert not self.orgs[org_id]["members"][person_id], "ending a managed membership deletes the account"
        del self.orgs[org_id]["members"][person_id]
        self.orgs[org_id]["removed"].discard(person_id)
        self.dropped.append((alias, person_id))


def test_every_managed_member_becomes_unmanaged_and_the_removed_stay() -> None:
    client = _Client()
    report = sweep_people(client)  # type: ignore[arg-type]
    assert report == {"status": "ok", "organizations": 2, "unmanaged": 2, "roles_given": 0, "dropped": 0,
                      "errors": []}
    assert client.orgs["o-acme"]["members"] == {"ada": False, "newbie": False, "grace": False}
    assert client.dropped == []
    assert sweep_people(client)["unmanaged"] == 0  # type: ignore[arg-type]


def test_removed_memberships_end_only_when_the_stack_asks_and_never_while_managed() -> None:
    client = _Client()
    client.stuck = {"newbie"}
    stuck = sweep_people(client, drop_removed=True)  # type: ignore[arg-type]
    assert (stuck["unmanaged"], stuck["dropped"]) == (1, 0) and "newbie" in client.orgs["o-acme"]["members"]

    client.stuck = set()
    done = sweep_people(client, drop_removed=True)  # type: ignore[arg-type]
    assert (done["unmanaged"], done["dropped"]) == (1, 1)
    assert client.dropped == [("acme", "newbie")] and "newbie" not in client.orgs["o-acme"]["members"]
    assert client.orgs["o-demo"]["members"] == {"grace": False}


def test_one_organizations_failure_is_reported_and_the_rest_run() -> None:
    client = _Client()
    client.broken_orgs = {"o-acme"}
    report = sweep_people(client)  # type: ignore[arg-type]
    assert report["status"] == "partial" and report["organizations"] == 1
    assert report["errors"] == [{"organization": "acme", "error": "boom"}]


def test_the_pass_is_skipped_without_the_platform_account_and_reads_the_drop_setting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(people_sweep, "platform_client", lambda: None)
    assert run_people_sweep()["status"] == "skipped"

    client = _Client()
    monkeypatch.setattr(people_sweep, "platform_client", lambda: client)
    monkeypatch.setattr(people_sweep, "get_config", lambda: SimpleNamespace(people_sweep_drop_removed=False))
    assert run_people_sweep()["dropped"] == 0
    monkeypatch.setattr(people_sweep, "get_config", lambda: SimpleNamespace(people_sweep_drop_removed=True))
    assert run_people_sweep()["dropped"] == 1


def test_a_keycloak_that_cannot_be_reached_is_an_error_report_not_an_exception(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Down(_Client):
        def organizations(self) -> List[Tuple[str, str]]:
            raise KeycloakPeopleError("connection refused")

    monkeypatch.setattr(people_sweep, "get_config", lambda: SimpleNamespace(people_sweep_drop_removed=False))
    assert run_people_sweep(_Down()) == {"status": "error", "error": "connection refused"}  # type: ignore[arg-type]


NOW = datetime.now(timezone.utc)


@pytest.fixture
def audit(monkeypatch: pytest.MonkeyPatch) -> List[Dict[str, Any]]:
    from motet.core.audit import events

    rows: List[Dict[str, Any]] = []

    def record(envelope: Dict[str, Any], *, strict: bool = False) -> None:
        assert strict
        rows.append(dict(envelope))

    monkeypatch.setattr(events, "record_api_action", record)
    return rows


def test_a_person_invited_with_roles_gets_them_once_they_have_joined(
    memory_records: Dict[str, Any], audit: List[Dict[str, Any]],
) -> None:
    record = memory_records["people_invitations"]
    record.put(InvitedRoles("acme", "Newbie@Acme.Example", ("approver", "tenant-admin"), "u-admin", NOW))
    record.put(InvitedRoles("acme", "later@acme.example", ("approver",), "u-admin", NOW))
    client = _Client()
    client.orgs["o-acme"]["removed"] = set()
    client.open_invitations["o-acme"] = ["later@acme.example"]

    report = sweep_people(client)  # type: ignore[arg-type]

    assert report["roles_given"] == 2
    assert client.given == [("o-acme", "newbie", "approver"), ("o-acme", "newbie", "tenant-admin")]
    assert [(r["command_type"], r["principal_id"], r["subject_id"], r["item_ref"]) for r in audit] == [
        ("people.role_granted", "u-admin", "newbie", "role:approver"),
        ("people.role_granted", "u-admin", "newbie", "role:tenant-admin")]
    # The one who has not accepted yet keeps their row; the one who joined has none left.
    assert [r.email for r in record.pending("acme")] == ["later@acme.example"]
    assert sweep_people(client)["roles_given"] == 0  # type: ignore[arg-type]


def test_nothing_is_given_to_a_removed_person_or_for_a_role_that_cannot_be_given(
    memory_records: Dict[str, Any], audit: List[Dict[str, Any]],
) -> None:
    record = memory_records["people_invitations"]
    record.put(InvitedRoles("acme", "newbie@acme.example", ("approver",), "u-admin", NOW))   # newbie is removed
    record.put(InvitedRoles("acme", "grace@acme.example", ("motet-admin", "admin", "finance"), "u-admin", NOW))
    client = _Client()
    assert give_invited_roles(client, "o-acme", "acme") == 1  # type: ignore[arg-type]
    assert client.given == [("o-acme", "grace", "finance")]
    assert record.pending("acme") == []


def test_a_row_with_no_invitation_and_no_member_is_dropped_only_once_it_is_old(
    memory_records: Dict[str, Any], audit: List[Dict[str, Any]],
) -> None:
    record = memory_records["people_invitations"]
    record.put(InvitedRoles("acme", "just-sent@acme.example", ("approver",), "u-admin", NOW))
    record.put(InvitedRoles("acme", "cancelled@acme.example", ("approver",), "u-admin", NOW - timedelta(hours=2)))
    client = _Client()
    assert give_invited_roles(client, "o-acme", "acme") == 0  # type: ignore[arg-type]
    assert [r.email for r in record.pending("acme")] == ["just-sent@acme.example"]
    assert audit == [] and client.given == []


def test_a_role_whose_audit_row_cannot_be_written_waits_for_the_next_pass(
    memory_records: Dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    from motet.core.audit import events

    def broken(envelope: Dict[str, Any], *, strict: bool = False) -> None:
        raise RuntimeError("audit stream down")

    monkeypatch.setattr(events, "record_api_action", broken)
    record = memory_records["people_invitations"]
    record.put(InvitedRoles("acme", "grace@acme.example", ("approver",), "u-admin", NOW))
    client = _Client()
    assert give_invited_roles(client, "o-acme", "acme") == 0  # type: ignore[arg-type]
    assert client.given == [] and [r.email for r in record.pending("acme")] == ["grace@acme.example"]


def test_the_task_runs_every_five_minutes_on_the_lifecycle_queue_and_swallows_nothing_silently(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from motet.core.workers import schedule_tasks as st

    schedule = st.sweep_people_memberships.labels["schedule"]
    assert schedule[0]["interval"] == timedelta(minutes=5)
    assert schedule[0]["labels"]["queue_name"] == st._lifecycle_queue()

    def broken() -> Dict[str, Any]:
        raise RuntimeError("valkey down")

    monkeypatch.setattr(people_sweep, "run_people_sweep", broken)
    body = getattr(st.sweep_people_memberships.original_func, "__wrapped__", st.sweep_people_memberships.original_func)
    assert body() == {"status": "error", "error": "valkey down"}
