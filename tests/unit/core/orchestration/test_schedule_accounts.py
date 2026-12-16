"""
Motet - A schedule's accounts and whose schedule it is: tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-20

Description:
    ``requests.own_schedule`` is the one rule for whose schedule it is:
    its creator's, in the caller's tenant and project; a schedule with no
    creator is nobody's, and a listing with ``own`` follows the same rule.
    ``accounts.schedule_accounts`` says, once on the server, what a
    schedule's row shows of its creator's accounts: approved and at which
    level, switched off, approved for another target (``stale``), refused
    in a run of what it runs now, or waiting because the chat it runs in
    gives its code the account. The refused runs are recorded per
    schedule and entry and forgotten for an entry or for the schedule.
    A fire records which use asked (the agent's own code or a skill),
    and a use the organization's narrowing refuses is ``not_allowed``
    with its reason, whatever the person approved.

Dependencies:
    - tests.fixtures.memory_redis.MemoryRedis for the organization's Valkey
    - config/lockbox_templates.yaml for the entries a workspace's proxy can add

Usage:
    pytest tests/unit/core/orchestration/test_schedule_accounts.py -q
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

import pytest

from motet.core.commands.distributed import ScheduleType
from motet.core.orchestration.scheduling import accounts
from motet.core.orchestration.scheduling import requests
from motet.core.orchestration.scheduling.models import ScheduleMetadata, schedule_target_digest
from motet.core.security import lockbox_uses as uses
from motet.core.security.lockbox_services import OrganizationRecord, services_key
from motet.core.tenancy.tenant_projection import revision_key
from tests.fixtures.memory_redis import MemoryRedis

pytestmark = pytest.mark.unit

GITHUB_REACHES = "`gh` and `git` to github.com"
CONNECTED = {"github": "GitHub", "google_workspace": "Google Workspace"}


def _schedule(schedule_id: str = "s1", *, created_by: Optional[str] = "ada", project_id: Optional[str] = "p1",
              tenant_id: str = "acme", conversation_id: str = "c1", runs: str = "list my PRs") -> ScheduleMetadata:
    context = {"conversation_id": conversation_id} if conversation_id else {}
    return ScheduleMetadata(
        schedule_id=schedule_id, command_id=f"cmd-{schedule_id}", command_type="core.agent_turn",
        schedule_type=ScheduleType.RECURRING, tenant_id=tenant_id, project_id=project_id, created_by=created_by,
        made_by=created_by or "",
        metadata={"original_command_data": {"input": runs}, "distributed_context": context})


class _Manager:
    def __init__(self, *schedules: ScheduleMetadata) -> None:
        self.stored = {s.schedule_id: s for s in schedules}

    def get_schedule(self, schedule_id: str, tenant_id: Any = None) -> Optional[ScheduleMetadata]:
        found = self.stored.get(schedule_id)
        return found if found is not None and (not tenant_id or found.tenant_id == tenant_id) else None


@pytest.fixture
def redis(monkeypatch: pytest.MonkeyPatch) -> MemoryRedis:
    client = MemoryRedis()
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_portal_redis_client", lambda *_a, **_k: client)
    client.set(revision_key("acme"), "1")  # the organization's services are projected, with nothing narrowed
    return client


# --- whose schedule it is ---

def test_a_schedule_is_its_creators_in_their_tenant_and_project_and_one_with_no_creator_is_nobodys() -> None:
    mine, theirs, nobodys = _schedule("s1"), _schedule("s2", created_by="ben"), _schedule("s3", created_by=None)
    elsewhere, other_org = _schedule("s4", project_id="p2"), _schedule("s5", tenant_id="globex")
    blank = _schedule("s6", created_by="   ")
    manager = _Manager(mine, theirs, nobodys, elsewhere, other_org, blank)
    assert requests.own_schedule(manager, "acme", "p1", "ada", "s1") is mine
    for other in ("s2", "s3", "s4", "s5", "s6", "missing", ""):
        assert requests.own_schedule(manager, "acme", "p1", "ada", other) is None, other
    # No principal is nobody, even for a schedule with no creator.
    assert requests.own_schedule(manager, "acme", "p1", None, "s3") is None
    assert requests.own_schedule(manager, "acme", "p1", "", "s3") is None
    # A schedule or a request with no project is in the default one.
    unprojected = _schedule("s7", project_id=None)
    assert requests.is_own_schedule(unprojected, "acme", "default", "ada")
    assert requests.is_own_schedule(unprojected, "acme", None, "ada")
    assert not requests.is_own_schedule(unprojected, "acme", "p1", "ada")


def test_a_listing_with_own_shows_a_schedule_by_the_same_rule_and_the_summary_names_its_creator() -> None:
    manager = _Manager(_schedule("s1"), _schedule("s3", created_by=None))

    def listed(schedule_id: str, own: bool) -> List[Dict[str, Any]]:
        return requests.list_schedules_for(manager, tenant_id="acme", project_id="p1", principal_id="ada",
                                           schedule_id=schedule_id, include_metadata=False, own=own)["schedules"]

    [row] = listed("s1", True)
    assert (row["created_by"], row["target"]) == ("ada", schedule_target_digest(manager.stored["s1"]))
    # The plain listing still shows a schedule nobody created to whoever lists it; the own one does not.
    assert [r["schedule_id"] for r in listed("s3", False)] == ["s3"]
    assert listed("s3", True) == []


# --- a schedule's accounts ---

def _approve(schedule: ScheduleMetadata, entry: str = "github", *, on: bool = True, access: str = "read",
             target: Optional[str] = None) -> None:
    uses.set_use("acme", entry, schedule.project_id, "ada", uses.schedule_consumer(schedule.schedule_id), on=on,
                 access=access, target=schedule_target_digest(schedule) if target is None else target)


def _rows(schedule: ScheduleMetadata, connected: Optional[Dict[str, str]] = None,
          code_allowed: bool = True) -> Dict[str, Dict[str, Any]]:
    found = accounts.schedule_accounts(schedule, CONNECTED if connected is None else connected,
                                       code_allowed=code_allowed)
    return {row["entry"]: row for row in found}


def test_an_approved_schedule_shows_its_level_and_a_switched_off_one_shows_off(redis: MemoryRedis) -> None:
    schedule = _schedule()
    _approve(schedule, access="write")
    assert _rows(schedule) == {"github": {
        "entry": "github", "title": "GitHub", "reaches": GITHUB_REACHES, "status": accounts.STATUS_ALLOWED,
        "approved": True, "access": "write", "stale": False, "refused_at": None, "reason": ""}}
    _approve(schedule, on=False, access="write")
    off = _rows(schedule)["github"]
    # Nothing is in force for an approval switched off: a button on it starts read only.
    assert (off["status"], off["approved"], off["access"], off["stale"]) == (accounts.STATUS_OFF, False, "read", False)


def test_an_approval_for_another_target_is_stale_and_never_allowed(redis: MemoryRedis) -> None:
    schedule = _schedule()
    _approve(schedule, access="write", target="what-it-ran-before")
    row = _rows(schedule)["github"]
    assert (row["status"], row["approved"], row["access"], row["stale"]) == (
        accounts.STATUS_CHANGED, False, "read", True)
    # Switched off, still stale: the approval names something the schedule no longer runs.
    _approve(schedule, on=False, target="what-it-ran-before")
    assert _rows(schedule)["github"]["stale"] is True


def test_a_chat_that_gives_its_code_an_account_leaves_the_schedule_waiting_where_the_project_allows_it(
        redis: MemoryRedis) -> None:
    schedule = _schedule()
    assert _rows(schedule) == {}
    uses.set_use("acme", "github", "p1", "ada", uses.conversation_consumer("c1"), access="write")
    row = _rows(schedule)["github"]
    assert (row["status"], row["approved"], row["access"], row["stale"]) == (
        accounts.STATUS_WAITING, False, "read", False)
    # The project's setting off, a chat switched off, or a schedule made outside a chat: nothing waits.
    assert _rows(schedule, code_allowed=False) == {}
    assert _rows(_schedule("s2", conversation_id="")) == {}
    uses.set_use("acme", "github", "p1", "ada", uses.conversation_consumer("c1"), on=False)
    assert _rows(schedule) == {}
    # With no record of its own, the chat takes the use for all the person's chats.
    uses.set_use("acme", "github", "p1", "ada", uses.ALL_CONVERSATIONS_CONSUMER)
    assert _rows(_schedule("s3", conversation_id="c9"))["github"]["status"] == accounts.STATUS_WAITING


def test_only_connected_entries_of_the_creator_show_and_a_schedule_with_no_creator_shows_none(
        redis: MemoryRedis) -> None:
    schedule = _schedule()
    _approve(schedule)
    assert _rows(schedule, connected={"google_workspace": "Google Workspace"}) == {}
    assert accounts.schedule_accounts(_schedule("s9", created_by=None), CONNECTED, code_allowed=True) == []


def test_a_refused_run_shows_until_the_schedule_is_approved_and_only_for_what_it_runs_now(redis: MemoryRedis) -> None:
    schedule = _schedule()
    digest = schedule_target_digest(schedule)
    accounts.record_refused_run("acme", "s1", "github", target=digest, project_id="p1", principal_id="ada",
                                task_id="t1")
    row = _rows(schedule)["github"]
    assert (row["status"], row["approved"], row["access"]) == (accounts.STATUS_REFUSED, False, "read")
    assert row["refused_at"] == accounts.refused(accounts.latest_fire("acme", "s1", "github"))["at"]
    # A refused run outranks a chat's grant: it is what actually happened.
    uses.set_use("acme", "github", "p1", "ada", uses.conversation_consumer("c1"))
    assert _rows(schedule)["github"]["status"] == accounts.STATUS_REFUSED
    # Approved: the row shows the approval, and no refusal.
    _approve(schedule)
    assert (_rows(schedule)["github"]["status"], _rows(schedule)["github"]["refused_at"]) == (
        accounts.STATUS_ALLOWED, None)
    # A refused run of something else the schedule ran says nothing of what it runs now.
    other = _schedule("s2")
    accounts.record_refused_run("acme", "s2", "github", target="before", project_id="p1", principal_id="ada")
    assert _rows(other, code_allowed=False) == {}


def test_refused_runs_are_kept_per_schedule_and_entry_and_forgotten_for_an_entry_or_the_schedule(
        redis: MemoryRedis) -> None:
    for schedule_id, entry in (("s1", "github"), ("s1", "google_workspace"), ("s2", "github")):
        accounts.record_refused_run("acme", schedule_id, entry, target="t", project_id=None, principal_id="ada")
    assert accounts.refused(accounts.latest_fire("acme", "s1", "github"))["project_id"] == "default"
    assert accounts.forget_refused_runs("acme", "s1", ["github"]) == 1
    assert accounts.refused(accounts.latest_fire("acme", "s1", "github")) is None
    assert accounts.forget_refused_runs("acme", "s1") == 1
    assert accounts.refused(accounts.latest_fire("acme", "s1", "google_workspace")) is None
    assert accounts.refused(accounts.latest_fire("acme", "s2", "github")) is not None
    with pytest.raises(ValueError):
        accounts.record_refused_run("", "s1", "github", target="t", project_id="p1", principal_id="ada")
    with pytest.raises(ValueError):
        accounts.record_refused_run("acme", "", "github", target="t", project_id="p1", principal_id="ada")


def test_a_refused_run_shows_only_as_a_run_of_this_schedule_by_its_creator_in_its_project(redis: MemoryRedis) -> None:
    """A stray or planted row never puts an account on the row: it must name what the schedule runs now, its
    creator and its project, and an entry a workspace's proxy can add that the creator has connected."""
    schedule = _schedule(conversation_id="")
    digest = schedule_target_digest(schedule)

    def shown(entry: str = "github", connected: Optional[Dict[str, str]] = None, **row: Any) -> Dict[str, Any]:
        accounts.forget_refused_runs("acme", "s1")
        fields = {"target": digest, "project_id": "p1", "principal_id": "ada", **row}
        accounts.record_refused_run("acme", "s1", entry, **fields)
        return _rows(schedule, connected=connected)

    assert shown()["github"]["status"] == accounts.STATUS_REFUSED
    assert shown(target="what-it-ran-before") == {}
    assert shown(principal_id="ben") == {}
    assert shown(project_id="p2") == {}
    assert shown(entry="linear", connected={**CONNECTED, "linear": "Linear"}) == {}  # no proxy part
    assert shown(connected={"google_workspace": "Google Workspace"}) == {}  # not connected


