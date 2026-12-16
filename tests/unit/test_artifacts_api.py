"""
Motet - Artifact API Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-26

Description:
    HTTP-level tests for artifacts API routes (uploads, listing, contains
    filter, semantic search, and preparation-aware indexing status/reindex)
    using TestClient and mocked store/config. Opening an artifact goes
    through the access check: the owner and a colleague with a shared file
    read it at project scope (the colleague's read is recorded as file
    activity, the owner's is not), a colleague's private file is 404, and the
    platform admin's scope override no longer opens another person's
    private file (403, naming a case or a reason, or the setting when the
    organization is off).

Dependencies:
    - pytest, fastapi.testclient
    - motet.interfaces.http.create_app
    - tests.fixtures.memory_redis.MemoryRedis: backs the sync Redis client
      (reindex task state, tenant-domain lookups)

Usage:
    pytest tests/unit/test_artifacts_api.py -q

Notes:
    - art_client builds the full app but does not enter its lifespan: the
      startup/shutdown hooks start the event observers, which open async
      Redis connections these route tests do not need.
    - Every sync Redis client in a test is one MemoryRedis, so reindex state
      written by the background job is read back by the wait path.
"""

import pytest
from fastapi.testclient import TestClient
from unittest.mock import MagicMock, patch

from motet.core.commands.command_data_classes import PrepareArtifactIndexData

from motet.core.artifacts import ArtifactKind, ArtifactMetadata
from tests.fixtures.memory_redis import MemoryRedis


def _artifact_meta(
    *,
    id_: str,
    kind: ArtifactKind,
    source_artifact_id: str | None = None,
    metadata: dict | None = None,
    content_type: str = "text/plain",
    created_at: float = 1234567890.0,
) -> ArtifactMetadata:
    return ArtifactMetadata(
        id=id_,
        kind=kind,
        content_type=content_type,
        bytes=10,
        checksum_sha256="abc",
        created_at=created_at,
        tenant_id="test-tenant",
        source_artifact_id=source_artifact_id,
        metadata=metadata or {},
    )


def _patch_artifact_rag_config(enabled: bool):
    cfg = MagicMock()
    cfg.artifact_rag_enabled = enabled
    return patch("motet.core.config.Config", return_value=cfg)


def _patch_chunk_repo_count(count: int):
    return patch(
        "motet.core.rag.repository.ArtifactChunkRepository",
        return_value=MagicMock(count_source_chunks_by_strategy=MagicMock(return_value={"text_default": count} if count else {})),
    )


def _patch_chunk_repo_error(error: Exception):
    return patch(
        "motet.core.rag.repository.ArtifactChunkRepository",
        return_value=MagicMock(count_source_chunks_by_strategy=MagicMock(side_effect=error)),
    )

MOCK_PRINCIPAL_HEADERS = {
    "X-Principal-Id": "test-principal",
    "X-Tenant-Id": "test-tenant",
    "X-Project-Id": "test-project"
}

MOCK_ADMIN_HEADERS = {
    **MOCK_PRINCIPAL_HEADERS,
    "X-Tenant-Id": "operator",
    "X-Roles": "motet-admin",
}

@pytest.fixture
def art_client(monkeypatch, memory_records):
    monkeypatch.setenv("MOTET_ALLOW_INSECURE_PRINCIPAL_HEADERS", "true")
    for tenant in ("test-tenant", "operator"):
        memory_records["tenant"].seed(tenant, "test-project")
    redis = MemoryRedis()
    monkeypatch.setattr(
        "motet.core.distributed.redis_manager.get_sync_redis_client",
        lambda *_a, **_k: redis,
    )
    from motet.interfaces.http import create_app
    app = create_app()
    # No ``with``: the lifespan's event observers would
    # connect to Redis; the routes under test need neither.
    yield TestClient(app)

@pytest.fixture
def mock_store():
    with patch("motet.interfaces.api.v1.artifacts.get_artifact_store") as mock:
        store = MagicMock()
        mock.return_value = store
        yield store

def test_upload_artifact(art_client, mock_store):
    mock_store.put.return_value = "art-123"
    
    file_content = b"test content"
    files = {"file": ("test.txt", file_content, "text/plain")}
    
    with patch("motet.core.workers.global_invoker") as mock_invoker:
        mock_invoker.execute_command.return_value = {
            "status": "completed",
            "result": {
                "status": "success",
                "data": {
                    "artifact_id": "art-123",
                    "kind": "user_upload",
                    "content_type": "text/plain",
                    "bytes": len(file_content),
                }
            }
        }
        
        response = art_client.post(
            "/api/v1/artifacts",
            headers=MOCK_PRINCIPAL_HEADERS,
            files=files,
            params={"kind": "user_upload"}
        )
    
    assert response.status_code == 200
    data = response.json()
    assert data["artifact_id"] == "art-123"
    assert data["kind"] == "user_upload"

def test_list_artifacts(art_client, mock_store):
    from motet.core.artifacts import ArtifactMetadata
    
    mock_store.list.return_value = [
        ArtifactMetadata(
            id="art-1",
            kind=ArtifactKind.USER_UPLOAD,
            content_type="text/plain",
            bytes=100,
            checksum_sha256="abc",
            created_at=1234567890.0,
            tenant_id="test-tenant"
        )
    ]
    
    response = art_client.get(
        "/api/v1/artifacts",
        headers=MOCK_PRINCIPAL_HEADERS,
        params={"limit": 10}
    )
    
    assert response.status_code == 200
    data = response.json()
    assert len(data["items"]) == 1
    assert data["items"][0]["id"] == "art-1"
    
    mock_store.list.assert_called_once()
    assert mock_store.list.call_args.kwargs["tenant_id"] == "test-tenant"
    assert mock_store.list.call_args.kwargs["principal_id"] == "test-principal"
    assert mock_store.list.call_args.kwargs["project_id"] == "test-project"

def test_the_list_is_the_callers_own_even_for_a_platform_admin_naming_a_scope(art_client, mock_store):
    mock_store.list.return_value = []

    response = art_client.get(
        "/api/v1/artifacts",
        headers=MOCK_ADMIN_HEADERS,
        params={"tenant_id": "selected-tenant", "project_id": "selected-project"},
    )

    assert response.status_code == 200
    assert mock_store.list.call_args.kwargs["principal_id"] == "test-principal"  # never every principal's


def test_delete_all_artifacts(art_client, mock_store):
    mock_store.list.side_effect = [
        [
            _artifact_meta(id_="art-1", kind=ArtifactKind.USER_UPLOAD),
            _artifact_meta(id_="art-2", kind=ArtifactKind.DERIVED_TEXT),
        ],
        [],
    ]
    mock_store.delete.return_value = True

    response = art_client.delete(
        "/api/v1/artifacts",
        headers=MOCK_PRINCIPAL_HEADERS,
    )

    assert response.status_code == 200
    body = response.json()
    assert body == {"status": "deleted", "deleted_count": 2, "failed_count": 0}
    assert mock_store.delete.call_count == 2
    mock_store.delete.assert_any_call(
        artifact_id="art-1",
        tenant_id="test-tenant",
        principal_id="test-principal",
        project_id="test-project",
    )
    mock_store.delete.assert_any_call(
        artifact_id="art-2",
        tenant_id="test-tenant",
        principal_id="test-principal",
        project_id="test-project",
    )


