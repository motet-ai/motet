"""
Motet - The previews API: the person's previews of their own conversations

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-01

Description:
    ``/api/v1/previews`` on a ``MemoryRedis`` store with the ownership
    check patched (acme-user owns conv-1 only). Covered: the list shows a
    conversation's previews with their urls and never a token hash;
    another person's conversation is a 404; close ends the caller's
    preview; another person's preview, one of another project, and an
    unknown one are 404; an admin gets no standing; open mints a one-time
    link for the owner (only a path from the root is kept) and refuses an
    ended preview and a stack with no relay.

Dependencies:
    - motet.interfaces.api.v1.previews
    - tests.fixtures.memory_redis: MemoryRedis

Usage:
    pytest tests/unit/interfaces/api/test_previews_api.py -q
"""

from __future__ import annotations

from typing import Iterator

import pytest
from fastapi.testclient import TestClient

from motet.core.previews.store import PreviewStore, RelaySettings
from motet.core.types import Principal
from motet.interfaces.api.shared.auth import get_current_principal
from motet.interfaces.http import app
from tests.fixtures.memory_redis import MemoryRedis

ACME_USER = Principal(id="acme-user", roles=["user"], tenant_id="tenant-a", project_id="default")
OTHER_USER = Principal(id="other-user", roles=["user"], tenant_id="tenant-a", project_id="default")
ADMIN = Principal(id="admin-user", roles=["motet-admin", "tenant-admin"], tenant_id="tenant-a", project_id="default")

client = TestClient(app)


@pytest.fixture()
def store(monkeypatch) -> Iterator[PreviewStore]:
    """acme-user owns conv-1; previews on MemoryRedis with the relay announced."""
    from motet.core.conversations import ownership
    from motet.core.previews import store as store_module

    redis = MemoryRedis()
    monkeypatch.setattr(store_module.PreviewStore, "redis", property(lambda self: redis))

    def _authorize(*, project_id, tenant_id, principal_id, conversation_id, bind_if_unclaimed):
        if conversation_id != "conv-1" or principal_id != "acme-user":
            raise ownership.ConversationAccessDenied(conversation_id=conversation_id)

    monkeypatch.setattr(ownership, "authorize_conversation_access_sync", _authorize)
    app.dependency_overrides[get_current_principal] = lambda: ACME_USER
    s = PreviewStore()
    s.announce_relay(RelaySettings(base_url="https://preview.example", dial="tls://motet.example:6395"))
    yield s
    app.dependency_overrides.pop(get_current_principal, None)


def _open(store: PreviewStore, *, owner: str = "acme-user", project: str = "default"):
    record, _token = store.create(tenant_id="tenant-a", project_id=project, conversation_id="conv-1",
                                  owner_id=owner, process="web", port=5173)
    return record


def test_the_list_shows_a_conversations_previews_with_their_urls(store) -> None:
    record = _open(store)
    r = client.get("/api/v1/previews", params={"conversation_id": "conv-1"})
    assert r.status_code == 200, r.text
    [row] = r.json()["previews"]
    assert row["id"] == record.id and row["state"] == "open" and row["port"] == 5173
    assert row["url"] == f"https://p-{record.id}.preview.example/" and "dial_token_hash" not in row
    assert client.get("/api/v1/previews", params={"conversation_id": "conv-2"}).status_code == 404


def test_close_ends_the_callers_preview(store) -> None:
    record = _open(store)
    r = client.post(f"/api/v1/previews/{record.id}/close")
    assert r.status_code == 200, r.text
    assert r.json()["state"] == "ended" and r.json()["ended_reason"] == "closed"
    assert store.get("tenant-a", record.id).ended_reason == "closed"


@pytest.mark.parametrize("who", [OTHER_USER, ADMIN])
def test_another_persons_preview_is_a_404_admins_included(store, who) -> None:
    record = _open(store)
    app.dependency_overrides[get_current_principal] = lambda: who
    assert client.post(f"/api/v1/previews/{record.id}/close").status_code == 404
    assert client.get("/api/v1/previews", params={"conversation_id": "conv-1"}).status_code == 404
    assert store.get("tenant-a", record.id).is_open


def test_a_preview_of_another_project_or_unknown_is_a_404(store) -> None:
    elsewhere = _open(store, project="sales")
    assert client.post(f"/api/v1/previews/{elsewhere.id}/close").status_code == 404
    assert client.post("/api/v1/previews/abcdefghijklmnop/close").status_code == 404


def test_open_mints_a_one_time_link_for_the_owner_and_refuses_an_ended_preview(store) -> None:
    from urllib.parse import parse_qs, urlsplit

    record = _open(store)
    r = client.post(f"/api/v1/previews/{record.id}/open", json={"path": "/app?x=1"})
    assert r.status_code == 200, r.text
    url = urlsplit(r.json()["url"])
    assert url.netloc == f"p-{record.id}.preview.example" and url.path == "/__motet/enter"
    query = parse_qs(url.query)
    assert query["next"] == ["/app?x=1"] and r.json()["expires_in"] == 120
    assert store.spend_ticket(query["t"][0]).principal_id == "acme-user"
    assert parse_qs(urlsplit(client.post(f"/api/v1/previews/{record.id}/open",
                                         json={"path": "//evil.example"}).json()["url"]).query)["next"] == ["/"]
    store.end("tenant-a", record.id, "closed")
    r = client.post(f"/api/v1/previews/{record.id}/open", json={})
    assert r.status_code == 409 and "it was closed" in r.json()["detail"]


def test_open_on_a_stack_with_no_relay_is_a_503(store) -> None:
    record = _open(store)
    store.withdraw_relay()
    assert client.post(f"/api/v1/previews/{record.id}/open", json={}).status_code == 503
