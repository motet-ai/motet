"""
Motet - Admin data access API tests: conversations, search inside a case, deleting a person's data, retention

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-07

Description:
    Slice 2b's routes over HTTP: an admin lists every person's conversations
    without titles (totals under ``off``) and opens, exports or deletes one
    inside a case or with a reason, the read running as its owner after the
    access row; a refusal carries its code (``reason_needed``,
    ``admin_access_off``). A search inside a case writes one access row per
    covered person with the query and returns no passage or title. Deleting
    all of a person's data is recorded first and works under ``off``, and
    redacts their audit ids last (alone too; a failed redaction is said and
    undoes nothing). The retention read lists every kind of record, the
    audit record with the bounds its admin may set.

Dependencies:
    - pytest, fastapi.testclient; motet.interfaces.http.create_app
    - tests.fixtures.memory_redis.MemoryRedis

Usage:
    pytest tests/unit/interfaces/api/test_admin_access_2b_api.py -q
"""

from __future__ import annotations

import json
from typing import Any, Dict, Iterator, List

import pytest
from fastapi.testclient import TestClient

from tests.fixtures.memory_redis import MemoryRedis

MEMBER = {"X-Principal-Id": "grace", "X-Tenant-Id": "acme", "X-Project-Id": "default"}
ADMIN = {"X-Principal-Id": "admin", "X-Tenant-Id": "acme", "X-Project-Id": "default", "X-Roles": "tenant-admin"}


class _PortalLikeRedis(MemoryRedis):
    """The API's portal client serves no scan iterator; neither does this one."""

    def scan_iter(self, *args: Any, **kwargs: Any) -> Any:
        raise AttributeError("PortalRedisClient does not support 'scan_iter'")

    def scan(self, cursor: int = 0, match: str = "*", count: Any = None, **kwargs: Any) -> Any:
        return 0, list(MemoryRedis.scan_iter(self, match=match))


@pytest.fixture
def redis() -> MemoryRedis:
    return _PortalLikeRedis()


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch, memory_records: Dict[str, Any], redis: MemoryRedis) -> Iterator[TestClient]:
    monkeypatch.setenv("MOTET_ALLOW_INSECURE_PRINCIPAL_HEADERS", "true")
    memory_records["tenant"].seed("acme", "default")
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", lambda *_a, **_k: redis)
    monkeypatch.setattr("motet.core.conversations.registry._client", lambda: redis)
    from motet.interfaces.http import create_app

    yield TestClient(create_app())


@pytest.fixture
def rows(monkeypatch: pytest.MonkeyPatch) -> List[Dict[str, Any]]:
    written: List[Dict[str, Any]] = []
    monkeypatch.setattr("motet.core.audit.events.record_api_action",
                        lambda envelope, strict=False: written.append({**envelope, "strict": strict}))
    return written


def _conversation(redis: MemoryRedis, owner: str, cid: str, updated: float, **extra: Any) -> None:
    row = {"id": cid, "created_at": updated - 60, "updated_at": updated, "agent_id": "core.default",
           "surface_id": "demo_chat", "title_sealed": {"_envelope": "sealed"}, **extra}
    redis.hset(f"acme:conv:default:{owner}", cid, json.dumps(row))


def _off(memory_records: Dict[str, Any]) -> None:
    row = memory_records["tenant"].get_tenant("acme")
    memory_records["tenant"].update_tenant({**row, "admin_data_access": "off"})


def test_an_admin_lists_every_conversation_without_its_title(client: TestClient, redis: MemoryRedis,
                                                             memory_records: Dict[str, Any]) -> None:
    _conversation(redis, "ada", "c-1", 200.0)
    _conversation(redis, "grace", "c-2", 300.0)
    _conversation(redis, "grace", "c-3", 100.0, parent_conversation_id="c-2")

    body = client.get("/api/v1/conversations/people", headers=ADMIN).json()
    assert body["mode"] == "conversations" and (body["tenant_id"], body["project_id"]) == ("acme", "default")
    assert [(c["conversation_id"], c["owner_id"]) for c in body["conversations"]] == [
        ("c-2", "grace"), ("c-1", "ada"), ("c-3", "grace")]
    assert not any(c["owned"] for c in body["conversations"])
    assert "title" not in json.dumps(body) and "sealed" not in json.dumps(body)
    assert client.get("/api/v1/conversations/people", headers=MEMBER).status_code == 403

    _off(memory_records)
    totals = client.get("/api/v1/conversations/people", headers=ADMIN).json()
    assert totals["mode"] == "totals" and totals["conversations"] == []
    assert {t["owner_id"]: t["conversations"] for t in totals["totals"]} == {"grace": 2, "ada": 1}