def test_delete_all_deletes_only_the_callers_own(art_client, mock_store):
    mock_store.list.side_effect = [[_artifact_meta(id_="art-1", kind=ArtifactKind.USER_UPLOAD)], []]
    mock_store.delete.return_value = True

    response = art_client.delete("/api/v1/artifacts", headers=MOCK_ADMIN_HEADERS,
                                 params={"tenant_id": "selected-tenant", "project_id": "selected-project"})

    assert response.status_code == 200
    assert mock_store.delete.call_args.kwargs["principal_id"] == "test-principal"


def test_list_artifacts_filters_by_source_artifact_id_and_kind(art_client, mock_store):
    mock_store.list.return_value = [
        _artifact_meta(
            id_="poster-1",
            kind=ArtifactKind.DERIVED_VIDEO_POSTER,
            source_artifact_id="video-source-1",
            content_type="image/jpeg",
        )
    ]

    response = art_client.get(
        "/api/v1/artifacts",
        headers=MOCK_PRINCIPAL_HEADERS,
        params={
            "source_artifact_id": "video-source-1",
            "kind": ArtifactKind.DERIVED_VIDEO_POSTER.value,
            "limit": 1,
        },
    )

    assert response.status_code == 200
    data = response.json()
    assert len(data["items"]) == 1
    assert data["items"][0]["id"] == "poster-1"
    assert data["items"][0]["source_artifact_id"] == "video-source-1"

    mock_store.list.assert_called_once()
    assert mock_store.list.call_args.kwargs["source_artifact_id"] == "video-source-1"
    assert mock_store.list.call_args.kwargs["kind"] == ArtifactKind.DERIVED_VIDEO_POSTER


def test_list_artifacts_drops_mismatched_source_rows(art_client, mock_store):
    mock_store.list.return_value = [
        _artifact_meta(
            id_="poster-wrong",
            kind=ArtifactKind.DERIVED_VIDEO_POSTER,
            source_artifact_id="other-video",
            content_type="image/jpeg",
        ),
        _artifact_meta(
            id_="poster-1",
            kind=ArtifactKind.DERIVED_VIDEO_POSTER,
            source_artifact_id="video-source-1",
            content_type="image/jpeg",
        ),
    ]

    response = art_client.get(
        "/api/v1/artifacts",
        headers=MOCK_PRINCIPAL_HEADERS,
        params={
            "source_artifact_id": "video-source-1",
            "kind": ArtifactKind.DERIVED_VIDEO_POSTER.value,
            "limit": 5,
        },
    )

    assert response.status_code == 200
    data = response.json()
    assert [item["id"] for item in data["items"]] == ["poster-1"]


def _file(owner: str, *, shared: bool = False, tenant_id: str = "test-tenant") -> ArtifactMetadata:
    metadata = {"filename": "notes.txt"}
    if shared:
        metadata["project_share"] = {"by": owner, "at": 1.0}
    return ArtifactMetadata(
        id="art-1", kind=ArtifactKind.USER_UPLOAD, content_type="text/plain", bytes=100, checksum_sha256="abc",
        created_at=1234567890.0, tenant_id=tenant_id, principal_id=owner, project_id="test-project",
        metadata=metadata,
    )


def test_a_file_is_opened_at_project_scope_by_its_owner(art_client, mock_store, monkeypatch):
    rows = _recorded(monkeypatch)
    mock_store.get_metadata.return_value = _file("test-principal")

    response = art_client.get("/api/v1/artifacts/art-1/metadata", headers=MOCK_PRINCIPAL_HEADERS)

    assert response.status_code == 200
    assert mock_store.get_metadata.call_args.kwargs["principal_id"] is None
    assert mock_store.get_metadata.call_args.kwargs["project_id"] == "test-project"
    assert rows == []  # the owner's own reads are not recorded


def _recorded(monkeypatch) -> list:
    rows: list = []
    monkeypatch.setattr("motet.core.audit.events.record_api_action",
                        lambda envelope, strict=False: rows.append({**envelope, "strict": strict}))
    return rows


def test_a_colleague_opens_a_shared_file_and_not_a_private_one(art_client, mock_store, monkeypatch):
    rows = _recorded(monkeypatch)
    mock_store.get_metadata.return_value = _file("someone-else", shared=True)
    mock_store.get.return_value = b"hello"
    assert art_client.get("/api/v1/artifacts/art-1/download", headers=MOCK_PRINCIPAL_HEADERS).status_code == 200
    (row,) = rows  # file activity: who downloaded whose shared file
    assert (row["command_type"], row["principal_id"], row["subject_id"], row["access_basis"], row["item_ref"]) == (
        "api.file_download", "test-principal", "someone-else", "project_share", "file:art-1")
    assert row["strict"] is True

    mock_store.get_metadata.return_value = _file("someone-else")
    assert art_client.get("/api/v1/artifacts/art-1/download", headers=MOCK_PRINCIPAL_HEADERS).status_code == 404
    assert art_client.get("/api/v1/artifacts/art-1/preview", headers=MOCK_PRINCIPAL_HEADERS).status_code == 404


def test_the_admin_scope_override_does_not_open_another_persons_private_file(art_client, mock_store):
    mock_store.get_metadata.return_value = _file("service-account:memo-local-dev", tenant_id="test-tenant")

    response = art_client.get(
        "/api/v1/artifacts/art-1/metadata",
        headers=MOCK_ADMIN_HEADERS,
        params={"tenant_id": "test-tenant", "project_id": "test-project"},
    )

    assert response.status_code == 403
    assert "reason" in response.json()["detail"]
    token = art_client.post("/api/v1/artifacts/art-1/playback-token", headers=MOCK_ADMIN_HEADERS,
                            params={"tenant_id": "test-tenant", "project_id": "test-project"})
    assert token.status_code == 403


def test_an_organization_set_to_off_names_the_setting(art_client, mock_store, memory_records):
    row = memory_records["tenant"].get_tenant("test-tenant")
    memory_records["tenant"].update_tenant({**row, "admin_data_access": "off"})
    mock_store.get_metadata.return_value = _file("someone-else")

    response = art_client.get("/api/v1/artifacts/art-1/download", headers=MOCK_ADMIN_HEADERS,
                              params={"tenant_id": "test-tenant", "project_id": "test-project"})

    assert response.status_code == 403
    assert "off" in response.json()["detail"]


TENANT_ADMIN_HEADERS = {**MOCK_PRINCIPAL_HEADERS, "X-Roles": "tenant-admin"}


def _set_admin_access(memory_records, value: str) -> None:
    row = memory_records["tenant"].get_tenant("test-tenant")
    memory_records["tenant"].update_tenant({**row, "admin_data_access": value})