# --- the organization's narrowing ---

def _narrow(redis: MemoryRedis, entry: str = "github", **switches: bool) -> None:
    record = OrganizationRecord.from_json(entry, {"narrowing": switches})
    redis.hset(services_key("acme"), entry, record.to_json())


def test_a_use_the_organization_refuses_is_not_allowed_whatever_the_person_approved(redis: MemoryRedis) -> None:
    schedule = _schedule()
    digest = schedule_target_digest(schedule)
    _approve(schedule, "google_workspace")
    # A fire whose skill asked for the entry: the row judges the narrowing for skills.
    accounts.record_fire_use("acme", "s1", "google_workspace", "bundle:lockbox-google-skill", target=digest,
                             project_id="p1", principal_id="ada")
    assert _rows(schedule)["google_workspace"]["status"] == accounts.STATUS_ALLOWED
    _narrow(redis, "google_workspace", not_for_skills_bundles=True)
    row = _rows(schedule)["google_workspace"]
    assert (row["status"], row["approved"], row["access"], row["reason"]) == (
        accounts.STATUS_NOT_ALLOWED, False, "read", "organization_not_for_skills")
    # Not for the agent's own code says nothing of a skill's use.
    _narrow(redis, "google_workspace", not_for_agent_code=True)
    assert _rows(schedule)["google_workspace"]["status"] == accounts.STATUS_ALLOWED
    # The approval's fire record is a use, never a refused run.
    assert accounts.refused(accounts.latest_fire("acme", "s1", "google_workspace")) is None