def test_an_admin_opens_exports_and_deletes_a_conversation_inside_the_rule(
        client: TestClient, rows: List[Dict[str, Any]], monkeypatch: pytest.MonkeyPatch,
        memory_records: Dict[str, Any]) -> None:
    import motet.interfaces.api.v1.conversations as conversations

    reads: List[str] = []

    async def _detail(conversation_id: str, *, project_id: str, tenant_id: str, principal_id: str, operation: str,
                      **_page: Any):
        reads.append(principal_id)
        return conversations.ConversationDetailResponse(conversation_id=conversation_id, history=[], counts={})

    cleared: List[str] = []

    async def _clear(conversation_id: str, *, project_id: str, tenant_id: str, principal_id: str, operation: str,
                     delete_files: bool = False):
        cleared.append(principal_id)
        return conversations.ConversationClearResponse(conversation_id=conversation_id, cleared={})

    monkeypatch.setattr(conversations, "_conversation_detail", _detail)
    monkeypatch.setattr(conversations, "_clear_as", _clear)
    monkeypatch.setattr("motet.core.conversations.ownership.get_conversation_owner_sync", lambda *a: "ada")
    monkeypatch.setattr("motet.core.conversations.registry.get_conversation_sync", lambda *a: {"title": "Hello"})

    refused = client.post("/api/v1/conversations/c-1/admin-open", headers=ADMIN, json={})
    assert refused.status_code == 403 and refused.json()["code"] == "reason_needed" and reads == [] and rows == []

    opened = client.post("/api/v1/conversations/c-1/admin-open", headers=ADMIN, json={"reason": "HR ticket 88"})
    assert opened.status_code == 200, opened.text
    body = opened.json()
    assert (body["owner_id"], body["title"], body["basis"]) == ("ada", "Hello", "reason") and reads == ["ada"]
    assert (body["tenant_id"], body["project_id"]) == ("acme", "default")
    assert (rows[-1]["command_type"], rows[-1]["subject_id"], rows[-1]["item_ref"]) == (
        "api.conversation_view", "ada", "conversation:c-1")

    exported = client.post("/api/v1/conversations/c-1/admin-export", headers=ADMIN, json={"reason": "HR ticket 88"})
    assert exported.json()["exported_at"] and rows[-1]["command_type"] == "api.conversation_export"
    deleted = client.post("/api/v1/conversations/c-1/admin-delete", headers=ADMIN, json={"reason": "HR ticket 88"})
    assert deleted.status_code == 200 and cleared == ["ada"] and rows[-1]["command_type"] == "api.conversation_delete"
    assert client.post("/api/v1/conversations/c-1/admin-open", headers=MEMBER, json={"reason": "curious"}).status_code == 403

    _off(memory_records)
    off = client.post("/api/v1/conversations/c-1/admin-open", headers=ADMIN, json={"reason": "HR ticket 88"})
    assert off.status_code == 403 and off.json()["code"] == "admin_access_off"


