"""
Motet - Schedule List Row Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-23

Description:
    Each row of ``GET /api/v1/schedules`` says enough for a person to tell
    their schedules apart: ``summary`` is an agent turn's last user message
    (whitespace folded, cut to 160 characters) or the tool a tool run calls,
    ``conversation_id`` is the chat the schedule was made in,
    ``workflow_id`` the saved workflow a workflow's schedule runs, and
    ``last_error`` is the last failure. ``GET /api/v1/schedules/{id}`` shows
    the same fields, plus the schedule's ``command_data``. A row also
    carries ``created_by``, ``target`` and ``accounts``: what the caller's
    own schedule that can still fire needs of their accounts, computed on
    the server; ``[]`` for any other schedule, and ``None`` when the
    Lockbox cannot be read, which leaves the schedules listed.

Dependencies:
    - fastapi TestClient over the schedules router with a fake schedule_manager
    - a fake Lockbox (which entries the caller has connected) over MemoryRedis use records

Usage:
    pytest tests/unit/interfaces/api/test_schedules_list_rows.py -q
"""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import motet.interfaces.api.v1.schedules as schedules_module
from motet.core.orchestration.scheduling import accounts
from motet.core.orchestration.scheduling.models import (
    ScheduleFilter, ScheduleMetadata, ScheduleStatus, ScheduleType, schedule_target_digest,
)
from motet.core.security import lockbox as lb
from motet.core.security import lockbox_uses as uses
from motet.core.types import Principal
from motet.interfaces.api.shared.auth import get_current_principal
from motet.core.tenancy.tenant_projection import revision_key
from tests.fixtures.memory_redis import MemoryRedis

ALICE = Principal(id="alice", roles=["user"], tenant_id="acme", project_id="default")


def _schedule(schedule_id: str, metadata: Dict[str, Any], last_error: str | None = None,
              created_by: str | None = "alice", status: ScheduleStatus = ScheduleStatus.ACTIVE) -> ScheduleMetadata:
    return ScheduleMetadata(
        schedule_id=schedule_id, command_id=f"cmd-{schedule_id}", command_type="core.agent_turn",
        schedule_type=ScheduleType.RECURRING, interval_seconds=3600, tenant_id="acme", created_by=created_by,
        made_by=created_by or "",
        created_at=datetime.now(timezone.utc), metadata=metadata, last_error=last_error, status=status,
    )


def test_a_recurring_schedule_says_how_often_in_words() -> None:
    hourly = _schedule("s1", {})
    assert schedules_module._schedule_view(hourly)["repeats"] == "Every hour"
    once = hourly.model_copy(update={"schedule_type": ScheduleType.DELAYED, "interval_seconds": None})
    assert schedules_module._schedule_view(once)["repeats"] is None


class _Lockbox:
    """Which entries Alice has connected, and the project's setting for the agent's own code."""

    def __init__(self) -> None:
        self.connected = {"github"}
        self.code_allowed = True
        self.down = False

    async def describe(self, entry: str, tenant_id: str, project_id: str, principal_id: str) -> Any:
        if self.down:
            raise RuntimeError("vault unreachable")
        state = lb.STATE_CONNECTED if entry in self.connected and principal_id == "alice" else "needs_connection"
        return SimpleNamespace(entry=entry, title={"github": "GitHub"}.get(entry, entry), state=state)

    def project_allows_code(self, tenant: str, project: str) -> bool:
        return self.code_allowed


@pytest.fixture(autouse=True)
def box(monkeypatch: pytest.MonkeyPatch) -> _Lockbox:
    redis = MemoryRedis()
    found = _Lockbox()
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_portal_redis_client", lambda *_a, **_k: redis)
    monkeypatch.setattr(lb, "get_lockbox", lambda: found)
    redis.set(revision_key("acme"), "1")  # the organization's services are projected, with nothing narrowed
    return found


class _Manager:
    def __init__(self, schedules: List[ScheduleMetadata]) -> None:
        self.schedules = schedules

    def list_schedules(self, filters: ScheduleFilter) -> List[ScheduleMetadata]:
        return self.schedules

    def get_schedule(self, schedule_id: str) -> ScheduleMetadata | None:
        return next((s for s in self.schedules if s.schedule_id == schedule_id), None)


def _client(monkeypatch: pytest.MonkeyPatch, *schedules: ScheduleMetadata, principal: Principal = ALICE) -> TestClient:
    monkeypatch.setattr(schedules_module, "schedule_manager", _Manager(list(schedules)))
    app = FastAPI()
    app.include_router(schedules_module.router)
    app.dependency_overrides[get_current_principal] = lambda: principal
    return TestClient(app)


def _rows(monkeypatch: pytest.MonkeyPatch, *schedules: ScheduleMetadata) -> Dict[str, Dict[str, Any]]:
    rows = _client(monkeypatch, *schedules).get("/api/v1/schedules").json()["schedules"]
    return {row["schedule_id"]: row for row in rows}