def test_a_use_with_no_fire_is_judged_as_the_agents_own_code(redis: MemoryRedis) -> None:
    schedule = _schedule()
    _approve(schedule)
    _narrow(redis, not_for_skills_bundles=True)
    assert _rows(schedule)["github"]["status"] == accounts.STATUS_ALLOWED
    _narrow(redis, not_for_agent_code=True)
    assert (_rows(schedule)["github"]["status"], _rows(schedule)["github"]["reason"]) == (
        accounts.STATUS_NOT_ALLOWED, "organization_not_for_code")
    # Not offered refuses every use, a refused run's and a waiting chat's too.
    _narrow(redis, not_offered=True)
    accounts.record_refused_run("acme", "s2", "github", target=schedule_target_digest(_schedule("s2")),
                                project_id="p1", principal_id="ada", consumer="bundle:gh-skills")
    assert _rows(_schedule("s2"))["github"]["reason"] == "organization_not_offered"
    uses.set_use("acme", "github", "p1", "ada", uses.conversation_consumer("c1"))
    assert _rows(_schedule("s3"))["github"]["status"] == accounts.STATUS_NOT_ALLOWED


def test_settings_that_cannot_be_read_are_never_assumed_away(redis: MemoryRedis) -> None:
    schedule = _schedule()
    _approve(schedule)
    redis.delete(revision_key("acme"))
    row = _rows(schedule)["github"]
    assert (row["status"], row["reason"]) == (accounts.STATUS_NOT_ALLOWED, "organization_services_unknown")


