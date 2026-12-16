"""
Motet - Schedules Ownership Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-08

Description:
    A schedule belongs to the principal that created it. A member of the
    tenant lists its own schedules and gets 404 (never 403, never the
    record) for another member's on get, cancel, delete, suspend and resume;
    a tenant admin sees and changes every schedule in its tenant, and with
    ``mine=true`` lists only its own; a schedule of another tenant is 403 as
    before.

Dependencies:
    - fastapi TestClient over the schedules router with a fake schedule_manager

Usage:
    pytest tests/unit/interfaces/api/test_schedules_ownership.py -q
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import List, Optional

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import motet.interfaces.api.v1.schedules as schedules_module
from motet.core.orchestration.scheduling.models import ScheduleFilter, ScheduleMetadata, ScheduleType
from motet.core.types import Principal
from motet.interfaces.api.shared.auth import get_current_principal

ALICE = Principal(id="alice", roles=["user"], tenant_id="acme", project_id="default")
BOB = Principal(id="bob", roles=["user"], tenant_id="acme", project_id="default")
ACME_ADMIN = Principal(id="acme-admin", roles=["tenant-admin"], tenant_id="acme", project_id="default")


def _schedule(schedule_id: str, created_by: str, tenant_id: str = "acme") -> ScheduleMetadata:
    return ScheduleMetadata(
        schedule_id=schedule_id, command_id=f"cmd-{schedule_id}", command_type="core.current_time", schedule_type=ScheduleType.RECURRING,
        interval_seconds=60, tenant_id=tenant_id, created_by=created_by,
        created_at=datetime.now(timezone.utc), metadata={},
    )


class _Manager:
    def __init__(self, schedules: List[ScheduleMetadata]) -> None:
        self.schedules = {s.schedule_id: s for s in schedules}
        self.changed: List[str] = []

    def get_schedule(self, schedule_id: str) -> Optional[ScheduleMetadata]:
        return self.schedules.get(schedule_id)

    def list_schedules(self, filters: ScheduleFilter) -> List[ScheduleMetadata]:
        rows = [s for s in self.schedules.values() if s.tenant_id == filters.tenant_id]
        if filters.created_by:
            rows = [s for s in rows if s.created_by == filters.created_by]
        return rows

    def _change(self, schedule_id: str) -> bool:
        self.changed.append(schedule_id)
        return schedule_id in self.schedules

    cancel_schedule = suspend_schedule = resume_schedule = delete_schedule = _change


@pytest.fixture
def manager(monkeypatch: pytest.MonkeyPatch) -> _Manager:
    fake = _Manager([_schedule("s-alice", "alice"), _schedule("s-bob", "bob"), _schedule("s-globex", "gina", "globex")])
    monkeypatch.setattr(schedules_module, "schedule_manager", fake)
    return fake


def _client(principal: Principal) -> TestClient:
    app = FastAPI()
    app.include_router(schedules_module.router)
    app.dependency_overrides[get_current_principal] = lambda: principal
    return TestClient(app)


def test_a_member_lists_only_its_own_schedules(manager: _Manager) -> None:
    ids = [row["schedule_id"] for row in _client(ALICE).get("/api/v1/schedules").json()["schedules"]]
    assert ids == ["s-alice"]


def test_a_tenant_admin_lists_every_schedule_in_its_tenant(manager: _Manager) -> None:
    ids = sorted(row["schedule_id"] for row in _client(ACME_ADMIN).get("/api/v1/schedules").json()["schedules"])
    assert ids == ["s-alice", "s-bob"]


def test_a_tenant_admin_asking_for_its_own_lists_only_those(manager: _Manager) -> None:
    manager.schedules["s-admin"] = _schedule("s-admin", "acme-admin")
    ids = [row["schedule_id"] for row in _client(ACME_ADMIN).get("/api/v1/schedules?mine=true").json()["schedules"]]
    assert ids == ["s-admin"]


@pytest.mark.parametrize("method,path", [
    ("GET", "/api/v1/schedules/s-bob"),
    ("DELETE", "/api/v1/schedules/s-bob"),
    ("DELETE", "/api/v1/schedules/s-bob/delete"),
    ("POST", "/api/v1/schedules/s-bob/suspend"),
    ("POST", "/api/v1/schedules/s-bob/resume"),
])
def test_another_members_schedule_is_not_found_and_not_changed(manager: _Manager, method: str, path: str) -> None:
    response = _client(ALICE).request(method, path)
    assert response.status_code == 404, response.text
    assert manager.changed == []


def test_the_creator_and_the_tenant_admin_may_change_it(manager: _Manager) -> None:
    assert _client(BOB).post("/api/v1/schedules/s-bob/suspend").status_code == 200
    assert _client(ACME_ADMIN).post("/api/v1/schedules/s-alice/suspend").status_code == 200
    assert manager.changed == ["s-bob", "s-alice"]


def test_resuming_a_failed_schedule_past_a_cap_answers_409(manager: _Manager, monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.orchestration.scheduling.caps import ScheduleCapReached

    def refused(schedule_id: str) -> bool:
        raise ScheduleCapReached("bob has 50 schedules that can still run, the most a person may have here (50)")

    monkeypatch.setattr(manager, "resume_schedule", refused)
    answer = _client(BOB).post("/api/v1/schedules/s-bob/resume")
    assert answer.status_code == 409 and "bob has 50" in answer.json()["detail"]
    monkeypatch.setattr(manager, "resume_schedule", lambda _id: False)  # completed, cancelled or past its end
    assert _client(BOB).post("/api/v1/schedules/s-bob/resume").status_code == 404


def test_another_tenants_schedule_is_still_403(manager: _Manager) -> None:
    assert _client(ACME_ADMIN).get("/api/v1/schedules/s-globex").status_code == 403
