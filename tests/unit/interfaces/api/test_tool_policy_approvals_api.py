"""
Motet - Tool policy and approvals API tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-25

Description:
    ``/api/v1/tool-policy`` and ``/api/v1/approvals`` over HTTP:

    - admins add, list and remove rules (a duplicate is 409, a bad pattern
      422, a member 403) and members read what applies in their project,
      in the tool policy notice and in the privacy notice;
    - a waiting request is listed for the organization's admins and its
      person; its person reads their own calls; an admin decides while the
      project has no approvers, reading the calls through the check (an
      access row on the approval basis, also under ``off``); a member who
      is not an approver gets 404; platform staff never read it;
    - approve resumes the turn (409 for a second decision), reject carries
      the note, and approvers are assigned and removed with Audit rows;
    - metrics count the decisions.

Dependencies:
    - fastapi.testclient; tests.fixtures (memory records, MemoryRedis, KeyService)
    - motet.interfaces.api.v1 (tool_policy, approvals); motet.core.oversight

Usage:
    pytest tests/unit/interfaces/api/test_tool_policy_approvals_api.py -q
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, Iterator, List

import pytest
from fastapi.testclient import TestClient

from motet.core.oversight import approvals, tool_policy
from motet.core.security.encrypted_payload_store import SyncEncryptedPayloadStore
from tests.fixtures.memory_redis import MemoryRedis
from tests.fixtures.sealed_command_store import KeyService

ADA = {"X-Principal-Id": "ada", "X-Tenant-Id": "acme", "X-Project-Id": "default"}
BOB = {**ADA, "X-Principal-Id": "bob"}
ADMIN = {**ADA, "X-Principal-Id": "admin", "X-Roles": "tenant-admin"}
STAFF = {"X-Principal-Id": "staff", "X-Tenant-Id": "operator", "X-Project-Id": "default", "X-Roles": "motet-admin"}


@pytest.fixture
def redis(monkeypatch: pytest.MonkeyPatch) -> MemoryRedis:
    client = MemoryRedis()
    sealer = SyncEncryptedPayloadStore(service_name="sealed_record", redis_client=client, encryption_service=KeyService())
    monkeypatch.setattr("motet.core.privacy.sealed_record._store", lambda: sealer)
    for name in ("get_portal_redis_client", "get_sync_redis_client"):
        monkeypatch.setattr(f"motet.core.distributed.redis_manager.{name}", lambda *_a, **_k: client)
    monkeypatch.setattr(tool_policy, "_redis", lambda: client)
    tool_policy.forget_cache()
    return client


@pytest.fixture
def started(monkeypatch: pytest.MonkeyPatch) -> List[Any]:
    out: List[Any] = []
    monkeypatch.setattr(approvals, "_start", out.append)
    return out


@pytest.fixture
def rows(monkeypatch: pytest.MonkeyPatch) -> List[Dict[str, Any]]:
    written: List[Dict[str, Any]] = []
    monkeypatch.setattr("motet.core.audit.events.record_api_action",
                        lambda envelope, strict=False: written.append({**envelope, "strict": strict}))
    return written


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch, memory_records: Dict[str, Any], redis: MemoryRedis) -> Iterator[TestClient]:
    monkeypatch.setenv("MOTET_ALLOW_INSECURE_PRINCIPAL_HEADERS", "true")
    memory_records["tenant"].seed("acme", "default")
    memory_records["tenant"].seed("operator", "default")
    from motet.interfaces.http import create_app

    yield TestClient(create_app())


def _waiting(redis: MemoryRedis) -> str:
    motet = SimpleNamespace(tenant_id="acme", principal_id="ada", project_id="default", conversation_id="c1",
                            task_id="t1")
    calls = [{"tool_call_id": "call_1", "tool_name": "mcp.github.create_issue", "parameters": {"title": "Broken"}}]
    approval = approvals.request_approval(motet, checkpoint_id="cp1", calls=calls, gated_ids={"call_1"},
                                          agent_id="core.default")
    entry = redis.xrange(approvals.stream_key("acme"))[0]
    fields = {k.decode() if isinstance(k, bytes) else k: v.decode() if isinstance(v, bytes) else v
              for k, v in entry[1].items()}
    approvals.write_requests(None, [approvals.row_from_request_event(entry[0], fields)])
    return approval.approval_id


def test_admins_manage_rules_and_members_read_the_notice(client: TestClient, rows: List[Dict[str, Any]]) -> None:
    body = {"tool": "mcp.github.*", "effect": "approve", "project_id": "default", "note": "Writes to GitHub"}
    assert client.post("/api/v1/tool-policy/rules", headers=ADA, json=body).status_code == 403
    created = client.post("/api/v1/tool-policy/rules", headers=ADMIN, json=body)
    assert created.status_code == 200, created.text
    assert client.post("/api/v1/tool-policy/rules", headers=ADMIN, json=body).status_code == 409
    assert client.post("/api/v1/tool-policy/rules", headers=ADMIN,
                       json={"tool": "core.tool_call", "effect": "deny"}).status_code == 422
    listed = client.get("/api/v1/tool-policy/rules", headers=ADMIN).json()["rules"]
    assert [(r["tool"], r["effect"], r["project_id"]) for r in listed] == [("mcp.github.*", "approve", "default")]
    notice = client.get("/api/v1/tool-policy/notice", headers=ADA).json()
    assert notice["approval_tools"] == ["mcp.github.*"] and notice["approvers"] == "your organization's admins"
    assert notice["denied_text"] is None
    client.post("/api/v1/tool-policy/rules", headers=ADMIN, json={"tool": "core.web_search", "effect": "deny"})
    privacy = client.get("/api/v1/privacy/notice", headers=ADA).json()
    assert "turned some tools off" in privacy["oversight_text"] and "need approval" in privacy["oversight_text"]
    labels = {t["key"]: t["label"] for t in privacy["tags"]}
    assert labels["tools_off"] == "Some tools off" and labels["approval"] == "Some tools need approval"
    rows.clear()
    assert client.delete(f"/api/v1/tool-policy/rules/{created.json()['rule_id']}", headers=ADMIN).status_code == 200
    assert [r["command_type"] for r in rows] == ["tool_policy.rule_removed"]


def test_a_request_is_read_by_its_person_and_its_approvers_only(client: TestClient, redis: MemoryRedis,
                                                                rows: List[Dict[str, Any]],
                                                                memory_records: Dict[str, Any]) -> None:
    approval_id = _waiting(redis)
    tenant = memory_records["tenant"].get_tenant("acme")
    memory_records["tenant"].update_tenant({**tenant, "admin_data_access": "off"})  # approvals work under off

    mine = client.get("/api/v1/approvals", headers=ADA, params={"mine": True}).json()["approvals"]
    assert [a["approval_id"] for a in mine] == [approval_id] and mine[0]["yours"] and not mine[0]["can_decide"]
    own = client.get(f"/api/v1/approvals/{approval_id}", headers=ADA).json()
    assert own["calls"][0]["parameters"] == {"title": "Broken"}
    assert client.get(f"/api/v1/approvals/{approval_id}", headers=BOB).status_code == 404
    assert client.get("/api/v1/approvals", headers=BOB).json()["approvals"] == []
    assert client.get(f"/api/v1/approvals/{approval_id}", headers=STAFF).status_code == 404

    rows.clear()
    queue = client.get("/api/v1/approvals", headers=ADMIN).json()["approvals"]
    assert queue[0]["can_decide"] and queue[0]["tool_names"] == ["mcp.github.create_issue"]
    opened = client.get(f"/api/v1/approvals/{approval_id}", headers=ADMIN)
    assert opened.status_code == 200, opened.text
    assert opened.json()["calls"][0]["gated"] is True
    (row,) = rows
    assert (row["command_type"], row["access_basis"], row["subject_id"], row["item_ref"]) == (
        "api.approval_view", "approval", "ada", f"action:{approval_id}")


def test_deciding_resumes_the_turn_once(client: TestClient, redis: MemoryRedis, rows: List[Dict[str, Any]],
                                        started: List[Any]) -> None:
    approval_id = _waiting(redis)
    assert client.post(f"/api/v1/approvals/{approval_id}/approve", headers=BOB, json={}).status_code == 403
    approved = client.post(f"/api/v1/approvals/{approval_id}/approve", headers=ADMIN,
                           json={"edits": {"call_1": {"title": "Broken login"}}, "note": "Fixed the title"})
    assert approved.status_code == 200, approved.text
    assert approved.json()["status"] == "approved" and approved.json()["edited"] is True
    assert started[0].data.parameter_overrides == {"call_1": {"title": "Broken login"}}
    assert client.post(f"/api/v1/approvals/{approval_id}/reject", headers=ADMIN, json={}).status_code == 409
    metrics = client.get("/api/v1/approvals/metrics", headers=ADMIN).json()
    assert (metrics["approved"], metrics["approval_rate"]) == (1, 1.0)
    assert client.get("/api/v1/approvals/metrics", headers=ADA).status_code == 403


def test_approvers_take_over_from_admins(client: TestClient, redis: MemoryRedis, rows: List[Dict[str, Any]],
                                         started: List[Any]) -> None:
    approval_id = _waiting(redis)
    assigned = client.post("/api/v1/approvals/approvers", headers=ADMIN,
                           json={"principal_id": "ada", "project_id": "default"})
    assert assigned.status_code == 200, assigned.text
    assert rows[-1]["command_type"] == "approver.assigned"
    assert [a["principal_id"] for a in client.get("/api/v1/approvals/approvers", headers=ADMIN).json()["approvers"]] == ["ada"]
    assert client.post(f"/api/v1/approvals/{approval_id}/reject", headers=ADMIN, json={}).status_code == 403
    rejected = client.post(f"/api/v1/approvals/{approval_id}/reject", headers=ADA, json={"note": "Not now"})
    assert rejected.status_code == 200, rejected.text  # an approver decides their own turn's call
    assert "Not now" in started[0].data.observations[0]["content"]
    assert client.delete(f"/api/v1/approvals/approvers/{assigned.json()['grant_id']}", headers=ADMIN).status_code == 200
    assert rows[-1]["command_type"] == "approver.removed"


def test_a_command_rule_and_the_persons_own_decision_on_their_device(client: TestClient, redis: MemoryRedis,
                                                                    started: List[Any]) -> None:
    command_rule = {"tool": "core.device_shell", "command": "git push *", "effect": "ask"}
    created = client.post("/api/v1/tool-policy/rules", headers=ADMIN, json=command_rule)
    assert created.status_code == 200, created.text
    assert created.json()["command"] == "git push *" and created.json()["effect"] == "ask"
    assert client.post("/api/v1/tool-policy/rules", headers=ADMIN,
                       json={"tool": "mcp.github.*", "command": "x", "effect": "deny"}).status_code == 422
    assert client.post("/api/v1/tool-policy/rules", headers=ADMIN,
                       json={"tool": "core.device_shell", "effect": "ask"}).status_code == 422
    assert client.get("/api/v1/tool-policy/notice", headers=ADA).json()["denied_tools"] == []  # a command, not a tool

    motet = SimpleNamespace(tenant_id="acme", principal_id="ada", project_id="default", conversation_id="c1",
                            task_id="t1")
    calls = [{"tool_call_id": "call_1", "tool_name": "core.device_shell", "parameters": {"command": "git push"}}]
    note = {"device_id": "dev_1", "escalate": False, "reason": "", "asks": ["a rule asks"], "suggested_patterns": []}
    approval = approvals.request_approval(motet, checkpoint_id="cp1", calls=calls, gated_ids={"call_1"},
                                          agent_id="core.default", deciders=approvals.Deciders.PERSON,
                                          notes={"call_1": note})
    entry = redis.xrange(approvals.stream_key("acme"))[0]
    fields = {k.decode() if isinstance(k, bytes) else k: v.decode() if isinstance(v, bytes) else v
              for k, v in entry[1].items()}
    approvals.write_requests(None, [approvals.row_from_request_event(entry[0], fields)])

    mine = client.get("/api/v1/approvals", headers=ADA, params={"mine": True}).json()["approvals"]
    assert mine[0]["can_decide"] and mine[0]["awaits_person"] and mine[0]["deciders"] == "person"
    assert approval.approval_id in approvals.get_approval_record().seen_at  # the person's client showed it
    own = client.get(f"/api/v1/approvals/{approval.approval_id}", headers=ADA).json()
    assert own["calls"][0]["shell"]["asks"] == ["a rule asks"]
    assert client.post(f"/api/v1/approvals/{approval.approval_id}/approve", headers=ADMIN, json={}).status_code == 403
    assert client.post(f"/api/v1/approvals/{approval.approval_id}/approve", headers=ADA,
                       json={"remember": True}).status_code == 422  # nothing to always allow here
    approved = client.post(f"/api/v1/approvals/{approval.approval_id}/approve", headers=ADA, json={})
    assert approved.status_code == 200 and approved.json()["status"] == "approved" and len(started) == 1