def test_a_fire_row_from_another_target_says_nothing_of_the_use(redis: MemoryRedis) -> None:
    schedule = _schedule()
    _approve(schedule, "google_workspace")
    accounts.record_fire_use("acme", "s1", "google_workspace", "bundle:lockbox-google-skill", target="before",
                             project_id="p1", principal_id="ada")
    _narrow(redis, "google_workspace", not_for_skills_bundles=True)
    assert _rows(schedule)["google_workspace"]["status"] == accounts.STATUS_ALLOWED


def test_a_held_to_read_service_shows_the_level_a_fire_gets(redis: MemoryRedis) -> None:
    """The row says what a fire is given: the person's write is read once the organization holds the service to
    read, as ``workspace_entries`` lowers it."""
    schedule = _schedule()
    _approve(schedule, access="write")
    assert _rows(schedule)["github"]["access"] == "write"
    _narrow(redis, read_only=True)
    row = _rows(schedule)["github"]
    assert (row["status"], row["approved"], row["access"]) == (accounts.STATUS_ALLOWED, True, "read")


def test_an_approval_from_before_the_organization_changed_its_service_holds_for_no_fire(redis: MemoryRedis) -> None:
    """A schedule approved for an organization's own service, which the organization then changed: no fire is
    given the account (``schedule_use``), and the row says so as stale, with the reason."""
    from motet.core.security.lockbox_services import REASON_SERVICE_CHANGED, TokenService
    from tests.fixtures.org_services import define_service

    crm = TokenService(title="Acme CRM", hosts=("api.crm.example",), header_format="named", header_name="X-API-Key")
    define_service(redis, "acme", "org_crm", crm.definition(), revision=1)
    schedule = _schedule()
    _approve(schedule, "org_crm")
    connected = {"org_crm": "Acme CRM"}
    assert _rows(schedule, connected)["org_crm"]["status"] == accounts.STATUS_ALLOWED
    moved = TokenService(**{**crm.__dict__, "hosts": ("api.crm.example", "files.crm.example")})
    define_service(redis, "acme", "org_crm", moved.definition(), revision=2)
    digest = schedule_target_digest(schedule)
    assert uses.schedule_use("acme", "org_crm", "p1", "ada", "s1", digest) is None
    row = _rows(schedule, connected)["org_crm"]
    assert (row["status"], row["approved"], row["stale"], row["reason"]) == (
        accounts.STATUS_CHANGED, False, True, REASON_SERVICE_CHANGED)
