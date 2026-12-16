"""
Motet - Machine checks API tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-26

Description:
    ``/api/v1/checks`` over HTTP:

    - admins read each check's organization-wide mode (defaults until set),
      set a check per scope (Audit row first; a member 403, an unknown mode
      422) and remove a setting;
    - flags list as metadata: the organization's for an admin, a reviewer's
      projects for a reviewer, a member's own otherwise.

Dependencies:
    - fastapi.testclient; tests.fixtures (memory records, MemoryRedis)
    - motet.interfaces.api.v1.checks; motet.core.oversight.checks

Usage:
    pytest tests/unit/interfaces/api/test_checks_api.py -q
"""

from __future__ import annotations

from typing import Any, Dict, Iterator, List, Optional

import pytest
from fastapi.testclient import TestClient

from motet.core.oversight import action_record
from tests.fixtures.memory_redis import MemoryRedis

ADA = {"X-Principal-Id": "ada", "X-Tenant-Id": "acme", "X-Project-Id": "default"}
BOB = {**ADA, "X-Principal-Id": "bob"}
RITA = {**ADA, "X-Principal-Id": "rita"}
ADMIN = {**ADA, "X-Principal-Id": "admin", "X-Roles": "tenant-admin"}


@pytest.fixture
def rows(monkeypatch: pytest.MonkeyPatch) -> List[Dict[str, Any]]:
    written: List[Dict[str, Any]] = []
    monkeypatch.setattr("motet.core.audit.events.record_api_action",
                        lambda envelope, strict=False: written.append({**envelope, "strict": strict}))
    return written


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch, memory_records: Dict[str, Any]) -> Iterator[TestClient]:
    redis = MemoryRedis()
    for name in ("get_portal_redis_client", "get_sync_redis_client"):
        monkeypatch.setattr(f"motet.core.distributed.redis_manager.{name}", lambda *_a, **_k: redis)
    monkeypatch.setattr(action_record, "_redis", lambda: redis)
    action_record.forget_cache()
    monkeypatch.setenv("MOTET_ALLOW_INSECURE_PRINCIPAL_HEADERS", "true")
    memory_records["tenant"].seed("acme", "research")
    from motet.interfaces.http import create_app

    yield TestClient(create_app())


def test_admins_set_and_remove_check_settings(client: TestClient, rows: List[Dict[str, Any]]) -> None:
    listed = client.get("/api/v1/checks/settings", headers=ADMIN).json()
    assert {c["check"]: c["mode"] for c in listed["checks"]} == \
        {"secrets": "flag", "personal_data": "flag", "tool_injection": "off"}
    body = {"check": "secrets", "mode": "block"}
    assert client.put("/api/v1/checks/settings", headers=ADA, json=body).status_code == 403
    assert client.put("/api/v1/checks/settings", headers=ADMIN, json={**body, "mode": "loud"}).status_code == 422
    set_ = client.put("/api/v1/checks/settings", headers=ADMIN, json=body)
    assert set_.status_code == 200 and rows[-1]["command_type"] == "checks.setting_set"
    again = client.put("/api/v1/checks/settings", headers=ADMIN, json={**body, "mode": "flag"})
    listed = client.get("/api/v1/checks/settings", headers=ADMIN).json()
    assert [(s["check"], s["mode"]) for s in listed["settings"]] == [("secrets", "flag")]  # one per check and scope
    removed = client.delete(f"/api/v1/checks/settings/{again.json()['setting_id']}", headers=ADMIN)
    assert removed.status_code == 200 and rows[-1]["command_type"] == "checks.setting_removed"
    assert client.delete("/api/v1/checks/settings/nope", headers=ADMIN).status_code == 404


def test_flags_are_listed_by_standing(client: TestClient, rows: List[Dict[str, Any]],
                                      monkeypatch: pytest.MonkeyPatch, memory_records: Dict[str, Any]) -> None:
    from datetime import datetime, timezone

    from motet.core.privacy.grants import Grant, GrantKind

    table = [
        {"outcome_id": "o1", "check_name": "secrets", "verdict": "flag", "categories": ["aws_access_key"],
         "location": "tool_arguments", "tool_name": "mcp.x.y", "principal_id": "ada", "project_id": "default",
         "agent_id": "core.default", "conversation_id": "c1", "task_id": "t1", "created_at": "2026-10-26T01:00:00Z"},
        {"outcome_id": "o2", "check_name": "tool_injection", "verdict": "block", "categories": ["data_exfiltration"],
         "location": "tool_result", "tool_name": "mcp.web.fetch", "principal_id": "bob", "project_id": "research",
         "agent_id": "core.default", "conversation_id": "c2", "task_id": "t2", "created_at": "2026-10-26T00:00:00Z"},
    ]

    def _list(tenant_id: str, *, project_ids: Optional[List[str]] = None, principal_id: Optional[str] = None,
              **_k: Any) -> List[Dict[str, Any]]:
        return [r for r in table if (project_ids is None or r["project_id"] in project_ids)
                and (not principal_id or r["principal_id"] == principal_id)]

    monkeypatch.setattr("motet.interfaces.api.v1.checks.list_outcomes", _list)
    memory_records["access_grants"].create(Grant(grant_id="g-r", tenant_id="acme", kind=GrantKind.REVIEWER,
                                                 holder_id="rita", granted_by="admin",
                                                 starts_at=datetime.now(timezone.utc), project_id="default"))

    def ids(headers: Dict[str, str]) -> List[str]:
        got = client.get("/api/v1/checks/flags", headers=headers)
        assert got.status_code == 200, got.text
        return [f["outcome_id"] for f in got.json()["flags"]]

    assert ids(ADMIN) == ["o1", "o2"]
    assert ids(RITA) == ["o1"]
    assert ids(BOB) == ["o2"] and ids(ADA) == ["o1"]