def _by_kind(mock_store, uploads=(), tools=(), images=()) -> None:
    """The fake store's list answers per kind, as the real one does."""
    lists = {ArtifactKind.USER_UPLOAD: list(uploads), ArtifactKind.TOOL_ARTIFACT: list(tools),
             ArtifactKind.GENERATED_IMAGE: list(images)}
    mock_store.list.side_effect = lambda **kw: lists.get(kw.get("kind"), [])


def test_an_admin_lists_every_upload_by_name_and_owner_and_a_member_cannot(art_client, mock_store):
    mine, private, shared = _file("test-principal"), _file("ada"), _file("grace", shared=True)
    private = private.model_copy(update={"id": "art-2", "metadata": {"filename": "contract.pdf", "artifact_tags": ["x"]}})
    shared = shared.model_copy(update={"id": "art-3"})
    _by_kind(mock_store, uploads=[mine, private, shared])

    body = art_client.get("/api/v1/artifacts/people-files", headers=TENANT_ADMIN_HEADERS).json()

    assert body["mode"] == "files" and body["admin_data_access"] == "with_reason"
    rows = {f["artifact_id"]: f for f in body["files"]}
    assert rows["art-2"]["file"] == "contract.pdf" and rows["art-2"]["owner_id"] == "ada" and not rows["art-2"]["shared"]
    assert rows["art-1"]["owned"] and rows["art-3"]["shared"]
    assert "artifact_tags" not in str(body) and "conversation" not in str(body["files"])
    assert mock_store.list.call_args.kwargs["principal_id"] is None
    named = art_client.get("/api/v1/artifacts/people-files", headers=TENANT_ADMIN_HEADERS, params={"q": "contr"}).json()
    assert [f["artifact_id"] for f in named["files"]] == ["art-2"]
    assert art_client.get("/api/v1/artifacts/people-files", headers=MOCK_PRINCIPAL_HEADERS).status_code == 403


def test_tool_results_and_generated_images_are_listed_by_source_without_their_prompt(art_client, mock_store):
    tool = _file("ada").model_copy(update={"id": "tool-1", "kind": ArtifactKind.TOOL_ARTIFACT, "created_at": 1234567999.0,
                                           "metadata": {"tool_name": "core.skill_shell", "path": "/w/out.csv",
                                                        "conversation_id": "c-1"}})
    image = _file("grace").model_copy(update={"id": "img-1", "kind": ArtifactKind.GENERATED_IMAGE,
                                              "metadata": {"filename": "generated_0.png", "source": "image_generation",
                                                           "prompt": "a secret prompt"}})
    _by_kind(mock_store, uploads=[_file("test-principal")], tools=[tool], images=[image])

    body = art_client.get("/api/v1/artifacts/people-files", headers=TENANT_ADMIN_HEADERS).json()

    rows = {f["artifact_id"]: f for f in body["files"]}
    assert (rows["tool-1"]["source"], rows["tool-1"]["tool_name"], rows["tool-1"]["file"]) == (
        "tool_result", "core.skill_shell", "core.skill_shell result")
    assert (rows["img-1"]["source"], rows["img-1"]["tool_name"], rows["img-1"]["file"]) == (
        "generated_image", None, "generated_0.png")
    assert rows["art-1"]["source"] == "upload" and body["files"][0]["artifact_id"] == "tool-1"  # newest first
    assert "secret prompt" not in str(body) and "c-1" not in str(body) and "/w/out.csv" not in str(body)
    images_only = art_client.get("/api/v1/artifacts/people-files", headers=TENANT_ADMIN_HEADERS,
                                 params={"source": "generated_image"}).json()
    assert [f["artifact_id"] for f in images_only["files"]] == ["img-1"]


def test_a_screenshot_is_listed_as_a_screenshot_with_its_tool(art_client, mock_store):
    shot = _file("ada").model_copy(update={"id": "shot-1", "kind": ArtifactKind.TOOL_ARTIFACT,
                                           "content_type": "image/png",
                                           "metadata": {"tool_name": "core.http_get_browser",
                                                        "source": "http_get_browser.screenshot"}})
    _by_kind(mock_store, uploads=[_file("test-principal")], tools=[shot])

    body = art_client.get("/api/v1/artifacts/people-files", headers=TENANT_ADMIN_HEADERS,
                          params={"source": "screenshot"}).json()

    assert [(f["artifact_id"], f["source"], f["tool_name"]) for f in body["files"]] == [
        ("shot-1", "screenshot", "core.http_get_browser")]


def test_a_tool_output_made_from_a_shared_file_is_its_makers_not_the_files(art_client, mock_store):
    shared_upload = _file("ada", shared=True)
    output = _file("grace").model_copy(update={"id": "out-1", "kind": ArtifactKind.TOOL_ARTIFACT,
                                               "source_artifact_id": "art-1", "metadata": {"tool_name": "x"}})
    mock_store.get_metadata.side_effect = lambda artifact_id, **kw: {"art-1": shared_upload, "out-1": output}[artifact_id]

    # A colleague (test-principal) reads Ada's shared upload but not Grace's private output made from it.
    assert art_client.get("/api/v1/artifacts/art-1/metadata", headers=MOCK_PRINCIPAL_HEADERS).status_code == 200
    assert art_client.get("/api/v1/artifacts/out-1/metadata", headers=MOCK_PRINCIPAL_HEADERS).status_code == 404


def test_under_off_the_admin_listing_is_per_person_totals(art_client, mock_store, memory_records):
    _set_admin_access(memory_records, "off")
    _by_kind(mock_store, uploads=[_file("ada"), _file("ada", shared=True), _file("grace")])

    body = art_client.get("/api/v1/artifacts/people-files", headers=TENANT_ADMIN_HEADERS).json()

    assert body["mode"] == "totals" and body["files"] == []
    assert {t["owner_id"]: (t["files"], t["shared"]) for t in body["totals"]} == {"ada": (2, 1), "grace": (1, 0)}


def test_an_admin_opens_a_private_file_with_a_reason_or_inside_a_case(art_client, mock_store, memory_records,
                                                                       monkeypatch):
    from datetime import datetime, timedelta, timezone

    from motet.core.privacy.grants import Grant, GrantKind

    rows = _recorded(monkeypatch)
    mock_store.get_metadata.return_value = _file("ada")
    refused = art_client.post("/api/v1/artifacts/art-1/open", headers=TENANT_ADMIN_HEADERS, json={})
    assert refused.status_code == 403 and "reason" in refused.json()["detail"] and rows == []

    opened = art_client.post("/api/v1/artifacts/art-1/open", headers=TENANT_ADMIN_HEADERS,
                             json={"reason": "HR ticket 88: contract hand-over"})
    assert opened.status_code == 200, opened.text
    body = opened.json()
    assert body["basis"] == "reason" and body["content_url"].startswith("/api/v1/artifacts/art-1/stream?token=")
    (row,) = rows
    assert (row["command_type"], row["subject_id"], row["access_basis"]) == ("api.file_view", "ada", "reason")

    now = datetime.now(timezone.utc)
    memory_records["access_grants"].create(Grant(
        grant_id="case-1", tenant_id="test-tenant", kind=GrantKind.CASE_ACCESS, holder_id="test-principal",
        granted_by="test-principal", starts_at=now - timedelta(minutes=1), ends_at=now + timedelta(days=1),
        case_id="case-1", reason="Departure review", people=("ada",)))
    in_case = art_client.post("/api/v1/artifacts/art-1/open", headers=TENANT_ADMIN_HEADERS, json={}).json()
    assert in_case["basis"] == "case" and rows[-1]["grant_id"] == "case-1"
    mock_store.get.return_value = b"hello"
    stream = art_client.get(in_case["content_url"])  # the link works without the admin's headers
    assert stream.status_code == 200 and stream.content == b"hello"


