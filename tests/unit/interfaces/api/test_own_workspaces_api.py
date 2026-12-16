"""
Motet - A person's own workspaces API Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-02

Description:
    The person's own workspaces under /api/v1/workspaces/own: the owner
    makes one (refused with the cause while the organization's workspaces
    use all of its storage), lists, reads, changes and deletes it; another
    person, an admin included, neither sees nor reaches it (404 on read,
    change, reset, delete and attach). Attaching needs the conversation
    and the workspace both to be the caller's; the conversation's list
    names the attachment; a delete detaches it everywhere and discards the
    seat as its owner, and a discard that fails still deletes the record.
    The tenant admin sets the organization's most days kept unused.

Dependencies:
    - motet.interfaces.http.app: the full application, driven by TestClient
    - motet.core.distributed.seats.own_workspaces: the records, on a MemoryRedis
    - motet.core.distributed.seats.registry: SeatRegistry over MemorySeatStore

Usage:
    pytest tests/unit/interfaces/api/test_own_workspaces_api.py -q

Notes:
    - ``own_conversation`` is replaced by a check against CONVERSATIONS;
      the reset the delete takes is replaced by a recorder.
"""

from __future__ import annotations

from typing import Any, Dict, Iterator, List
from unittest.mock import patch

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from motet.core.distributed.seats import own_workspaces as own
from motet.core.distributed.seats import workspace_usage
from motet.core.distributed.seats.registry import MemorySeatStore, SeatRegistry, set_seat_registry
from motet.core.previews.store import PreviewStore
from motet.core.types import Principal
from motet.interfaces.api.shared.auth import get_authenticated_principal
from motet.interfaces.http import app
from tests.fixtures.memory_redis import MemoryRedis

ALICE = Principal(id="alice", roles=["user"], tenant_id="acme")
BOB = Principal(id="bob", roles=["user"], tenant_id="acme")
ADMIN = Principal(id="admin", roles=["tenant-admin"], tenant_id="acme")
CONVERSATIONS = {"c-alice": "alice", "c-bob": "bob"}

client = TestClient(app)


class _NameStore:
    def seal_json(self, *, key: str, payload: Any, isolation: Any, context: str) -> Dict[str, str]:
        return {"_envelope": f"sealed:{payload}"}

    def decrypt_json(self, *, key: str, data: Dict[str, Any], isolation: Any, context: str) -> Any:
        return data["_envelope"].split(":", 1)[1]


@pytest.fixture(autouse=True)
def stores(monkeypatch: pytest.MonkeyPatch) -> Iterator[List[Dict[str, Any]]]:
    redis = MemoryRedis()
    monkeypatch.setattr(own, "_client", lambda: redis)
    monkeypatch.setattr(own, "_name_store", lambda: _NameStore())
    monkeypatch.setattr(workspace_usage, "_client", lambda: redis)
    monkeypatch.setattr(PreviewStore, "redis", property(lambda self: redis))
    monkeypatch.setattr("motet.core.tenancy.tenant_domains.get_tenant_domain", lambda _tid: None)

    async def _own_conversation(principal: Principal, conversation_id: str):
        if CONVERSATIONS.get(conversation_id) != principal.id:
            raise HTTPException(status_code=404, detail="not yours")
        return "default", "acme", principal.id

    monkeypatch.setattr("motet.interfaces.api.v1.workspaces.own_conversation", _own_conversation)
    resets: List[Dict[str, Any]] = []
    monkeypatch.setattr("motet.core.execution.workspace_seat_client.reset_workspace",
                        lambda **kw: resets.append(kw))
    set_seat_registry(SeatRegistry(MemorySeatStore()))
    yield resets
    set_seat_registry(None)
    app.dependency_overrides.pop(get_authenticated_principal, None)


def _as(principal: Principal) -> None:
    app.dependency_overrides[get_authenticated_principal] = lambda: principal


def _create(**body: Any) -> Dict[str, Any]:
    response = client.post("/api/v1/workspaces/own", json={"name": "my-app", **body})
    assert response.status_code == 201, response.text
    return response.json()


