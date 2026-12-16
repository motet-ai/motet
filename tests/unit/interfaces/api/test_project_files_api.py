"""
Motet - Project files API tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-29

Description:
    ``POST /api/v1/artifacts/{id}/share`` shares a file with the caller's
    project under its ``file_sharing`` setting: the owner when members may,
    an owner who is a tenant admin when only admins may, nobody when off;
    the owner or an admin may stop sharing. ``GET /api/v1/artifacts/files``
    lists the caller's files and the project's shared files with what the
    caller may do with each, and under ``from_chats`` the files the caller's
    own chats produced (screenshots, generated images), never a stored
    tool-call result or another person's. A file from a chat is shared like
    an upload: it stays in its owner's ``from_chats`` with its share state
    and is a colleague's project file; a stored tool-call result cannot be
    shared (422). Sharing records the sharer's name in the mark; sharing a
    text file a tool wrote starts its index run (as the owner). ``DELETE /api/v1/artifacts/from-chats`` deletes the caller's
    chat files only.

Dependencies:
    - fastapi.testclient: the artifacts router in process
    - tests.fixtures.memory_redis.MemoryRedis and the real Redis artifact store

Usage:
    pytest tests/unit/interfaces/api/test_project_files_api.py -q

Notes:
    - The principal, the catalog setting, the chunk index and the audit row are replaced.
"""

from __future__ import annotations

from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest
from fastapi.testclient import TestClient

from motet.core.artifacts.types import ArtifactKind
from motet.core.tenancy.project_sharing import ProjectSharing
from motet.core.types import Principal
from motet.interfaces.api.shared.auth import get_current_principal
from motet.interfaces.http import app
from tests.fixtures.memory_redis import MemoryRedis
from tests.unit.core.artifacts.test_redis_artifact_store_encryption import _make_store

client = TestClient(app)
T, P = "acme", "default"


class _World:
    def __init__(self, store: Any) -> None:
        self.store, self.setting, self.who = store, ProjectSharing.MEMBERS, "ada"
        self.roles: Dict[str, List[str]] = {"ada": ["member"], "bob": ["member"], "root": ["tenant-admin"]}
        self.audit: List[tuple] = []

    def upload(self, owner: str, name: str) -> str:
        return self.store.put(payload=b"text", content_type="application/pdf", kind=ArtifactKind.USER_UPLOAD,
                              metadata={"filename": name}, tenant_id=T, principal_id=owner, project_id=P)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Iterator[_World]:
    store = _make_store(monkeypatch, MemoryRedis())
    w = _World(store)
    names = {"ada": "Ada Lovelace", "bob": "Bob Byte", "root": "Root Admin"}
    app.dependency_overrides[get_current_principal] = lambda: Principal(
        id=w.who, roles=w.roles[w.who], tenant_id=T, project_id=P, display_name=names[w.who])
    monkeypatch.setattr("motet.interfaces.api.v1.artifacts.get_artifact_store", lambda: store)
    monkeypatch.setattr("motet.interfaces.api.v1.artifacts._project_file_setting", lambda *_a: w.setting)
    monkeypatch.setattr("motet.core.rag.repository.ArtifactChunkRepository", lambda: SimpleNamespace(
        set_source_shared=lambda **_k: 1))
    monkeypatch.setattr("motet.core.rag.ArtifactChunkRepository", lambda: SimpleNamespace(
        indexed_files=lambda **_k: []))
    monkeypatch.setattr("motet.core.audit.events.record_share_action",
                        lambda action, **kw: w.audit.append((action, kw["subject_id"], kw["actor_id"])))

    async def _no_names(*_a: Any) -> dict:
        return {}

    monkeypatch.setattr("motet.interfaces.api.shared.principals.resolve_principals", _no_names)
    yield w
    app.dependency_overrides.pop(get_current_principal, None)


def _share(aid: str, shared: bool = True) -> Any:
    return client.post(f"/api/v1/artifacts/{aid}/share", json={"shared": shared})


def test_the_owner_shares_when_members_may_and_the_project_then_lists_it(world: _World) -> None:
    aid = world.upload("ada", "handbook.pdf")

    response = _share(aid)

    assert response.status_code == 200, response.text
    assert response.json()["shared"] is True and response.json()["shared_by"] == "ada"
    assert world.audit == [("artifact.shared", aid, "ada")]
    world.who = "bob"
    files = client.get("/api/v1/artifacts/files").json()
    entry = next(f for f in files["files"] if f["artifact_id"] == aid)
    assert entry["owned"] is False and entry["shared"] is True and entry["can_unshare"] is False
    assert files["file_sharing"] == "members" and files["can_share"] is True


def test_nobody_shares_another_persons_file_and_off_stops_every_share(world: _World) -> None:
    aid = world.upload("ada", "private.pdf")
    world.who = "bob"
    assert _share(aid).status_code == 403
    world.who = "root"
    assert _share(aid).status_code == 403  # an admin never shares a member's private file
    world.who, world.setting = "ada", ProjectSharing.OFF
    assert _share(aid).status_code == 403 and world.audit == []


def test_admins_only_lets_an_admin_share_their_own_file_and_any_admin_unshare(world: _World) -> None:
    world.setting = ProjectSharing.ADMINS
    mine = world.upload("ada", "mine.pdf")
    theirs = world.upload("root", "policy.pdf")
    assert _share(mine).status_code == 403
    world.who = "root"
    assert _share(theirs).status_code == 200

    world.who = "ada"
    assert client.get("/api/v1/artifacts/files").json()["can_share"] is False
    world.setting = ProjectSharing.MEMBERS
    assert _share(mine).status_code == 200
    world.who = "root"
    assert _share(mine, shared=False).status_code == 200  # an admin may stop sharing any project file


