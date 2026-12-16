"""
Motet - Action record API tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-27

Description:
    ``/api/v1/action-record`` over HTTP:

    - admins turn the record on and off (a member 403, a duplicate 409,
      retention out of range 422), and assign and remove reviewers, each
      with its Audit row; under ``off`` a reviewer cannot be assigned;
    - entries list as metadata: the organization's for an admin, a
      reviewer's projects for a reviewer, a member's own otherwise, from
      ``since`` when it is given;
    - opening an entry reads its content for its person (no access row),
      a reviewer (an ``api.action_view`` row on the ``review`` basis), and
      an admin only with a reason; a member with no standing gets 404.

Dependencies:
    - fastapi.testclient; tests.fixtures (memory records, MemoryRedis, KeyService)
    - motet.interfaces.api.v1.action_record; motet.core.oversight.action_record; motet.core.activity

Usage:
    pytest tests/unit/interfaces/api/test_action_record_api.py -q
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any, Dict, Iterator, List, Optional

import pytest
from fastapi.testclient import TestClient

from motet.core.activity import record, store
from motet.core.oversight import action_record
from motet.core.security.encrypted_payload_store import SyncEncryptedPayloadStore
from tests.fixtures.memory_redis import MemoryRedis
from tests.fixtures.sealed_command_store import KeyService

ADA = {"X-Principal-Id": "ada", "X-Tenant-Id": "acme", "X-Project-Id": "default"}
BOB = {**ADA, "X-Principal-Id": "bob"}
RITA = {**ADA, "X-Principal-Id": "rita"}
ADMIN = {**ADA, "X-Principal-Id": "admin", "X-Roles": "tenant-admin"}


@pytest.fixture
def redis(monkeypatch: pytest.MonkeyPatch) -> MemoryRedis:
    client = MemoryRedis()
    sealer = SyncEncryptedPayloadStore(service_name="sealed_record", redis_client=client, encryption_service=KeyService())
    monkeypatch.setattr("motet.core.privacy.sealed_record._store", lambda: sealer)
    for name in ("get_portal_redis_client", "get_sync_redis_client"):
        monkeypatch.setattr(f"motet.core.distributed.redis_manager.{name}", lambda *_a, **_k: client)
    monkeypatch.setattr(record, "_client", lambda: client)
    monkeypatch.setattr(action_record, "_redis", lambda: client)
    action_record.forget_cache()
    return client


@pytest.fixture
def rows(monkeypatch: pytest.MonkeyPatch) -> List[Dict[str, Any]]:
    written: List[Dict[str, Any]] = []
    monkeypatch.setattr("motet.core.audit.events.record_api_action",
                        lambda envelope, strict=False: written.append({**envelope, "strict": strict}))
    return written


@pytest.fixture
def entries(monkeypatch: pytest.MonkeyPatch, redis: MemoryRedis) -> List[Dict[str, Any]]:
    """The activity table, as the ingest would write it from the stream."""
    table: List[Dict[str, Any]] = []

    def _ingest() -> None:
        for entry_id, fields in redis.xrange(record.stream_key("acme")):
            decoded = {k.decode() if isinstance(k, bytes) else k: v.decode() if isinstance(v, bytes) else v
                       for k, v in fields.items()}
            row = store.row_from_activity_event(entry_id, decoded)
            if row and not any(r["entry_id"] == row["entry_id"] for r in table):
                row["sealed"] = json.loads(row["sealed"]) if row["sealed"] else None
                table.append(row)

    def _list(tenant_id: str, *, project_ids: Optional[List[str]] = None, agent_id: Optional[str] = None,
              principal_id: Optional[str] = None, conversation_id: Optional[str] = None,
              before: Optional[str] = None, since: Optional[str] = None, limit: int = 50) -> List[Dict[str, Any]]:
        _ingest()
        return [r for r in reversed(table) if r["level"] == "actions"
                and (not since or str(r["created_at"]) >= since)
                and (project_ids is None or r["project_id"] in project_ids)
                and (not principal_id or r["principal_id"] == principal_id)
                and (not agent_id or r["agent_id"] == agent_id)][:limit]

    def _get(tenant_id: str, entry_id: str) -> Optional[Dict[str, Any]]:
        _ingest()
        return next((r for r in table if r["entry_id"] == entry_id), None)

    monkeypatch.setattr(store, "action_entries", _list)
    monkeypatch.setattr(store, "get_entry", _get)
    return table


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch, memory_records: Dict[str, Any], redis: MemoryRedis) -> Iterator[TestClient]:
    monkeypatch.setenv("MOTET_ALLOW_INSECURE_PRINCIPAL_HEADERS", "true")
    memory_records["tenant"].seed("acme", "research")
    from motet.interfaces.http import create_app

    yield TestClient(create_app())


def _call(principal: str, project: str, secret: str) -> None:
    record.record_action({"command_id": f"cmd-{principal}-{project}", "command_type": "core.tool_execution",
                          "tenant_id": "acme", "project_id": project, "principal_id": principal},
                         SimpleNamespace(data={"tool_name": "mcp.shop.refund", "parameters": {"note": secret}}),
                         {"status": "completed", "result": {"status": "success", "data": {"ok": secret}}},
                         retention_days=90, keep_content=True, status="completed", tool_name="mcp.shop.refund",
                         agent_id="core.default")


def test_admins_turn_it_on_and_assign_reviewers(client: TestClient, rows: List[Dict[str, Any]],
                                                memory_records: Dict[str, Any]) -> None:
    body = {"project_id": "default", "retention_days": 30}
    assert client.post("/api/v1/action-record/scopes", headers=ADA, json=body).status_code == 403
    created = client.post("/api/v1/action-record/scopes", headers=ADMIN, json=body)
    assert created.status_code == 200, created.text
    assert client.post("/api/v1/action-record/scopes", headers=ADMIN, json=body).status_code == 409
    assert client.post("/api/v1/action-record/scopes", headers=ADMIN,
                       json={"retention_days": 400}).status_code == 422
    listed = client.get("/api/v1/action-record/scopes", headers=ADMIN).json()
    assert listed["admin_data_access"] == "with_reason" and [s["retention_days"] for s in listed["scopes"]] == [30]
    assert rows[-1]["command_type"] == "action_record.scope_added"

    reviewer = client.post("/api/v1/action-record/reviewers", headers=ADMIN,
                           json={"principal_id": "rita", "project_id": "default"})
    assert reviewer.status_code == 200 and rows[-1]["command_type"] == "reviewer.assigned"
    assert [r["principal_id"] for r in client.get("/api/v1/action-record/reviewers",
                                                  headers=ADMIN).json()["reviewers"]] == ["rita"]
    removed = client.delete(f"/api/v1/action-record/reviewers/{reviewer.json()['grant_id']}", headers=ADMIN)
    assert removed.status_code == 200 and rows[-1]["command_type"] == "reviewer.removed"
    assert client.delete(f"/api/v1/action-record/scopes/{created.json()['scope_id']}", headers=ADMIN).status_code == 200

    tenant = memory_records["tenant"].get_tenant("acme")
    memory_records["tenant"].update_tenant({**tenant, "admin_data_access": "off"})
    refused = client.post("/api/v1/action-record/reviewers", headers=ADMIN, json={"principal_id": "rita"})
    assert refused.status_code == 403


def test_entries_are_listed_and_opened_through_the_check(client: TestClient, rows: List[Dict[str, Any]],
                                                          entries: List[Dict[str, Any]]) -> None:
    _call("ada", "default", "ada's refund")
    _call("bob", "research", "bob's refund")
    assert client.post("/api/v1/action-record/reviewers", headers=ADMIN,
                       json={"principal_id": "rita", "project_id": "default"}).status_code == 200

    def people(headers: Dict[str, str], **params: Any) -> List[str]:
        got = client.get("/api/v1/action-record/entries", headers=headers, params=params)
        assert got.status_code == 200, got.text
        return sorted(e["principal_id"] for e in got.json()["entries"])

    assert people(ADMIN) == ["ada", "bob"]
    assert people(RITA) == ["ada"]  # her project only
    assert people(BOB) == ["bob"] and people(ADA, mine=True) == ["ada"]
    ada_entry = next(e for e in client.get("/api/v1/action-record/entries", headers=ADMIN).json()["entries"]
                     if e["principal_id"] == "ada")
    assert ada_entry["tool_name"] == "mcp.shop.refund" and ada_entry["target"] == "mcp.shop" and ada_entry["content_kept"]
    url = f"/api/v1/action-record/entries/{ada_entry['entry_id']}/open"

    before = len(rows)
    own = client.post(url, headers=ADA, json={}).json()
    assert own["basis"] == "owner" and own["data"]["parameters"] == {"note": "ada's refund"} and len(rows) == before
    reviewed = client.post(url, headers=RITA, json={}).json()
    assert reviewed["basis"] == "review" and reviewed["outcome"] == {"ok": "ada's refund"}
    assert (rows[-1]["command_type"], rows[-1]["access_basis"], rows[-1]["subject_id"]) == \
        ("api.action_view", "review", "ada")
    assert client.post(url, headers=BOB, json={}).status_code == 404
    assert client.post(url, headers=ADMIN, json={}).status_code == 403  # a reason or a case
    with_reason = client.post(url, headers=ADMIN, json={"reason": "Customer complaint 4411"})
    assert with_reason.status_code == 200 and with_reason.json()["basis"] == "reason"


def test_since_narrows_the_entries_to_a_time_range(client: TestClient, rows: List[Dict[str, Any]],
                                                   entries: List[Dict[str, Any]]) -> None:
    _call("ada", "default", "ada's refund")

    every = client.get("/api/v1/action-record/entries", headers=ADMIN).json()["entries"]
    assert every
    first = min(e["created_at"] for e in every)
    assert client.get("/api/v1/action-record/entries", headers=ADMIN,
                      params={"since": first}).json()["entries"] == every
    assert client.get("/api/v1/action-record/entries", headers=ADMIN,
                      params={"since": "2999-01-01T00:00:00"}).json()["entries"] == []
