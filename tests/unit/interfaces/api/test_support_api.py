"""
Motet - Send to support API tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-25

Description:
    ``/api/v1/support`` over HTTP: a person shares a turn, the turns up to
    it or the whole conversation, with files those turns used (another
    file is refused), the Audit row written first; the queue is for the
    organization's admins, ``mine`` for the person; the first admin to open
    a request holds it (a second gets 409), reads only the shared turns
    (a later turn never) through the check on the support_share basis,
    with an access row that never carries the person's message, also when
    admin data access is off; the share opens
    the shared turns and files and never the whole conversation; a
    withdrawn or closed request is read by nobody; platform staff neither
    list, open nor close an organization's requests.

Dependencies:
    - fastapi.testclient; tests.fixtures (memory catalog, MemoryRedis)
    - motet.interfaces.api.v1.support, motet.core.privacy (support, access)

Usage:
    pytest tests/unit/interfaces/api/test_support_api.py -q
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, Iterator, List

import pytest
from fastapi.testclient import TestClient

from tests.fixtures.memory_redis import MemoryRedis

ADA = {"X-Principal-Id": "ada", "X-Tenant-Id": "acme", "X-Project-Id": "default"}
ADMIN = {"X-Principal-Id": "admin", "X-Tenant-Id": "acme", "X-Project-Id": "default", "X-Roles": "tenant-admin"}
OTHER_ADMIN = {**ADMIN, "X-Principal-Id": "lead"}
STAFF = {"X-Principal-Id": "staff", "X-Tenant-Id": "operator", "X-Roles": "motet-admin"}

HISTORY = [
    {"role": "user", "content": "Summarize my invoices", "created_at": "t1",
     "attachments": [{"artifact_id": "inv-1", "content_type": "application/pdf", "filename": "inv.pdf", "bytes": 1}]},
    {"role": "assistant", "content": "Here is the summary", "created_at": "t1b"},
    {"role": "user", "content": "You left out March", "created_at": "t2"},
    {"role": "assistant", "content": "Sorry, here it is", "created_at": "t2b"},
    {"role": "user", "content": "A later, private question", "created_at": "t3"},
    {"role": "assistant", "content": "A later answer", "created_at": "t3b"},
]


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch, memory_records: Dict[str, Any]) -> Iterator[TestClient]:
    monkeypatch.setenv("MOTET_ALLOW_INSECURE_PRINCIPAL_HEADERS", "true")
    memory_records["tenant"].seed("acme", "default")
    redis = MemoryRedis()
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", lambda *_a, **_k: redis)

    async def _detail(conversation_id: str, **kw: Any) -> Any:
        from motet.interfaces.api.v1.conversations import ConversationHistoryMessage

        assert kw["principal_id"] == "ada"  # always read as its owner
        return SimpleNamespace(history=[ConversationHistoryMessage.model_validate(i) for i in HISTORY])

    monkeypatch.setattr("motet.interfaces.api.v1.conversations._conversation_detail", _detail)
    from motet.interfaces.http import create_app

    yield TestClient(create_app())


@pytest.fixture
def rows(monkeypatch: pytest.MonkeyPatch) -> List[Dict[str, Any]]:
    written: List[Dict[str, Any]] = []
    monkeypatch.setattr("motet.core.audit.events.record_api_action",
                        lambda envelope, strict=False: written.append({**envelope, "strict": strict}))
    return written


def _share(client: TestClient, **body: Any) -> Any:
    return client.post("/api/v1/support/requests", headers=ADA,
                       json={"conversation_id": "c1", "turn_at": "t2", "scope": "upto", **body})


def test_a_person_shares_turns_and_only_files_those_turns_used(client: TestClient, rows: List[Dict[str, Any]]) -> None:
    assert _share(client, file_ids=["someone-elses"]).status_code == 422
    shared = _share(client, file_ids=["inv-1"], message="March is missing")
    assert shared.status_code == 200, shared.text
    body = shared.json()
    assert (body["turn_count"], body["file_count"], body["scope"], body["holder_id"]) == (2, 1, "upto", None)
    (row,) = rows
    assert (row["command_type"], row["subject_id"], row["strict"]) == ("support.shared", "ada", True)
    assert "March" not in row["detail"]  # the message is the person's words, kept on the request only
    assert _share(client, turn_at="nope", scope="turn").status_code == 404


def test_the_queue_is_for_admins_and_mine_for_the_person(client: TestClient, rows: List[Dict[str, Any]]) -> None:
    _share(client)
    assert client.get("/api/v1/support/requests", headers=ADA).status_code == 403
    mine = client.get("/api/v1/support/requests", headers=ADA, params={"mine": True}).json()["requests"]
    queue = client.get("/api/v1/support/requests", headers=ADMIN).json()["requests"]
    assert len(mine) == 1 and mine[0]["yours"] is True and [r["request_id"] for r in queue] == [mine[0]["request_id"]]


def test_the_first_admin_to_open_holds_it_and_reads_only_the_shared_turns(
        client: TestClient, rows: List[Dict[str, Any]], memory_records: Dict[str, Any]) -> None:
    request_id = _share(client, file_ids=["inv-1"], message="March is missing").json()["request_id"]
    row = memory_records["tenant"].get_tenant("acme")
    memory_records["tenant"].update_tenant({**row, "admin_data_access": "off"})  # a share is the person's consent

    opened = client.get(f"/api/v1/support/requests/{request_id}", headers=ADMIN)
    assert opened.status_code == 200, opened.text
    detail = opened.json()
    assert [t[0]["content"] for t in detail["turns"]] == ["Summarize my invoices", "You left out March"]
    assert "A later, private question" not in opened.text and detail["request"]["holder_id"] == "admin"
    assert [r["command_type"] for r in rows] == ["support.shared", "support.claimed", "api.support_read"]
    assert (rows[-1]["access_basis"], rows[-1]["subject_id"], rows[-1]["grant_id"]) == ("support_share", "ada",
                                                                                       request_id)
    assert "March" not in (rows[-1].get("detail") or "")  # the person's message never reaches Audit
    assert client.get(f"/api/v1/support/requests/{request_id}", headers=OTHER_ADMIN).status_code == 409


def test_the_share_opens_its_turns_and_files_never_the_whole_conversation(client: TestClient,
                                                                          rows: List[Dict[str, Any]]) -> None:
    from motet.core.privacy.access import AccessBasis, AccessRefused, Item, ItemKind, Reader, content_access
    from motet.core.privacy.grants import get_grant_record
    from motet.core.tenancy.admin_data_access import AdminDataAccess

    request_id = _share(client, file_ids=["inv-1"]).json()["request_id"]
    client.get(f"/api/v1/support/requests/{request_id}", headers=ADMIN)
    reader = Reader(principal_id="admin", project_id="default", admin=True)
    grants = get_grant_record().active_for("acme", "admin")

    def basis(kind: ItemKind, item_id: str) -> Any:
        return content_access(reader, Item(kind, item_id, "ada", "acme", "default"),
                              setting=AdminDataAccess.OFF, grants=grants).basis

    assert basis(ItemKind.FILE, "inv-1") is AccessBasis.SUPPORT_SHARE
    assert basis(ItemKind.CONVERSATION, "c1@t1") is AccessBasis.SUPPORT_SHARE
    with pytest.raises(AccessRefused):
        basis(ItemKind.CONVERSATION, "c1")  # the whole conversation stays closed
    with pytest.raises(AccessRefused):
        basis(ItemKind.CONVERSATION, "c1@t3")


def test_a_withdrawn_or_closed_request_is_read_by_nobody(client: TestClient, rows: List[Dict[str, Any]]) -> None:
    first = _share(client).json()["request_id"]
    assert client.post(f"/api/v1/support/requests/{first}/withdraw", headers=OTHER_ADMIN).status_code == 404
    assert client.post(f"/api/v1/support/requests/{first}/withdraw", headers=ADA).json()["open"] is False
    assert client.get(f"/api/v1/support/requests/{first}", headers=ADMIN).status_code == 409
    second = _share(client).json()["request_id"]
    assert client.post(f"/api/v1/support/requests/{second}/close", headers=ADA).status_code == 403
    assert client.post(f"/api/v1/support/requests/{second}/close", headers=OTHER_ADMIN).json()["open"] is False
    assert [r["command_type"] for r in rows if r["command_type"] != "support.shared"] == [
        "support.withdrawn", "support.closed"]


def test_the_preview_lists_each_turn_with_the_files_it_used(client: TestClient) -> None:
    turns = client.get("/api/v1/support/preview", headers=ADA, params={"conversation_id": "c1"}).json()["turns"]
    assert [t["turn_at"] for t in turns] == ["t1", "t2", "t3"]
    assert turns[0]["question"] == "Summarize my invoices" and turns[0]["reply"] == "Here is the summary"
    assert turns[0]["files"] == [{"artifact_id": "inv-1", "name": "inv.pdf"}] and turns[1]["files"] == []


def test_platform_staff_neither_list_open_nor_close_a_request(client: TestClient, rows: List[Dict[str, Any]],
                                                             memory_records: Dict[str, Any]) -> None:
    memory_records["tenant"].seed("operator", "default")
    request_id = _share(client).json()["request_id"]
    staff = {**STAFF, "X-Project-Id": "default"}
    assert client.get("/api/v1/support/requests", headers=staff, params={"tenant_id": "acme"}).status_code == 403
    assert client.get(f"/api/v1/support/requests/{request_id}", headers=staff,
                      params={"tenant_id": "acme"}).status_code == 403
    assert client.post(f"/api/v1/support/requests/{request_id}/close", headers=staff,
                       params={"tenant_id": "acme"}).status_code == 403
    assert [r["command_type"] for r in rows] == ["support.shared"]