def test_an_agent_turn_is_summed_up_by_its_last_user_message(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = _rows(monkeypatch, _schedule("turn", {
        "original_command_data": {"messages": [
            {"role": "system", "content": "be brief"},
            {"role": "user", "content": "Check  the\nnews"},
        ]},
        "distributed_context": {"conversation_id": "conv-1"},
    }, last_error="model timed out"))
    assert rows["turn"]["summary"] == "Check the news"
    assert rows["turn"]["conversation_id"] == "conv-1"
    assert rows["turn"]["last_error"] == "model timed out"


def test_a_tool_run_is_summed_up_by_its_tool_and_long_text_is_cut(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = _rows(
        monkeypatch,
        _schedule("tool", {"original_command_data": {"tool_name": "core.current_time", "parameters": {}}}),
        _schedule("long", {"original_command_data": {"messages": [{"role": "user", "content": "x" * 400}]}}),
        _schedule("bare", {}),
    )
    assert rows["tool"]["summary"] == "core.current_time"
    assert rows["tool"]["conversation_id"] is None
    assert len(rows["long"]["summary"]) == 160 and rows["long"]["summary"].endswith("…")
    assert rows["bare"]["summary"] is None


def test_a_row_names_the_saved_workflow_it_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    flow = _schedule("flow", {"original_command_data": {"workflow_id": "daily_report", "context": {}}})
    flow.command_type = "core.workflow_execution"
    rows = _rows(monkeypatch, flow, _schedule("turn", {"original_command_data": {"workflow_id": "not_a_workflow"}}))
    assert rows["flow"]["workflow_id"] == "daily_report"
    # Only a schedule that runs a workflow names one.
    assert rows["turn"]["workflow_id"] is None


def test_the_detail_shows_what_the_list_shows_and_the_command_data(monkeypatch: pytest.MonkeyPatch) -> None:
    schedule = _schedule("turn", {
        "original_command_data": {"messages": [{"role": "user", "content": "Check the news"}]},
        "distributed_context": {"conversation_id": "conv-1"},
    }, last_error="model timed out")
    client = _client(monkeypatch, schedule)
    row = client.get("/api/v1/schedules").json()["schedules"][0]
    detail = client.get("/api/v1/schedules/turn").json()["schedule"]
    assert detail["command_data"] == {"messages": [{"role": "user", "content": "Check the news"}]}
    assert {k: v for k, v in detail.items() if k != "command_data"} == row


CHAT = {"original_command_data": {"messages": [{"role": "user", "content": "list my PRs"}]},
        "distributed_context": {"conversation_id": "conv-1"}}


def test_a_row_carries_its_creator_its_target_and_the_accounts_its_runs_need(
        monkeypatch: pytest.MonkeyPatch, box: _Lockbox) -> None:
    mine = _schedule("mine", CHAT)
    digest = schedule_target_digest(mine)
    uses.set_use("acme", "github", "default", "alice", uses.schedule_consumer("mine"), access="write", target=digest)
    rows = _rows(monkeypatch, mine)
    assert (rows["mine"]["created_by"], rows["mine"]["target"]) == ("alice", digest)
    assert rows["mine"]["accounts"] == [{
        "entry": "github", "title": "GitHub", "reaches": "`gh` and `git` to github.com", "status": "allowed",
        "approved": True, "access": "write", "stale": False, "refused_at": None, "reason": ""}]


def test_a_refused_run_shows_on_its_schedules_row_with_when_it_ran(monkeypatch: pytest.MonkeyPatch) -> None:
    mine = _schedule("mine", CHAT)
    accounts.record_refused_run("acme", "mine", "github", target=schedule_target_digest(mine), project_id="default",
                                principal_id="alice")
    [row] = _rows(monkeypatch, mine)["mine"]["accounts"]
    assert (row["status"], row["approved"], row["access"]) == ("refused", False, "read")
    assert row["refused_at"] == accounts.refused(accounts.latest_fire("acme", "mine", "github"))["at"]


def test_only_the_creators_own_schedules_that_can_still_fire_carry_accounts(
        monkeypatch: pytest.MonkeyPatch, box: _Lockbox) -> None:
    uses.set_use("acme", "github", "default", "alice", uses.conversation_consumer("conv-1"))
    schedules = (_schedule("mine", CHAT), _schedule("paused", CHAT, status=ScheduleStatus.PAUSED),
                 _schedule("done", CHAT, status=ScheduleStatus.COMPLETED), _schedule("ben", CHAT, created_by="ben"),
                 _schedule("nobody", CHAT, created_by=None))
    rows = _rows(monkeypatch, *schedules)
    assert [a["status"] for a in rows["mine"]["accounts"]] == ["waiting"]
    assert [a["status"] for a in rows["paused"]["accounts"]] == ["waiting"]
    assert rows["done"]["accounts"] == rows["ben"]["accounts"] == rows["nobody"]["accounts"] == []
    # An admin listing the organization's schedules sees no accounts on anyone else's: only a creator approves.
    admin = Principal(id="ben", roles=["user", "tenant-admin"], tenant_id="acme", project_id="default")
    listed = _client(monkeypatch, *schedules, principal=admin).get("/api/v1/schedules").json()["schedules"]
    assert all(row["accounts"] == [] for row in listed)


def test_a_lockbox_that_cannot_be_read_leaves_the_schedules_listed_without_accounts(
        monkeypatch: pytest.MonkeyPatch, box: _Lockbox) -> None:
    box.down = True
    client = _client(monkeypatch, _schedule("mine", CHAT))
    [row] = client.get("/api/v1/schedules").json()["schedules"]
    assert row["schedule_id"] == "mine" and row["accounts"] is None
    assert client.get("/api/v1/schedules/mine").json()["schedule"]["accounts"] is None


def test_the_list_names_the_people_its_schedules_run_as(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.interfaces.api.shared.models import PrincipalLabel

    asked: List[Any] = []

    async def names(tenant_ids: Any, principal_ids: Any) -> Dict[str, PrincipalLabel]:
        ids = sorted(set(principal_ids) - {None})
        asked.append((tenant_ids, ids))
        return {"alice": PrincipalLabel(principal_id="alice", display_name="Alice A")}

    monkeypatch.setattr(schedules_module, "resolve_principals", names)
    body = _client(monkeypatch, _schedule("mine", CHAT), _schedule("nobody", CHAT, created_by=None)).get(
        "/api/v1/schedules").json()
    assert body["principals"]["alice"]["display_name"] == "Alice A"
    assert asked == [(["acme"], ["alice"])]
