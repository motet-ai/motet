"""
Motet - Admin data access API tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-29

Description:
    The routes of slice 2a over HTTP: the organization's setting (its
    tenant admin changes it, a member cannot, the Audit row comes first and
    a row that cannot be written changes nothing); cases (open, list,
    filter by person, renew by the holder only, close, refused under
    ``off``); the privacy notice (the sentences follow the setting and the
    project's file sharing); a memory View inside a case needs no reason,
    and the per-person listing is refused under ``off``.

Dependencies:
    - pytest, fastapi.testclient; motet.interfaces.http.create_app
    - tests.fixtures.memory_redis.MemoryRedis

Usage:
    pytest tests/unit/interfaces/api/test_admin_access_api.py -q
"""

from __future__ import annotations

from typing import Any, Dict, Iterator, List

import pytest
from fastapi.testclient import TestClient

from tests.fixtures.memory_redis import MemoryRedis

MEMBER = {"X-Principal-Id": "grace", "X-Tenant-Id": "acme", "X-Project-Id": "default"}
ADMIN = {"X-Principal-Id": "admin", "X-Tenant-Id": "acme", "X-Project-Id": "default", "X-Roles": "tenant-admin"}
OTHER_ADMIN = {**ADMIN, "X-Principal-Id": "admin-2"}


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch, memory_records: Dict[str, Any]) -> Iterator[TestClient]:
    monkeypatch.setenv("MOTET_ALLOW_INSECURE_PRINCIPAL_HEADERS", "true")
    memory_records["tenant"].seed("acme", "default")
    redis = MemoryRedis()
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", lambda *_a, **_k: redis)
    from motet.interfaces.http import create_app

    yield TestClient(create_app())


@pytest.fixture
def rows(monkeypatch: pytest.MonkeyPatch) -> List[Dict[str, Any]]:
    written: List[Dict[str, Any]] = []
    monkeypatch.setattr("motet.core.audit.events.record_api_action",
                        lambda envelope, strict=False: written.append({**envelope, "strict": strict}))
    return written


def _set(client: TestClient, value: str, headers: Dict[str, str] = ADMIN) -> Any:
    return client.put("/api/v1/tenants/acme/admin-data-access", headers=headers,
                      json={"admin_data_access": value, "reason": "Works council agreement"})


def test_the_organizations_admin_changes_the_setting_recorded_first(client: TestClient,
                                                                    rows: List[Dict[str, Any]]) -> None:
    assert client.get("/api/v1/tenants/acme", headers=ADMIN).json()["admin_data_access"] == "with_reason"
    assert _set(client, "off", MEMBER).status_code == 403 and rows == []

    changed = _set(client, "off")
    assert changed.status_code == 200 and changed.json()["admin_data_access"] == "off"
    (row,) = rows
    assert row["command_type"] == "api.admin_data_access_set" and row["strict"] is True
    assert row["detail"] == "with_reason -> off: Works council agreement"
    assert _set(client, "off").status_code == 200 and len(rows) == 1  # no change, no row
    assert client.put("/api/v1/tenants/acme/admin-data-access", headers=ADMIN,
                      json={"admin_data_access": "with_reason", "reason": "no"}).status_code == 422


def test_a_setting_change_that_cannot_be_recorded_changes_nothing(client: TestClient,
                                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    def _down(envelope: Dict[str, Any], strict: bool = False) -> None:
        raise RuntimeError("audit stream down")

    monkeypatch.setattr("motet.core.audit.events.record_api_action", _down)
    assert _set(client, "off").status_code == 503
    assert client.get("/api/v1/tenants/acme", headers=ADMIN).json()["admin_data_access"] == "with_reason"


def test_cases_open_list_renew_and_close(client: TestClient, rows: List[Dict[str, Any]]) -> None:
    opened = client.post("/api/v1/cases", headers=ADMIN,
                         json={"name": "Departure: Ada", "reason": "HR ticket 88", "people": ["ada"]})
    assert opened.status_code == 200, opened.text
    case = opened.json()
    assert case["open"] and case["yours"] and case["people"] == ["ada"]
    assert client.post("/api/v1/cases", headers=MEMBER,
                       json={"name": "x", "reason": "because", "people": ["ada"]}).status_code == 403
    assert client.post("/api/v1/cases", headers=ADMIN,
                       json={"name": "x", "reason": "because", "people": ["ada"], "project_id": "default"}
                       ).status_code == 422

    listed = client.get("/api/v1/cases", headers=ADMIN, params={"subject_id": "ada"}).json()
    assert [c["case_id"] for c in listed["cases"]] == [case["case_id"]] and listed["admin_data_access"] == "with_reason"
    assert client.get("/api/v1/cases", headers=ADMIN, params={"subject_id": "grace"}).json()["cases"] == []

    assert client.post(f"/api/v1/cases/{case['case_id']}/renew", headers=OTHER_ADMIN, json={"days": 3}).status_code == 403
    assert client.post(f"/api/v1/cases/{case['case_id']}/renew", headers=ADMIN, json={"days": 3}).status_code == 200
    closed = client.post(f"/api/v1/cases/{case['case_id']}/close", headers=OTHER_ADMIN)
    assert closed.status_code == 200 and not closed.json()["open"]
    assert client.post(f"/api/v1/cases/{case['case_id']}/close", headers=ADMIN).status_code == 409
    assert client.get("/api/v1/cases/nope", headers=ADMIN).status_code == 404
    assert [r["command_type"] for r in rows] == ["case.opened", "case.renewed", "case.closed"]

    _set(client, "off")
    refused = client.post("/api/v1/cases", headers=ADMIN, json={"name": "x", "reason": "because", "people": ["ada"]})
    assert refused.status_code == 403 and "off" in refused.json()["detail"]


def test_the_notice_follows_the_setting_and_the_projects_file_sharing(client: TestClient,
                                                                      rows: List[Dict[str, Any]]) -> None:
    notice = client.get("/api/v1/privacy/notice", headers=MEMBER).json()
    assert notice["admin_data_access"] == "with_reason" and notice["file_sharing"] == "members"
    assert "each time is recorded" in notice["admin_access_text"].lower()
    assert "private until you share" in notice["file_sharing_text"]
    tags = {t["key"]: t for t in notice["tags"]}
    assert tags["file_sharing"]["label"] == "Private until shared"
    assert tags["admin_access"] == {"key": "admin_access", "label": "Admins: with a reason",
                                    "text": notice["admin_access_text"]}
    _set(client, "off")
    notice = client.get("/api/v1/privacy/notice", headers=MEMBER).json()
    assert "cannot" in notice["admin_access_text"] and notice["tags"][1]["label"] == "Admins: no access"


def test_the_person_listing_is_refused_under_off(client: TestClient, rows: List[Dict[str, Any]],
                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    import motet.interfaces.api.v1.memories as memories

    monkeypatch.setattr(memories, "_fact_manager", lambda principal: pytest.fail("nothing should be read"))
    _set(client, "off")
    refused = client.get("/api/v1/memories/facts/people/ada", headers=ADMIN)
    assert refused.status_code == 403 and "counts only" in refused.json()["detail"]