def test_an_admin_deletes_another_persons_file_with_a_reason(art_client, mock_store, monkeypatch):
    rows = _recorded(monkeypatch)
    mock_store.get_metadata.return_value = _file("ada")
    mock_store.delete.return_value = True

    assert art_client.post("/api/v1/artifacts/art-1/admin-delete", headers=TENANT_ADMIN_HEADERS,
                           json={}).status_code == 403
    mock_store.delete.assert_not_called()
    deleted = art_client.post("/api/v1/artifacts/art-1/admin-delete", headers=TENANT_ADMIN_HEADERS,
                              json={"reason": "Asked by legal, ticket 12"})
    assert deleted.status_code == 200
    assert mock_store.delete.call_args.kwargs["principal_id"] is None
    assert rows[-1]["command_type"] == "api.file_delete" and rows[-1]["access_basis"] == "reason"
    assert art_client.post("/api/v1/artifacts/art-1/admin-delete", headers=MOCK_PRINCIPAL_HEADERS,
                           json={"reason": "not mine to delete"}).status_code == 404


def test_a_shared_file_is_read_by_colleagues_but_never_deleted_by_them(art_client, mock_store, monkeypatch):
    rows = _recorded(monkeypatch)
    mock_store.get_metadata.return_value = _file("ada", shared=True)
    mock_store.delete.return_value = True

    assert art_client.post("/api/v1/artifacts/art-1/admin-delete", headers=MOCK_PRINCIPAL_HEADERS,
                           json={}).status_code == 404  # a member: sharing gives no standing to delete
    assert art_client.post("/api/v1/artifacts/art-1/admin-delete", headers=TENANT_ADMIN_HEADERS,
                           json={}).status_code == 403  # an admin: a case or a reason, as for a private file
    mock_store.delete.assert_not_called()
    assert rows == []


def test_a_tenant_admin_stops_sharing_in_the_manage_scope(art_client, mock_store, monkeypatch):
    seen = {}

    def _share(store, artifact_id, **kwargs):
        seen.update(kwargs)
        return _file("ada")

    monkeypatch.setattr("motet.core.artifacts.project_files.share", _share)
    response = art_client.post("/api/v1/artifacts/art-1/share", headers=TENANT_ADMIN_HEADERS,
                               params={"tenant_id": "test-tenant", "project_id": "test-project"}, json={"shared": False})
    assert response.status_code == 200, response.text
    assert (seen["tenant_id"], seen["project_id"], seen["is_admin"]) == ("test-tenant", "test-project", True)
    assert art_client.post("/api/v1/artifacts/art-1/share", headers=TENANT_ADMIN_HEADERS,
                           params={"tenant_id": "globex"}, json={"shared": False}).status_code == 403


def test_the_admin_listing_names_its_project_and_searches_past_the_newest_thousand(art_client, mock_store):
    older = _file("ada").model_copy(update={"id": "art-old", "metadata": {"filename": "old-contract.pdf"}})
    _by_kind(mock_store, uploads=[_file("grace")] * 1200 + [older])

    body = art_client.get("/api/v1/artifacts/people-files", headers=TENANT_ADMIN_HEADERS,
                          params={"q": "old-contract"}).json()

    assert (body["tenant_id"], body["project_id"]) == ("test-tenant", "test-project")
    assert [f["artifact_id"] for f in body["files"]] == ["art-old"]
    assert mock_store.list.call_args.kwargs["limit"] > 1200


