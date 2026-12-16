"""
Motet - Case tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-25

Description:
    Cases (``motet.core.privacy.cases``): opening needs a name, a reason of
    5 to 500 characters, named people or one project, and 1 to 30 days,
    and is refused when the organization's setting is off; each change
    writes its Audit row first and a row that cannot be written stops it;
    only the holder renews; a closed or ended case is not open; the list
    keeps the open cases covering one person; an open case opens the
    covered person's items to its holder and to no one else. A case's
    diagnostics part (alone, allowed under off, or beside access) projects
    where it records, ends and renews on its own (1 to 168 hours, the
    holder renews, any admin ends) and goes when the case closes.

Dependencies:
    - pytest; motet.core.privacy (cases, grants, access); tests.fixtures.memory_catalog

Usage:
    pytest tests/unit/core/test_cases.py -q
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List

import pytest

from motet.core.privacy import cases
from motet.core.privacy.access import AccessBasis, Item, ItemKind, Reader, content_access
from motet.core.privacy.cases import CaseError, CaseErrorCode
from motet.core.privacy.grants import get_grant_record
from motet.core.tenancy.admin_data_access import AdminDataAccess

ON = AdminDataAccess.WITH_REASON


@pytest.fixture
def rows(memory_records: Dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> List[Dict[str, Any]]:
    written: List[Dict[str, Any]] = []
    monkeypatch.setattr("motet.core.audit.events.record_api_action",
                        lambda envelope, strict=False: written.append({**envelope, "strict": strict}))
    return written


def _open(**fields: Any) -> Any:
    values: Dict[str, Any] = {"tenant_id": "acme", "holder_id": "admin", "name": "Departure: Ada",
                              "reason": "HR ticket 88, hand-over", "setting": ON, "people": ["ada"]}
    values.update(fields)
    return cases.open_case(**values)


def test_opening_a_case_writes_its_row_first_and_holds_a_case_access_grant(rows: List[Dict[str, Any]]) -> None:
    case = _open()
    (row,) = rows
    assert row["command_type"] == "case.opened" and row["grant_id"] == case.grant_id and row["strict"] is True
    assert "Departure: Ada" in row["detail"] and "people: ada" in row["detail"]
    stored = get_grant_record().get("acme", case.grant_id)
    assert stored is not None and stored.case_id == case.grant_id and stored.people == ("ada",)
    assert stored.ends_at is not None and timedelta(days=6) < stored.ends_at - stored.starts_at <= timedelta(days=7)


@pytest.mark.parametrize("fields", [
    {"name": ""}, {"reason": "no"}, {"people": [], "project_id": None}, {"people": ["ada"], "project_id": "p"},
    {"days": 0}, {"days": 31},
])
def test_a_case_needs_a_name_a_reason_one_scope_and_1_to_30_days(rows: List[Dict[str, Any]],
                                                                  fields: Dict[str, Any]) -> None:
    with pytest.raises(CaseError) as refused:
        _open(**fields)
    assert refused.value.code is CaseErrorCode.INVALID and rows == []


def test_no_case_is_opened_or_renewed_when_the_setting_is_off(rows: List[Dict[str, Any]]) -> None:
    case = _open()
    for change in (lambda: _open(setting=AdminDataAccess.OFF),
                   lambda: cases.renew_case("acme", case.grant_id, actor_id="admin", setting=AdminDataAccess.OFF)):
        with pytest.raises(CaseError) as refused:
            change()
        assert refused.value.code is CaseErrorCode.ADMIN_ACCESS_OFF
    assert len(rows) == 1


def test_a_row_that_cannot_be_written_stops_the_change(memory_records: Dict[str, Any],
                                                       monkeypatch: pytest.MonkeyPatch) -> None:
    def _down(envelope: Dict[str, Any], strict: bool = False) -> None:
        raise RuntimeError("audit stream down")

    monkeypatch.setattr("motet.core.audit.events.record_api_action", _down)
    with pytest.raises(RuntimeError):
        _open()
    assert memory_records["access_grants"].grants == {}


def test_only_the_holder_renews_and_any_admin_closes(rows: List[Dict[str, Any]]) -> None:
    case = _open(days=2)
    with pytest.raises(CaseError) as refused:
        cases.renew_case("acme", case.grant_id, actor_id="other-admin", setting=ON)
    assert refused.value.code is CaseErrorCode.NOT_HOLDER
    renewed = cases.renew_case("acme", case.grant_id, actor_id="admin", setting=ON, days=30)
    assert renewed.ends_at is not None and renewed.ends_at - datetime.now(timezone.utc) > timedelta(days=29)
    closed = cases.close_case("acme", case.grant_id, actor_id="other-admin")
    assert closed.ended_at is not None
    assert [r["command_type"] for r in rows] == ["case.opened", "case.renewed", "case.closed"]
    with pytest.raises(CaseError) as again:
        cases.close_case("acme", case.grant_id, actor_id="admin")
    assert again.value.code is CaseErrorCode.NOT_OPEN
    with pytest.raises(CaseError) as missing:
        cases.get_case("globex", case.grant_id)
    assert missing.value.code is CaseErrorCode.NOT_FOUND


def test_the_list_keeps_recently_ended_cases_and_filters_open_ones_by_person(rows: List[Dict[str, Any]]) -> None:
    ada = _open()
    project = _open(people=[], project_id="default", name="Audit of default")
    ended = _open(people=["grace"], name="Old")
    cases.close_case("acme", ended.grant_id, actor_id="admin")

    assert {c.grant_id for c in cases.list_cases("acme")} == {ada.grant_id, project.grant_id, ended.grant_id}
    assert {c.grant_id for c in cases.list_cases("acme", subject_id="ada", project_id="default")} == {
        ada.grant_id, project.grant_id}
    assert {c.grant_id for c in cases.list_cases("acme", subject_id="grace", project_id="other")} == set()


def test_an_open_case_opens_the_covered_persons_items_to_its_holder_only(rows: List[Dict[str, Any]]) -> None:
    case = _open()
    item = Item(ItemKind.MEMORY, "ada", owner_id="ada", tenant_id="acme", project_id="default")
    grants = get_grant_record().active_for("acme", "admin")
    access = content_access(Reader("admin", "default", admin=True), item, setting=ON, grants=grants)
    assert (access.basis, access.grant_id) == (AccessBasis.CASE, case.grant_id)
    assert get_grant_record().active_for("acme", "other-admin") == []


@pytest.fixture
def projection(monkeypatch: pytest.MonkeyPatch) -> Any:
    from tests.fixtures.memory_redis import MemoryRedis

    redis = MemoryRedis()
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", lambda *_a, **_k: redis)
    return redis


def _scope(redis: Any, field: str) -> Any:
    from motet.core.activity.record import parse_scope_value, projection_key

    return parse_scope_value(redis.hget(projection_key("acme"), field))


def test_a_diagnostics_only_case_opens_under_off_and_projects_where_it_records(
        rows: List[Dict[str, Any]], projection: Any) -> None:
    case = _open(setting=AdminDataAccess.OFF, access=False, diagnostics_hours=24, people=[], project_id="default")

    assert case.kind.value == "case_diagnostics" and case.case_id == case.grant_id
    assert [r["command_type"] for r in rows] == ["case.diagnostics_opened"]
    assert _scope(projection, "project:default")[0] == case.grant_id and _scope(projection, "tenant") is None
    with pytest.raises(CaseError) as refused:
        _open(setting=AdminDataAccess.OFF, diagnostics_hours=24)  # an access part is still refused under off
    assert refused.value.code is CaseErrorCode.ADMIN_ACCESS_OFF


def test_a_case_naming_people_records_the_organization_and_its_parts_end_separately(
        rows: List[Dict[str, Any]], projection: Any) -> None:
    case = _open(diagnostics_hours=24)
    parts = cases.case_parts("acme", case.grant_id)
    assert parts.access is not None and parts.diagnostics is not None and _scope(projection, "tenant") is not None

    with pytest.raises(CaseError):
        cases.renew_diagnostics("acme", case.grant_id, actor_id="other-admin", hours=48)
    renewed = cases.renew_diagnostics("acme", case.grant_id, actor_id="admin", hours=168)
    assert renewed.diagnostics is not None and renewed.diagnostics.ends_at is not None
    with pytest.raises(CaseError):
        cases.renew_diagnostics("acme", case.grant_id, actor_id="admin", hours=169)

    ended = cases.end_diagnostics("acme", case.grant_id, actor_id="other-admin")
    assert ended.diagnostics is not None and ended.diagnostics.ended_at is not None
    assert projection.hgetall("acme:tenant:diagnostics") == {}
    assert cases.case_parts("acme", case.grant_id).access.active(datetime.now(timezone.utc))
    assert [r["command_type"] for r in rows] == [
        "case.opened", "case.diagnostics_opened", "case.diagnostics_renewed", "case.diagnostics_ended"]


def test_closing_a_case_ends_both_parts(rows: List[Dict[str, Any]], projection: Any) -> None:
    case = _open(project_id="default", people=[], diagnostics_hours=24)
    cases.close_case("acme", case.grant_id, actor_id="admin")
    parts = cases.case_parts("acme", case.grant_id)
    assert parts.access.ended_at is not None and parts.diagnostics.ended_at is not None
    assert projection.hgetall("acme:tenant:diagnostics") == {}
    assert {c.case_id for c in cases.list_case_parts("acme")} == {case.grant_id}