def test_a_file_outside_the_project_is_not_found(world: _World) -> None:
    assert _share("missing").status_code == 404


def test_the_files_listing_names_what_the_callers_chats_made(world: _World) -> None:
    def put(owner: str, kind: ArtifactKind, content_type: str, **metadata: Any) -> str:
        return world.store.put(payload=b"x", content_type=content_type, kind=kind,
                               metadata={"conversation_id": "c-1", **metadata}, tenant_id=T, principal_id=owner,
                               project_id=P)

    shot = put("ada", ArtifactKind.TOOL_ARTIFACT, "image/png", tool_name="core.http_get_browser",
               source="http_get_browser.screenshot", filename="core_http_get_browser.png")
    image = put("ada", ArtifactKind.GENERATED_IMAGE, "image/png", filename="generated_0.png")
    put("ada", ArtifactKind.TOOL_ARTIFACT, "application/json", tool_name="core.search_artifacts", tool_call_id="t-1")
    put("bob", ArtifactKind.GENERATED_IMAGE, "image/png", filename="bobs.png")

    chats = client.get("/api/v1/artifacts/files").json()["from_chats"]

    assert {(c["artifact_id"], c["source"]) for c in chats} == {(shot, "screenshot"), (image, "generated_image")}
    assert next(c for c in chats if c["artifact_id"] == shot)["tool_name"] == "core.http_get_browser"
    world.who = "bob"
    assert [c["file"] for c in client.get("/api/v1/artifacts/files").json()["from_chats"]] == ["bobs.png"]


def _chat_image(owner: str, name: str, world: _World) -> str:
    return world.store.put(payload=b"png", content_type="image/png", kind=ArtifactKind.GENERATED_IMAGE,
                           metadata={"conversation_id": "c-1", "filename": name}, tenant_id=T, principal_id=owner,
                           project_id=P)


def test_a_file_from_a_chat_is_shared_like_an_upload(world: _World) -> None:
    image = _chat_image("ada", "chart.png", world)
    listed = client.get("/api/v1/artifacts/files").json()
    assert listed["from_chats"][0]["can_share"] is True and listed["from_chats"][0]["shared"] is False

    assert _share(image).status_code == 200

    listed = client.get("/api/v1/artifacts/files").json()
    assert listed["from_chats"][0]["shared"] is True and listed["from_chats"][0]["can_unshare"] is True
    assert image not in {f["artifact_id"] for f in listed["files"]}  # listed once, under from_chats
    world.who = "bob"
    entry = next(f for f in client.get("/api/v1/artifacts/files").json()["files"] if f["artifact_id"] == image)
    assert entry["owned"] is False and entry["shared_by"] == "ada" and entry["from_chat"] is True
    mark = world.store.get_metadata(image, tenant_id=T, principal_id="ada", project_id=P).metadata["project_share"]
    assert mark["name"] == "Ada Lovelace"  # the sharer's name, for agents on seats


def test_a_stored_tool_call_result_cannot_be_shared(world: _World) -> None:
    result = world.store.put(payload=b"{}", content_type="application/json", kind=ArtifactKind.TOOL_ARTIFACT,
                             metadata={"conversation_id": "c-1", "tool_call_id": "t-1"}, tenant_id=T,
                             principal_id="ada", project_id=P)
    assert _share(result).status_code == 422


def test_deleting_the_chat_files_leaves_uploads_and_other_peoples_files(world: _World) -> None:
    _chat_image("ada", "a.png", world)
    bobs = _chat_image("bob", "b.png", world)
    upload = world.upload("ada", "handbook.pdf")

    response = client.delete("/api/v1/artifacts/from-chats")

    assert response.status_code == 200 and response.json()["deleted_count"] == 1
    listed = client.get("/api/v1/artifacts/files").json()
    assert listed["from_chats"] == [] and [f["artifact_id"] for f in listed["files"]] == [upload]
    assert world.store.get_metadata(bobs, tenant_id=T, principal_id="bob", project_id=P) is not None


def test_sharing_a_text_file_from_a_chat_starts_its_index_run(monkeypatch: pytest.MonkeyPatch, world: _World) -> None:
    started: List[str] = []
    monkeypatch.setattr("motet.interfaces.api.v1.artifacts._start_shared_file_index",
                        lambda meta, **kw: started.append(meta.id))
    report = world.store.put(payload=b"# Q3", content_type="text/markdown", kind=ArtifactKind.TOOL_ARTIFACT,
                             metadata={"conversation_id": "c-1", "path": "out/q3.md"}, tenant_id=T,
                             principal_id="ada", project_id=P)

    assert _share(report).status_code == 200 and started == [report]
    assert _share(report, shared=False).status_code == 200 and started == [report]  # unsharing starts nothing


def test_deleting_all_my_files_leaves_other_peoples_files(world: _World) -> None:
    _chat_image("ada", "a.png", world)
    world.upload("ada", "handbook.pdf")
    bobs = world.upload("bob", "theirs.pdf")

    response = client.delete("/api/v1/artifacts/files")

    assert response.status_code == 200 and response.json()["deleted_count"] == 2
    listed = client.get("/api/v1/artifacts/files").json()
    assert listed["from_chats"] == [] and [f for f in listed["files"] if f["owned"]] == []
    assert world.store.get_metadata(bobs, tenant_id=T, principal_id="bob", project_id=P) is not None
