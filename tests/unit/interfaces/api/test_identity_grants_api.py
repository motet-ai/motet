"""
Motet - Own grants API tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-27

Description:
    ``GET /api/v1/identity/grants`` over HTTP: the caller's own open
    approver and reviewer grants in its organization, and nothing else
    (another person's, another organization's, an ended one, a case grant);
    a grant record that cannot be read is 503, not an empty list.

Dependencies:
    - fastapi.testclient; tests.fixtures (memory records)
    - motet.interfaces.api.v1.identity; motet.core.privacy.grants

Usage:
    pytest tests/unit/interfaces/api/test_identity_grants_api.py -q
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterator

import pytest
from fastapi.testclient import TestClient

from motet.core.privacy.grants import Grant, GrantKind

ADA = {"X-Principal-Id": "ada", "X-Tenant-Id": "acme", "X-Project-Id": "default"}


def _grant(grant_id: str, kind: GrantKind, holder: str = "ada", tenant: str = "acme", **fields: Any) -> Grant:
    starts = datetime.now(timezone.utc) - timedelta(hours=1)
    return Grant(grant_id=grant_id, tenant_id=tenant, kind=kind, holder_id=holder, granted_by="admin",
                 starts_at=starts, name=kind.value, **fields)


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch, memory_records: Dict[str, Any]) -> Iterator[TestClient]:
    monkeypatch.setenv("MOTET_ALLOW_INSECURE_PRINCIPAL_HEADERS", "true")
    from motet.interfaces.http import create_app

    yield TestClient(create_app())


def test_lists_only_the_callers_open_approver_and_reviewer_grants(client: TestClient,
                                                                  memory_records: Dict[str, Any]) -> None:
    grants = memory_records["access_grants"]
    ended = datetime.now(timezone.utc) - timedelta(minutes=5)
    grants.create(_grant("g-approve", GrantKind.APPROVER, project_id="research"))
    grants.create(_grant("g-review", GrantKind.REVIEWER, agent_id="helper"))
    grants.create(_grant("g-ended", GrantKind.APPROVER, ended_at=ended))
    grants.create(_grant("g-case", GrantKind.CASE_ACCESS, case_id="case-1"))
    grants.create(_grant("g-bob", GrantKind.APPROVER, holder="bob"))
    grants.create(_grant("g-other-org", GrantKind.REVIEWER, tenant="globex"))

    response = client.get("/api/v1/identity/grants", headers=ADA)

    assert response.status_code == 200
    body = response.json()
    assert body["tenant_id"] == "acme"
    by_id = {g["grant_id"]: g for g in body["grants"]}
    assert set(by_id) == {"g-approve", "g-review"}
    assert by_id["g-approve"]["kind"] == "approver" and by_id["g-approve"]["project_id"] == "research"
    assert by_id["g-review"]["kind"] == "reviewer" and by_id["g-review"]["agent_id"] == "helper"


def test_none_held_is_an_empty_list(client: TestClient) -> None:
    response = client.get("/api/v1/identity/grants", headers=ADA)
    assert response.status_code == 200
    assert response.json()["grants"] == []


def test_an_unreadable_grant_record_is_503(client: TestClient, monkeypatch: pytest.MonkeyPatch,
                                           memory_records: Dict[str, Any]) -> None:
    def _down(*_a: Any, **_k: Any) -> Any:
        raise ConnectionError("postgres is down")

    monkeypatch.setattr(memory_records["access_grants"], "active_for", _down)
    response = client.get("/api/v1/identity/grants", headers=ADA)
    assert response.status_code == 503
    assert "could not be read" in response.json()["detail"]