def test_update_artifact_metadata_merges_artifact_tags(art_client, mock_store):
    existing = _artifact_meta(
        id_="art-1",
        kind=ArtifactKind.USER_UPLOAD,
        metadata={"artifact_tags": ["signed", "jersey"], "filename": "image.png"},
    )
    updated = _artifact_meta(
        id_="art-1",
        kind=ArtifactKind.USER_UPLOAD,
        metadata={
            "artifact_tags": ["signed", "jersey", "game-used"],
            "filename": "image.png",
            "memo_asset_id": "draft_123",
        },
    )
    mock_store.get_metadata.return_value = existing
    mock_store.update_metadata.return_value = updated

    response = art_client.patch(
        "/api/v1/artifacts/art-1/metadata",
        headers=MOCK_PRINCIPAL_HEADERS,
        json={
            "metadata": {"memo_asset_id": "draft_123"},
            "artifact_tags": ["game-used", "jersey", ""],
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert body["metadata"]["artifact_tags"] == ["signed", "jersey", "game-used"]
    assert body["metadata"]["memo_asset_id"] == "draft_123"
    mock_store.get_metadata.assert_called_once()
    assert mock_store.get_metadata.call_args.kwargs["tenant_id"] == "test-tenant"
    assert mock_store.get_metadata.call_args.kwargs["principal_id"] == "test-principal"
    assert mock_store.get_metadata.call_args.kwargs["project_id"] == "test-project"
    mock_store.update_metadata.assert_called_once()
    assert mock_store.update_metadata.call_args.args[0] == "art-1"
    assert mock_store.update_metadata.call_args.args[1] == {
        "memo_asset_id": "draft_123",
        "artifact_tags": ["signed", "jersey", "game-used"],
    }


def test_update_artifact_metadata_can_replace_artifact_tags(art_client, mock_store):
    existing = _artifact_meta(
        id_="art-1",
        kind=ArtifactKind.USER_UPLOAD,
        metadata={"artifact_tags": ["signed", "jersey"]},
    )
    updated = _artifact_meta(
        id_="art-1",
        kind=ArtifactKind.USER_UPLOAD,
        metadata={"artifact_tags": ["photo"]},
    )
    mock_store.get_metadata.return_value = existing
    mock_store.update_metadata.return_value = updated

    response = art_client.patch(
        "/api/v1/artifacts/art-1/metadata",
        headers=MOCK_PRINCIPAL_HEADERS,
        json={"artifact_tags": ["photo"], "merge_artifact_tags": False},
    )

    assert response.status_code == 200
    assert response.json()["metadata"]["artifact_tags"] == ["photo"]
    assert mock_store.update_metadata.call_args.args[1] == {"artifact_tags": ["photo"]}


def test_update_artifact_metadata_returns_404_when_missing(art_client, mock_store):
    mock_store.get_metadata.return_value = None

    response = art_client.patch(
        "/api/v1/artifacts/missing/metadata",
        headers=MOCK_PRINCIPAL_HEADERS,
        json={"artifact_tags": ["jersey"]},
    )

    assert response.status_code == 404
    mock_store.update_metadata.assert_not_called()


def test_download_artifact(art_client, mock_store):
    from motet.core.artifacts import ArtifactMetadata
    
    mock_store.get_metadata.return_value = ArtifactMetadata(
        id="art-1",
        kind=ArtifactKind.USER_UPLOAD,
        content_type="text/plain",
        bytes=5,
        checksum_sha256="abc",
        created_at=1234567890.0,
        principal_id="test-principal",
        metadata={"filename": "test.txt"}
    )
    mock_store.get.return_value = b"hello"
    
    response = art_client.get(
        "/api/v1/artifacts/art-1/download",
        headers=MOCK_PRINCIPAL_HEADERS
    )
    
    assert response.status_code == 200
    assert response.content == b"hello"
    assert response.headers["content-disposition"] == 'attachment; filename="test.txt"'
    assert response.headers.get("accept-ranges") == "bytes"


def test_download_artifact_range_returns_206(art_client, mock_store):
    mock_store.get_metadata.return_value = ArtifactMetadata(
        id="art-1",
        kind=ArtifactKind.USER_UPLOAD,
        content_type="video/mp4",
        bytes=10,
        checksum_sha256="abc",
        created_at=1234567890.0,
        principal_id="test-principal",
        metadata={"filename": "clip.mp4"},
    )
    mock_store.get_range.return_value = b"2345"

    response = art_client.get(
        "/api/v1/artifacts/art-1/download",
        headers={**MOCK_PRINCIPAL_HEADERS, "Range": "bytes=2-5"},
    )

    assert response.status_code == 206
    assert response.content == b"2345"
    assert response.headers.get("accept-ranges") == "bytes"
    assert response.headers.get("content-range") == "bytes 2-5/10"
    mock_store.get_range.assert_called_once()


def _video_meta(artifact_id: str = "art-1") -> ArtifactMetadata:
    return ArtifactMetadata(
        id=artifact_id,
        kind=ArtifactKind.USER_UPLOAD,
        content_type="video/mp4",
        bytes=10,
        checksum_sha256="abc",
        created_at=1234567890.0,
        tenant_id="test-tenant",
        principal_id="test-principal",
        metadata={"filename": "clip.mp4"},
    )


def test_playback_token_mint_and_stream(art_client, mock_store):
    """ADR-0118 Phase A.2: mint a playback token, then stream with it (no auth headers)."""
    mock_store.get_metadata.return_value = _video_meta()
    mock_store.get.return_value = b"0123456789"

    mint = art_client.post(
        "/api/v1/artifacts/art-1/playback-token",
        headers=MOCK_PRINCIPAL_HEADERS,
    )
    assert mint.status_code == 200
    body = mint.json()
    assert body["artifact_id"] == "art-1"
    assert body["expires_in"] > 0
    assert body["stream_url"].startswith("/api/v1/artifacts/art-1/stream?token=")

    # Stream WITHOUT principal headers — the token is the credential.
    full = art_client.get(body["stream_url"])
    assert full.status_code == 200
    assert full.content == b"0123456789"
    assert full.headers["content-disposition"] == 'inline; filename="clip.mp4"'
    assert full.headers.get("accept-ranges") == "bytes"


def test_playback_token_stream_honors_range(art_client, mock_store):
    mock_store.get_metadata.return_value = _video_meta()
    mock_store.get_range.return_value = b"2345"

    mint = art_client.post(
        "/api/v1/artifacts/art-1/playback-token",
        headers=MOCK_PRINCIPAL_HEADERS,
    )
    assert mint.status_code == 200

    response = art_client.get(
        mint.json()["stream_url"],
        headers={"Range": "bytes=2-5"},
    )
    assert response.status_code == 206
    assert response.content == b"2345"
    assert response.headers.get("content-range") == "bytes 2-5/10"
    mock_store.get_range.assert_called_once()


def test_playback_token_requires_accessible_artifact(art_client, mock_store):
    mock_store.get_metadata.return_value = None
    response = art_client.post(
        "/api/v1/artifacts/missing/playback-token",
        headers=MOCK_PRINCIPAL_HEADERS,
    )
    assert response.status_code == 404


def test_stream_rejects_invalid_token(art_client, mock_store):
    response = art_client.get("/api/v1/artifacts/art-1/stream", params={"token": "garbage"})
    assert response.status_code == 401
    mock_store.get.assert_not_called()


def test_stream_rejects_token_for_other_artifact(art_client, mock_store):
    mock_store.get_metadata.return_value = _video_meta()
    mint = art_client.post(
        "/api/v1/artifacts/art-1/playback-token",
        headers=MOCK_PRINCIPAL_HEADERS,
    )
    token = mint.json()["token"]

    response = art_client.get("/api/v1/artifacts/art-2/stream", params={"token": token})
    assert response.status_code == 401
    mock_store.get.assert_not_called()


def test_upload_video_rejects_oversized_payload(art_client, mock_store):
    oversized = b"x" * 100
    files = {"file": ("clip.mp4", oversized, "video/mp4")}

    with patch("motet.core.config.Config") as mock_config:
        cfg = MagicMock()
        cfg.artifact_max_video_bytes = 50
        mock_config.return_value = cfg
        response = art_client.post(
            "/api/v1/artifacts",
            headers=MOCK_PRINCIPAL_HEADERS,
            files=files,
            params={"kind": "user_upload"},
        )

    assert response.status_code == 413
    mock_store.put.assert_not_called()


def test_indexing_status_rejects_more_than_eighty_ids(art_client, mock_store):
    params = [("artifact_id", str(i)) for i in range(81)]
    response = art_client.get(
        "/api/v1/artifacts/indexing-status",
        headers=MOCK_PRINCIPAL_HEADERS,
        params=params,
    )
    assert response.status_code == 400
    assert "80" in response.json()["detail"]
    mock_store.get_metadata.assert_not_called()


def test_indexing_status_requires_admin_for_scope_override(art_client, mock_store):
    response = art_client.get(
        "/api/v1/artifacts/indexing-status",
        headers=MOCK_PRINCIPAL_HEADERS,
        params={"artifact_id": "a1", "tenant_id": "other-tenant"},
    )
    assert response.status_code == 403
    mock_store.get_metadata.assert_not_called()


def test_indexing_status_empty_query_returns_empty_items(art_client, mock_store):
    with _patch_artifact_rag_config(True):
        response = art_client.get(
            "/api/v1/artifacts/indexing-status",
            headers=MOCK_PRINCIPAL_HEADERS,
        )
    assert response.status_code == 200
    assert response.json() == {"items": []}


def test_indexing_status_skips_unknown_artifact_ids(art_client, mock_store):
    mock_store.get_metadata.return_value = None
    with _patch_artifact_rag_config(True):
        response = art_client.get(
            "/api/v1/artifacts/indexing-status",
            headers=MOCK_PRINCIPAL_HEADERS,
            params={"artifact_id": "missing"},
        )
    assert response.status_code == 200
    assert response.json() == {"items": []}


def test_indexing_status_deduplicates_ids(art_client, mock_store):
    src = _artifact_meta(id_="src-1", kind=ArtifactKind.USER_UPLOAD)
    derived = _artifact_meta(
        id_="der-1",
        kind=ArtifactKind.DERIVED_TEXT,
        source_artifact_id="src-1",
    )

    def _gm(aid, **kwargs):
        if aid == "src-1":
            return src
        return None

    mock_store.get_metadata.side_effect = _gm
    mock_store.list.return_value = [derived]

    with _patch_artifact_rag_config(True), _patch_chunk_repo_count(2):
        response = art_client.get(
            "/api/v1/artifacts/indexing-status",
            headers=MOCK_PRINCIPAL_HEADERS,
            params=[("artifact_id", "src-1"), ("artifact_id", "src-1")],
        )
    assert response.status_code == 200
    items = response.json()["items"]
    assert len(items) == 1
    assert items[0]["artifact_id"] == "src-1"
    assert items[0]["summary"] == "indexed"
    assert items[0]["total_chunks_indexed"] == 2


def test_indexing_status_chooses_newest_derived_text_deterministically(art_client, mock_store):
    src = _artifact_meta(id_="src-1", kind=ArtifactKind.USER_UPLOAD)
    old_derived = _artifact_meta(
        id_="der-old",
        kind=ArtifactKind.DERIVED_TEXT,
        source_artifact_id="src-1",
        created_at=100.0,
    )
    new_derived = _artifact_meta(
        id_="der-new",
        kind=ArtifactKind.DERIVED_TEXT,
        source_artifact_id="src-1",
        created_at=200.0,
    )
    mock_store.get_metadata.return_value = src
    mock_store.list.return_value = [old_derived, new_derived]

    with _patch_artifact_rag_config(True), _patch_chunk_repo_count(0):
        response = art_client.get(
            "/api/v1/artifacts/indexing-status",
            headers=MOCK_PRINCIPAL_HEADERS,
            params={"artifact_id": "src-1"},
        )

    assert response.status_code == 200
    item = response.json()["items"][0]
    assert item["derived_sets"] == []
    assert item["summary"] == "ready_not_indexed"


def test_indexing_status_reports_index_unavailable_on_chunk_count_error(art_client, mock_store):
    src = _artifact_meta(id_="src-1", kind=ArtifactKind.USER_UPLOAD)
    derived = _artifact_meta(
        id_="der-1",
        kind=ArtifactKind.DERIVED_TEXT,
        source_artifact_id="src-1",
    )
    mock_store.get_metadata.return_value = src
    mock_store.list.return_value = [derived]

    with _patch_artifact_rag_config(True), _patch_chunk_repo_error(RuntimeError("scan failed")):
        response = art_client.get(
            "/api/v1/artifacts/indexing-status",
            headers=MOCK_PRINCIPAL_HEADERS,
            params={"artifact_id": "src-1"},
        )

    assert response.status_code == 200
    item = response.json()["items"][0]
    assert item["summary"] == "index_unavailable"
    assert item["total_chunks_indexed"] == 0
    assert "scan failed" in item["detail"]


def test_indexing_status_user_upload_ready_when_not_indexed(art_client, mock_store):
    src = _artifact_meta(id_="src-1", kind=ArtifactKind.USER_UPLOAD)
    mock_store.get_metadata.return_value = src
    mock_store.list.return_value = []

    with _patch_artifact_rag_config(True), _patch_chunk_repo_count(0):
        response = art_client.get(
            "/api/v1/artifacts/indexing-status",
            headers=MOCK_PRINCIPAL_HEADERS,
            params={"artifact_id": "src-1"},
        )
    assert response.status_code == 200
    item = response.json()["items"][0]
    assert item["summary"] == "ready_not_indexed"


def test_indexing_status_reports_prep_running_from_metadata(art_client, mock_store):
    src = _artifact_meta(
        id_="src-1",
        kind=ArtifactKind.USER_UPLOAD,
        metadata={
            "prep_strategy_versions": {"text_default": "1.0.0"},
            "prep_state_by_strategy": {"text_default": "prep_running"},
        },
    )
    mock_store.get_metadata.return_value = src
    mock_store.list.return_value = []

    with _patch_artifact_rag_config(True), _patch_chunk_repo_count(0):
        response = art_client.get(
            "/api/v1/artifacts/indexing-status",
            headers=MOCK_PRINCIPAL_HEADERS,
            params={"artifact_id": "src-1"},
        )
    assert response.status_code == 200
    item = response.json()["items"][0]
    assert item["summary"] == "prep_running"
    assert item["derived_sets"][0]["strategy_id"] == "text_default"
    assert item["derived_sets"][0]["chunks_indexed"] == 0


def test_reindex_returns_503_when_feature_disabled(art_client, mock_store):
    with _patch_artifact_rag_config(False):
        response = art_client.post(
            "/api/v1/artifacts/src-1/reindex",
            headers=MOCK_PRINCIPAL_HEADERS,
        )
    assert response.status_code == 503
    mock_store.get_metadata.assert_not_called()


def test_reindex_returns_404_when_missing(art_client, mock_store):
    mock_store.get_metadata.return_value = None
    with _patch_artifact_rag_config(True):
        response = art_client.post(
            "/api/v1/artifacts/nope/reindex",
            headers=MOCK_PRINCIPAL_HEADERS,
        )
    assert response.status_code == 404


def test_reindex_returns_400_for_unsupported_kind(art_client, mock_store):
    meta = _artifact_meta(id_="ocr-1", kind=ArtifactKind.DERIVED_OCR)
    mock_store.get_metadata.return_value = meta
    with _patch_artifact_rag_config(True):
        response = art_client.post(
            "/api/v1/artifacts/ocr-1/reindex",
            headers=MOCK_PRINCIPAL_HEADERS,
        )
    assert response.status_code == 400
    assert "cannot be prepared/indexed" in response.json()["detail"].lower()


def test_reindex_queues_source_when_no_derived_artifact(art_client, mock_store):
    src = _artifact_meta(id_="src-1", kind=ArtifactKind.USER_UPLOAD)
    mock_store.get_metadata.return_value = src
    mock_store.list.return_value = []

    fake_reg = MagicMock()
    fake_reg.data_class = PrepareArtifactIndexData
    fake_reg.implementation = lambda **kwargs: MagicMock(name="constructed_command")

    with (
        _patch_artifact_rag_config(True),
        patch(
            "motet.core.commands.command_type_registry.command_type_registry.get",
            return_value=fake_reg,
        ),
        patch("motet.interfaces.api.v1.artifacts.asyncio.create_task") as create_task,
    ):
        create_task.side_effect = lambda coro: coro.close()
        response = art_client.post(
            "/api/v1/artifacts/src-1/reindex",
            headers=MOCK_PRINCIPAL_HEADERS,
        )
    assert response.status_code == 200
    assert response.json()["derived_artifact_ids"] == []


def test_reindex_returns_500_when_command_missing(art_client, mock_store):
    src = _artifact_meta(id_="src-1", kind=ArtifactKind.USER_UPLOAD)
    derived = _artifact_meta(
        id_="der-1",
        kind=ArtifactKind.DERIVED_TEXT,
        source_artifact_id="src-1",
    )
    mock_store.get_metadata.return_value = src
    mock_store.list.return_value = [derived]

    fake_reg = MagicMock()
    fake_reg.data_class = None
    fake_reg.implementation = MagicMock()

    with (
        _patch_artifact_rag_config(True),
        patch(
            "motet.core.commands.command_type_registry.command_type_registry.get",
            return_value=fake_reg,
        ),
    ):
        response = art_client.post(
            "/api/v1/artifacts/src-1/reindex",
            headers=MOCK_PRINCIPAL_HEADERS,
        )
    assert response.status_code == 500


def test_reindex_success(art_client, mock_store):
    src = _artifact_meta(
        id_="src-1",
        kind=ArtifactKind.USER_UPLOAD,
        metadata={"conversation_id": "conv-9"},
    )
    derived = _artifact_meta(
        id_="der-1",
        kind=ArtifactKind.DERIVED_TEXT,
        source_artifact_id="src-1",
    )

    mock_store.get_metadata.return_value = src
    mock_store.list.return_value = [derived]

    fake_reg = MagicMock()
    fake_reg.data_class = PrepareArtifactIndexData
    fake_reg.implementation = lambda **kwargs: MagicMock(name="constructed_command")

    exec_result = {"status": "success", "data": {"total_chunks_indexed": 3, "cache_hit": True}}

    with (
        _patch_artifact_rag_config(True),
        patch(
            "motet.core.commands.command_type_registry.command_type_registry.get",
            return_value=fake_reg,
        ),
        patch(
            "motet.core.workers.global_invoker.execute_command",
            return_value=exec_result,
        ),
    ):
        response = art_client.post(
            "/api/v1/artifacts/src-1/reindex",
            headers=MOCK_PRINCIPAL_HEADERS,
            params={"wait": "true"},
        )

    assert response.status_code == 200
    body = response.json()
    assert body["command_type"] == "core.prepare_artifact_index"
    assert body["status"] == "success"
    assert body["cache_hit"] is True
    assert body["result"] == exec_result
    assert "task_id" in body and body["task_id"]


def test_reindex_uses_newest_derived_text(art_client, mock_store):
    src = _artifact_meta(id_="src-1", kind=ArtifactKind.USER_UPLOAD)
    old_derived = _artifact_meta(
        id_="der-old",
        kind=ArtifactKind.DERIVED_TEXT,
        source_artifact_id="src-1",
        created_at=100.0,
    )
    new_derived = _artifact_meta(
        id_="der-new",
        kind=ArtifactKind.DERIVED_TEXT,
        source_artifact_id="src-1",
        created_at=200.0,
    )
    mock_store.get_metadata.return_value = src
    mock_store.list.return_value = [old_derived, new_derived]

    captured_data = []

    def _fake_impl(**kwargs):
        captured_data.append(kwargs["data"])
        return MagicMock(name="constructed_command")

    fake_reg = MagicMock()
    fake_reg.data_class = PrepareArtifactIndexData
    fake_reg.implementation = _fake_impl

    with (
        _patch_artifact_rag_config(True),
        patch(
            "motet.core.commands.command_type_registry.command_type_registry.get",
            return_value=fake_reg,
        ),
        patch(
            "motet.core.workers.global_invoker.execute_command",
            return_value={"status": "success", "data": {"total_chunks_indexed": 1}},
        ),
    ):
        response = art_client.post(
            "/api/v1/artifacts/src-1/reindex",
            headers=MOCK_PRINCIPAL_HEADERS,
            params={"wait": "true"},
        )

    assert response.status_code == 200
    assert captured_data[0].derived_artifact_id == "der-new"


def test_reindex_docx_passes_resolved_derived_to_prepare_command(art_client, mock_store):
    """Reindex resolves newest derived text id; prepare_artifact_index routes to source DOCX."""

    src = _artifact_meta(
        id_="src-1",
        kind=ArtifactKind.USER_UPLOAD,
        content_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        metadata={"filename": "structured-plan.docx"},
    )
    derived = _artifact_meta(
        id_="der-new",
        kind=ArtifactKind.DERIVED_TEXT,
        source_artifact_id="src-1",
        created_at=200.0,
    )
    mock_store.get_metadata.return_value = src
    mock_store.list.return_value = [derived]

    captured_data = []

    def _fake_impl(**kwargs):
        captured_data.append(kwargs["data"])
        return MagicMock(name="constructed_command")

    fake_reg = MagicMock()
    fake_reg.data_class = PrepareArtifactIndexData
    fake_reg.implementation = _fake_impl

    with (
        _patch_artifact_rag_config(True),
        patch(
            "motet.core.commands.command_type_registry.command_type_registry.get",
            return_value=fake_reg,
        ),
        patch(
            "motet.core.workers.global_invoker.execute_command",
            return_value={"status": "success", "data": {"total_chunks_indexed": 1}},
        ),
    ):
        response = art_client.post(
            "/api/v1/artifacts/src-1/reindex",
            headers=MOCK_PRINCIPAL_HEADERS,
            params={"wait": "true"},
        )

    assert response.status_code == 200
    assert captured_data[0].source_artifact_id == "src-1"
    assert captured_data[0].derived_artifact_id == "der-new"


def test_reindex_defaults_to_queued_background_job(art_client, mock_store):
    src = _artifact_meta(id_="src-1", kind=ArtifactKind.USER_UPLOAD)
    derived = _artifact_meta(
        id_="der-1",
        kind=ArtifactKind.DERIVED_TEXT,
        source_artifact_id="src-1",
    )
    mock_store.get_metadata.return_value = src
    mock_store.list.return_value = [derived]

    fake_reg = MagicMock()
    fake_reg.data_class = PrepareArtifactIndexData
    fake_reg.implementation = lambda **kwargs: MagicMock(name="constructed_command")

    with (
        _patch_artifact_rag_config(True),
        patch(
            "motet.core.commands.command_type_registry.command_type_registry.get",
            return_value=fake_reg,
        ),
        patch("motet.interfaces.api.v1.artifacts.asyncio.create_task") as create_task,
    ):
        create_task.side_effect = lambda coro: coro.close()
        response = art_client.post(
            "/api/v1/artifacts/src-1/reindex",
            headers=MOCK_PRINCIPAL_HEADERS,
        )

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "queued"
    assert body["result"] is None
    create_task.assert_called_once()


def test_reindex_returns_409_when_indexing_disabled(art_client, mock_store):
    src = _artifact_meta(
        id_="src-1",
        kind=ArtifactKind.USER_UPLOAD,
        metadata={"artifact_indexing_enabled": False},
    )
    derived = _artifact_meta(
        id_="der-1",
        kind=ArtifactKind.DERIVED_TEXT,
        source_artifact_id="src-1",
    )
    mock_store.get_metadata.return_value = src
    mock_store.list.return_value = [derived]

    with _patch_artifact_rag_config(True):
        response = art_client.post(
            "/api/v1/artifacts/src-1/reindex",
            headers=MOCK_PRINCIPAL_HEADERS,
        )

    assert response.status_code == 409


def test_update_artifact_indexing_policy_updates_source_metadata(art_client, mock_store):
    src = _artifact_meta(id_="src-1", kind=ArtifactKind.USER_UPLOAD)
    updated = _artifact_meta(
        id_="src-1",
        kind=ArtifactKind.USER_UPLOAD,
        metadata={"artifact_indexing_enabled": False, "indexing_enabled": False},
    )
    mock_store.get_metadata.return_value = src
    mock_store.list.return_value = []
    mock_store.update_metadata.return_value = updated

    with _patch_chunk_repo_count(0) as repo_cls:
        response = art_client.patch(
            "/api/v1/artifacts/src-1/indexing-policy",
            headers=MOCK_PRINCIPAL_HEADERS,
            json={"indexing_enabled": False},
        )

    assert response.status_code == 200
    body = response.json()
    assert body["source_artifact_id"] == "src-1"
    assert body["indexing_enabled"] is False
    mock_store.update_metadata.assert_called_once()
    assert mock_store.update_metadata.call_args.args[0] == "src-1"
    assert mock_store.update_metadata.call_args.args[1]["artifact_indexing_enabled"] is False
    repo_cls.return_value.delete_source_chunks.assert_called_once()


def test_indexing_status_reports_disabled_policy(art_client, mock_store):
    src = _artifact_meta(
        id_="src-1",
        kind=ArtifactKind.USER_UPLOAD,
        metadata={"artifact_indexing_enabled": False},
    )
    derived = _artifact_meta(
        id_="der-1",
        kind=ArtifactKind.DERIVED_TEXT,
        source_artifact_id="src-1",
    )
    mock_store.get_metadata.return_value = src
    mock_store.list.return_value = [derived]

    with _patch_artifact_rag_config(True), _patch_chunk_repo_count(2):
        response = art_client.get(
            "/api/v1/artifacts/indexing-status",
            headers=MOCK_PRINCIPAL_HEADERS,
            params={"artifact_id": "src-1"},
        )

    assert response.status_code == 200
    item = response.json()["items"][0]
    assert item["indexing_enabled"] is False
    assert item["summary"] == "indexing_disabled"
    assert item["total_chunks_indexed"] == 2


def test_list_artifacts_contains_query(art_client, mock_store):
    mock_store.list.return_value = [
        _artifact_meta(id_="art-1", kind=ArtifactKind.USER_UPLOAD, metadata={"filename": "refunds.pdf"}),
        _artifact_meta(id_="art-2", kind=ArtifactKind.USER_UPLOAD, metadata={"filename": "notes.txt"}),
        _artifact_meta(
            id_="art-3",
            kind=ArtifactKind.TOOL_ARTIFACT,
            metadata={"filename": "refund-report.json", "artifact_tags": ["billing"]},
        ),
    ]

    response = art_client.get(
        "/api/v1/artifacts",
        headers=MOCK_PRINCIPAL_HEADERS,
        params={"q": "refund"},
    )

    assert response.status_code == 200
    body = response.json()
    assert [item["id"] for item in body["items"]] == ["art-1", "art-3"]
    assert body["total"] == 2
    assert mock_store.list.call_args.kwargs["limit"] == 500
    assert mock_store.list.call_args.kwargs["offset"] == 0


def test_search_artifacts_disabled(art_client, mock_store):
    with _patch_artifact_rag_config(False):
        response = art_client.get(
            "/api/v1/artifacts/search",
            headers=MOCK_PRINCIPAL_HEADERS,
            params={"q": "refunds"},
        )

    assert response.status_code == 200
    body = response.json()
    assert body["skipped"] is True
    assert body["reason"] == "artifact_rag_disabled"
    assert body["items"] == []


def test_search_artifacts_semantic(art_client, mock_store):
    src = _artifact_meta(
        id_="src-1",
        kind=ArtifactKind.USER_UPLOAD,
        metadata={"filename": "refunds.pdf"},
    )
    mock_store.get_metadata.return_value = src

    with _patch_artifact_rag_config(True), patch("motet.core.workers.global_invoker") as mock_invoker:
        mock_invoker.execute_command.return_value = {
            "status": "completed",
            "result": {
                "status": "success",
                "data": {
                    "chunks": [
                        {
                            "source_artifact_id": "src-1",
                            "filename": "refunds.pdf",
                            "content_text": "Refunds are issued within 14 days.",
                            "similarity": 0.91,
                            "hybrid_score": 0.88,
                            "lexical_score": 0.4,
                            "chunk_index": 0,
                        },
                        {
                            "source_artifact_id": "src-1",
                            "filename": "refunds.pdf",
                            "content_text": "Contact support for refund status.",
                            "similarity": 0.7,
                            "hybrid_score": 0.6,
                            "chunk_index": 1,
                        },
                    ],
                    "chunk_count": 2,
                    "hybrid_enabled": True,
                },
            },
        }
        response = art_client.get(
            "/api/v1/artifacts/search",
            headers=MOCK_PRINCIPAL_HEADERS,
            params={"q": "refund policy"},
        )

    assert response.status_code == 200
    body = response.json()
    assert body["skipped"] is False
    assert body["scope"] == "principal"
    assert body["chunk_count"] == 2
    assert len(body["items"]) == 1
    hit = body["items"][0]
    assert hit["artifact_id"] == "src-1"
    assert hit["score"] == 0.88
    assert hit["chunk_count"] == 2
    assert "Refunds are issued" in hit["snippet"]
    assert hit["artifact"]["id"] == "src-1"
    assert hit["filename"] == "refunds.pdf"


def test_search_artifacts_admin_scope_uses_project(art_client, mock_store):
    mock_store.get_metadata.return_value = None

    with _patch_artifact_rag_config(True), patch("motet.core.workers.global_invoker") as mock_invoker:
        mock_invoker.execute_command.return_value = {
            "status": "completed",
            "result": {
                "status": "success",
                "data": {"chunks": [], "chunk_count": 0, "hybrid_enabled": True},
            },
        }
        response = art_client.get(
            "/api/v1/artifacts/search",
            headers=MOCK_ADMIN_HEADERS,
            params={"q": "policy", "tenant_id": "selected-tenant", "project_id": "selected-project"},
        )

    assert response.status_code == 200
    assert response.json()["scope"] == "project"
    mock_invoker.execute_command.assert_called_once()


def test_search_artifacts_scope_override_requires_admin(art_client, mock_store):
    with _patch_artifact_rag_config(True):
        response = art_client.get(
            "/api/v1/artifacts/search",
            headers=MOCK_PRINCIPAL_HEADERS,
            params={"q": "policy", "tenant_id": "selected-tenant"},
        )

    assert response.status_code == 403


def test_search_artifacts_conversation_scope_requires_id(art_client, mock_store):
    with _patch_artifact_rag_config(True):
        response = art_client.get(
            "/api/v1/artifacts/search",
            headers=MOCK_PRINCIPAL_HEADERS,
            params={"q": "policy", "scope": "conversation"},
        )

    assert response.status_code == 400