def test_the_owner_makes_lists_reads_and_changes_one() -> None:
    _as(ALICE)
    made = _create(size_class="large", retire_after_days=30)
    assert made["name"] == "my-app" and made["size_class"] == "large" and made["state"] == "none"
    assert made["retires_at"] == pytest.approx(made["last_used_at"] + 30 * 86400)
    listed = client.get("/api/v1/workspaces/own").json()
    assert [w["id"] for w in listed["workspaces"]] == [made["id"]]
    assert listed["retire_after_days_default"] == 90 and listed["retire_after_days_max"] == 365
    assert set(listed["sizes"]) == {"small", "medium", "large"}
    assert client.get(f"/api/v1/workspaces/own/{made['id']}").json()["id"] == made["id"]
    changed = client.patch(f"/api/v1/workspaces/own/{made['id']}", json={"retire_after_days": 7, "default": True})
    assert changed.status_code == 200 and changed.json()["retire_after_days"] == 7 and changed.json()["default"]
    assert client.patch(f"/api/v1/workspaces/own/{made['id']}", json={"retire_after_days": 400}).status_code == 400


def test_another_person_and_an_admin_neither_see_nor_reach_it(stores) -> None:
    _as(ALICE)
    made = _create()
    for other in (BOB, ADMIN):
        _as(other)
        assert client.get("/api/v1/workspaces/own").json()["workspaces"] == []
        assert client.get(f"/api/v1/workspaces/own/{made['id']}").status_code == 404
        assert client.patch(f"/api/v1/workspaces/own/{made['id']}", json={"name": "x"}).status_code == 404
        assert client.post(f"/api/v1/workspaces/own/{made['id']}/reset").status_code == 404
        assert client.delete(f"/api/v1/workspaces/own/{made['id']}").status_code == 404
    _as(BOB)
    attach = client.put("/api/v1/workspaces/conversations/c-bob/attachment", json={"workspace_id": made["id"]})
    assert attach.status_code == 404 and own.attached_id("acme", "c-bob") == ""
    assert stores == [] and own.get("acme", made["id"]) is not None


def test_attaching_needs_the_conversation_and_the_workspace_both_the_callers() -> None:
    _as(ALICE)
    made = _create()
    assert client.put("/api/v1/workspaces/conversations/c-bob/attachment",
                      json={"workspace_id": made["id"]}).status_code == 404
    attached = client.put("/api/v1/workspaces/conversations/c-alice/attachment", json={"workspace_id": made["id"]})
    assert attached.status_code == 200 and attached.json()["workspace_id"] == made["id"]
    listed = client.get("/api/v1/workspaces/conversations/c-alice").json()
    assert listed["attached_workspace_id"] == made["id"]
    assert client.get(f"/api/v1/workspaces/own/{made['id']}").json()["conversations"] == ["c-alice"]
    detached = client.delete("/api/v1/workspaces/conversations/c-alice/attachment")
    assert detached.status_code == 200 and own.attached_id("acme", "c-alice") == ""


def test_a_delete_detaches_it_everywhere_and_discards_its_seat_as_its_owner(stores) -> None:
    _as(ALICE)
    made = _create()
    client.put("/api/v1/workspaces/conversations/c-alice/attachment", json={"workspace_id": made["id"]})
    deleted = client.delete(f"/api/v1/workspaces/own/{made['id']}")
    assert deleted.status_code == 200
    assert deleted.json() == {"id": made["id"], "detached": ["c-alice"], "discarded": True}
    assert stores == [{"tenant_id": "acme", "conversation_id": "", "workspace_id": made["id"],
                       "identity": {"project_id": "default", "principal_id": "alice"},
                       "preview_conversations": ["c-alice"]}]
    assert own.get("acme", made["id"]) is None and own.attached_id("acme", "c-alice") == ""


def test_a_delete_whose_discard_fails_still_deletes_the_record(monkeypatch: pytest.MonkeyPatch) -> None:
    _as(ALICE)
    made = _create()

    def _fail(**_kw: Any) -> None:
        raise RuntimeError("the platform could not be reached")

    monkeypatch.setattr("motet.core.execution.workspace_seat_client.reset_workspace", _fail)
    deleted = client.delete(f"/api/v1/workspaces/own/{made['id']}")
    assert deleted.status_code == 200 and deleted.json()["discarded"] is False
    assert own.get("acme", made["id"]) is None  # the idle pass discards a seat with no record


def test_a_new_workspace_is_refused_with_the_cause_while_storage_is_full() -> None:
    _as(ALICE)
    with patch("motet.core.distributed.seats.workspace_usage.kept_used_bytes", return_value=21 << 30):
        refused = client.post("/api/v1/workspaces/own", json={"name": "big"})
    assert refused.status_code == 409 and "hold 21.00 GiB of its 20.00 GiB" in refused.json()["detail"]
    assert own.list_owned("acme", project_id="default", owner_id="alice") == []