def test_a_search_inside_a_case_records_each_person_and_returns_no_content(
        client: TestClient, rows: List[Dict[str, Any]], monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.privacy import cases
    from motet.core.tenancy.admin_data_access import AdminDataAccess

    case = cases.open_case(tenant_id="acme", holder_id="admin", name="Departure", reason="HR ticket 88",
                           setting=AdminDataAccess.WITH_REASON, people=["ada", "grace"])
    searched: List[str] = []

    async def _run(command_fn: Any, data: Any, *, project_id: str, tenant_id: str, principal_id: str):
        searched.append(principal_id)
        return {"results": [{"conversation_id": f"c-{principal_id}", "title": "secret title", "date": "2026-10-20",
                             "passages": [{"text": "secret words"}], "score": 0.7}]}

    monkeypatch.setattr("motet.interfaces.api.shared.run_as.run_command_data", _run)
    found = client.post(f"/api/v1/cases/{case.grant_id}/search", headers=ADMIN,
                        json={"query": "the boat", "kind": "conversations"})
    assert found.status_code == 200, found.text
    body = found.json()
    assert searched == ["ada", "grace"] and body["people_searched"] == ["ada", "grace"]
    assert body["project_id"] == "default"
    assert {c["conversation_id"] for c in body["conversations"]} == {"c-ada", "c-grace"}
    assert "secret" not in json.dumps(body)
    access = [r for r in rows if r["command_type"] == "api.conversation_search_admin"]
    assert [r["subject_id"] for r in access] == ["ada", "grace"]
    assert all(r["grant_id"] == case.grant_id and r["detail"] == "search: the boat" for r in access)

    other = {**ADMIN, "X-Principal-Id": "admin-2"}
    assert client.post(f"/api/v1/cases/{case.grant_id}/search", headers=other,
                       json={"query": "x", "kind": "files"}).status_code == 403


def test_deleting_all_of_a_persons_data_is_recorded_first_and_works_under_off(
        client: TestClient, rows: List[Dict[str, Any]], monkeypatch: pytest.MonkeyPatch,
        memory_records: Dict[str, Any]) -> None:
    import motet.interfaces.api.v1.conversations as conversations
    import motet.interfaces.api.v1.memories as memories

    done: List[str] = []
    monkeypatch.setattr("motet.core.artifacts.deletion.delete_principal_artifacts",
                        lambda store, **kw: done.append("files") or (3, 0))
    monkeypatch.setattr("motet.core.artifacts.get_artifact_store", lambda: object())
    monkeypatch.setattr("motet.core.conversations.registry.list_project_conversations_sync",
                        lambda *a, **k: ([{"id": "c-1"}, {"id": "c-2", "parent_conversation_id": "c-1"}], False))

    async def _clear(conversation_id: str, **kw: Any):
        done.append(f"conversation {conversation_id} as {kw['principal_id']}")

    async def _forget(principal: Any, **kw: Any) -> int:
        done.append("facts")
        return 4

    monkeypatch.setattr(conversations, "_clear_as", _clear)
    monkeypatch.setattr(memories, "forget_all_person_facts", _forget)
    monkeypatch.setattr("motet.core.activity.record.forget",
                        lambda tenant_id, **kw: done.append(f"activity of {kw['principal_id']}"))

    def _redact(tenant_id: str, project_id: str, principal_id: str) -> str:
        done.append(f"audit ids of {principal_id} in {tenant_id}/{project_id}")
        return "redacted-0123"

    monkeypatch.setattr("motet.core.audit.events.redact_principal", _redact)

    class _Lockbox:
        """The person has a sign-in for the project and none for the CRM; the wiki's cannot be removed."""

        async def remove(self, entry: str, tenant_id: str, person_id: str, *, project: str) -> bool:
            if entry == "wiki":
                raise ConnectionError("the service did not answer")
            done.append(f"account {entry} of {person_id} in {tenant_id}/{project}")
            return entry == "github"

    monkeypatch.setattr("motet.interfaces.api.v1.lockbox.lockbox_services",
                        lambda tenant_id: {"wiki": {}, "github": {}, "crm": {}})
    monkeypatch.setattr("motet.core.security.lockbox.get_lockbox", lambda: _Lockbox())
    _off(memory_records)

    assert client.post("/api/v1/privacy/people/ada/delete-all", headers=ADMIN, json={"reason": "no"}).status_code == 422
    assert client.post("/api/v1/privacy/people/ada/delete-all", headers=ADMIN, json={
        "reason": "Account closed, ticket 91", "files": False, "conversations": False, "facts": False,
        "accounts": False, "audit": False}).status_code == 422
    deleted = client.post("/api/v1/privacy/people/ada/delete-all", headers=ADMIN,
                          json={"reason": "Account closed, ticket 91"})
    assert deleted.status_code == 200, deleted.text
    assert deleted.json() == {"person_id": "ada", "files_deleted": 3, "files_failed": 0, "conversations_deleted": 1,
                              "conversations_failed": 0, "facts_deleted": 4, "accounts_removed": 1,
                              "accounts_failed": 1, "audit_redacted": True, "redacted_id": "redacted-0123"}
    # The redaction is last, so the rows the deletion wrote (its access row among them) are redacted too.
    assert done == ["files", "conversation c-1 as ada", "activity of ada", "facts",
                    "account crm of ada in acme/default", "account github of ada in acme/default",
                    "audit ids of ada in acme/default"]
    (row,) = rows
    assert (row["command_type"], row["subject_id"], row["access_basis"], row["strict"]) == (
        "api.person_data_deleted", "ada", "reason", True)
    assert row["detail"].endswith("(deleted: files, conversations, facts, accounts, audit)")
    assert client.post("/api/v1/privacy/people/ada/delete-all", headers=MEMBER,
                       json={"reason": "Account closed, ticket 91"}).status_code == 403


def test_a_redaction_alone_is_accepted_and_one_that_fails_is_said_without_undoing_the_rest(
        client: TestClient, rows: List[Dict[str, Any]], monkeypatch: pytest.MonkeyPatch) -> None:
    import motet.interfaces.api.v1.memories as memories

    async def _forget(principal: Any, **kw: Any) -> int:
        return 2

    monkeypatch.setattr(memories, "forget_all_person_facts", _forget)
    calls: List[str] = []

    def _redact(tenant_id: str, project_id: str, principal_id: str) -> str:
        calls.append(principal_id)
        return "redacted-0123"

    monkeypatch.setattr("motet.core.audit.events.redact_principal", _redact)
    only = client.post("/api/v1/privacy/people/ada/delete-all", headers=ADMIN, json={
        "reason": "Asked to be forgotten", "files": False, "conversations": False, "facts": False,
        "accounts": False})
    assert only.status_code == 200, only.text
    assert (only.json()["audit_redacted"], only.json()["facts_deleted"], calls) == (True, 0, ["ada"])

    def _down(*_a: Any) -> str:
        raise ConnectionError("Valkey down")

    monkeypatch.setattr("motet.core.audit.events.redact_principal", _down)
    failed = client.post("/api/v1/privacy/people/ada/delete-all", headers=ADMIN, json={
        "reason": "Asked to be forgotten", "files": False, "conversations": False, "accounts": False})
    assert failed.status_code == 200, failed.text
    assert (failed.json()["facts_deleted"], failed.json()["audit_redacted"], failed.json()["redacted_id"]) == (
        2, False, "")


def test_retention_lists_every_kind_of_record(client: TestClient) -> None:
    body = client.get("/api/v1/privacy/retention", headers=ADMIN).json()
    stores = {i["store"]: i for i in body["items"]}
    assert set(stores) == {"transcript_records", "facts", "files", "chat_files", "workspaces", "own_workspaces",
                           "activity_record", "seat_logs", "audit_record", "cost_history"}
    assert stores["files"]["days"] is None and stores["chat_files"]["days"] is None
    assert "kept until deleted" in stores["chat_files"]["set_by"]
    assert stores["workspaces"]["days"] == 7 and "deleted with the conversation" in stores["workspaces"]["set_by"]
    assert stores["own_workspaces"]["days"] == 90 and "only detaches it" in stores["own_workspaces"]["set_by"]
    assert stores["audit_record"]["days"] and stores["seat_logs"]["days"]
    audit = stores["audit_record"]
    assert (audit["min_days"], audit["max_days"], audit["default_days"], audit["own_days"]) == (30, 730, 365, None)
    assert "organization's admin" in audit["set_by"]
    assert all(stores[s]["max_days"] is None for s in stores if s != "audit_record")
    assert client.get("/api/v1/privacy/retention", headers=MEMBER).status_code == 403


def test_the_cases_refusal_under_off_carries_its_code(client: TestClient, rows: List[Dict[str, Any]],
                                                      memory_records: Dict[str, Any]) -> None:
    _off(memory_records)
    refused = client.post("/api/v1/cases", headers=ADMIN, json={"name": "x", "reason": "because", "people": ["ada"]})
    assert refused.status_code == 403 and refused.json()["code"] == "admin_access_off"


def _content_world(monkeypatch: pytest.MonkeyPatch) -> List[tuple]:
    read: List[tuple] = []
    monkeypatch.setattr("motet.core.observability.seat_logs.command_owners",
                        lambda tenant_id, ids: {"cmd-ada": ("ada", "default"), "cmd-admin": ("admin", "default")})
    monkeypatch.setattr("motet.core.activity.content.command_content", lambda tenant_id, project_id, command_id: (
        read.append((tenant_id, project_id, command_id)),
        {"source": "working_state", "data": {"q": "ada's question"}, "result": {"a": 1}, "read_errors": {}})[1])
    return read


def test_show_inputs_and_result_opens_for_the_owner_and_for_others_only_with_a_case_or_reason(
        client: TestClient, rows: List[Dict[str, Any]], monkeypatch: pytest.MonkeyPatch,
        memory_records: Dict[str, Any]) -> None:
    read = _content_world(monkeypatch)

    own = client.get("/api/v1/audit/commands/cmd-admin/content", headers=ADMIN)
    assert own.status_code == 200 and own.json()["access_basis"] == "owner" and rows == []
    refused = client.get("/api/v1/audit/commands/cmd-ada/content", headers=ADMIN)
    assert refused.status_code == 403 and refused.json()["code"] == "reason_needed" and len(read) == 1
    allowed = client.get("/api/v1/audit/commands/cmd-ada/content", headers=ADMIN,
                         params={"reason": "Support ticket 91, a failed lookup"})
    assert allowed.status_code == 200 and allowed.json()["data"] == {"q": "ada's question"}
    (row,) = rows
    assert (row["command_type"], row["subject_id"], row["access_basis"], row["item_ref"]) == (
        "api.command_content_read", "ada", "reason", "command:cmd-ada")
    assert client.get("/api/v1/audit/commands/cmd-ada/content", headers=MEMBER).status_code == 404
    assert client.get("/api/v1/audit/commands/nope/content", headers=ADMIN).status_code == 404
    _off(memory_records)
    off = client.get("/api/v1/audit/commands/cmd-ada/content", headers=ADMIN,
                     params={"reason": "Support ticket 91, a failed lookup"})
    assert off.status_code == 403 and off.json()["code"] == "admin_access_off"


def test_a_diagnostics_part_opens_under_off_renews_and_ends_through_the_cases_api(
        client: TestClient, rows: List[Dict[str, Any]], memory_records: Dict[str, Any], redis: MemoryRedis) -> None:
    _off(memory_records)
    opened = client.post("/api/v1/cases", headers=ADMIN, json={
        "name": "Slow turns", "reason": "Support ticket 92, slow turns", "project_id": "default",
        "access": False, "diagnostics_hours": 24})
    assert opened.status_code == 200, opened.text
    case = opened.json()
    assert case["access"] is False and case["open"] is False and case["diagnostics"]["open"] is True
    assert redis.hget("acme:tenant:diagnostics", "project:default")
    renewed = client.post(f"/api/v1/cases/{case['case_id']}/diagnostics", headers=ADMIN, json={"hours": 72})
    assert renewed.status_code == 200 and renewed.json()["diagnostics"]["open"] is True
    ended = client.post(f"/api/v1/cases/{case['case_id']}/diagnostics/end", headers=ADMIN)
    assert ended.status_code == 200 and ended.json()["diagnostics"]["open"] is False
    assert redis.hgetall("acme:tenant:diagnostics") == {}
    assert [r["command_type"] for r in rows] == [
        "case.diagnostics_opened", "case.diagnostics_renewed", "case.diagnostics_ended"]
    assert client.post("/api/v1/cases", headers=ADMIN, json={
        "name": "Departure", "reason": "HR ticket 88, hand-over", "people": ["ada"]}).status_code == 403
