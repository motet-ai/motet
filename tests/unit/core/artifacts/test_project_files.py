"""
Motet - Project files tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-29

Description:
    A file is private until shared on purpose. No ordinary metadata write
    (an upload's metadata, a metadata patch) can set the share mark; only
    ``set_project_share`` writes it. ``set_shared`` records the action,
    writes the source's mark and its chunks'; a derived artifact shares its
    source. ``may_share`` follows the project's setting; ``readable_source``
    lets a person read their own files and the project's shared ones. A
    file a chat made (a generated image) can be shared and is then a
    colleague's project file; a turn's stored tool data never can be.
    ``readable_payload`` reads a payload on the same rule: the person's own,
    or another person's once it is shared. A text file a tool wrote in a
    chat is searchable while shared: unsharing drops its chunks, and the
    index run a share starts (``shared_file_index_command``) runs as its
    owner, only for such a file and only with artifact RAG on.

Dependencies:
    - tests.fixtures.memory_redis.MemoryRedis: in-memory Redis
    - motet.core.artifacts.redis_artifact_store: the real store
    - motet.core.artifacts.project_files: system under test

Usage:
    pytest tests/unit/core/artifacts/test_project_files.py -q
"""

from __future__ import annotations

from typing import Any, List

import pytest

from motet.core.artifacts import project_files
from motet.core.artifacts.types import PROJECT_SHARE_KEY, ArtifactKind
from motet.core.tenancy.project_sharing import ProjectSharing, may_share
from tests.fixtures.memory_redis import MemoryRedis
from tests.unit.core.artifacts.test_redis_artifact_store_encryption import _make_store

T, P = "acme", "default"


def _upload(store: Any, owner: str, **metadata: Any) -> str:
    return store.put(payload=b"handbook text", content_type="text/plain", kind=ArtifactKind.USER_UPLOAD,
                     metadata={"filename": "handbook.txt", **metadata}, tenant_id=T, principal_id=owner, project_id=P)


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> Any:
    return _make_store(monkeypatch, MemoryRedis())


@pytest.fixture
def chunk_marks(monkeypatch: pytest.MonkeyPatch) -> List[tuple]:
    marks: List[tuple] = []

    class _Repo:
        def set_source_shared(self, *, tenant_id: str, source_artifact_id: str, shared: bool) -> int:
            marks.append((tenant_id, source_artifact_id, shared))
            return 3

    monkeypatch.setattr("motet.core.rag.repository.ArtifactChunkRepository", lambda: _Repo())
    return marks


@pytest.fixture
def audit(monkeypatch: pytest.MonkeyPatch) -> List[tuple]:
    rows: List[tuple] = []
    monkeypatch.setattr("motet.core.audit.events.record_share_action",
                        lambda action, **kw: rows.append((action, kw["subject_id"], kw["actor_id"])))
    return rows


def test_no_ordinary_metadata_write_can_share_a_file(store: Any) -> None:
    aid = _upload(store, "ada", **{PROJECT_SHARE_KEY: {"by": "ada", "at": 1}})
    assert PROJECT_SHARE_KEY not in store.get_metadata(aid, tenant_id=T, principal_id="ada", project_id=P).metadata

    store.update_metadata(aid, {PROJECT_SHARE_KEY: {"by": "ada", "at": 1}, "note": "kept"},
                          tenant_id=T, principal_id="ada", project_id=P)
    meta = store.get_metadata(aid, tenant_id=T, principal_id="ada", project_id=P)
    assert PROJECT_SHARE_KEY not in meta.metadata and meta.metadata["note"] == "kept"


def test_set_shared_records_then_marks_the_source_and_its_chunks(store: Any, chunk_marks: list, audit: list) -> None:
    aid = _upload(store, "ada")
    derived = store.put(payload="handbook text", content_type="text/plain", kind=ArtifactKind.DERIVED_TEXT,
                        source_artifact_id=aid, tenant_id=T, principal_id="ada", project_id=P)

    project_files.set_shared(store, tenant_id=T, project_id=P, artifact_id=derived, actor_id="ada", shared=True)

    meta = store.get_metadata(aid, tenant_id=T, principal_id="ada", project_id=P)
    assert project_files.share_of(meta)["by"] == "ada"
    assert chunk_marks == [(T, aid, True)] and audit == [("artifact.shared", aid, "ada")]

    project_files.set_shared(store, tenant_id=T, project_id=P, artifact_id=aid, actor_id="ada", shared=False)
    assert project_files.share_of(store.get_metadata(aid, tenant_id=T, principal_id="ada", project_id=P)) is None
    assert chunk_marks[-1] == (T, aid, False) and audit[-1] == ("artifact.unshared", aid, "ada")


def test_a_person_reads_their_own_files_and_the_projects_shared_ones_only(store: Any, chunk_marks: list,
                                                                        audit: list) -> None:
    mine, theirs = _upload(store, "ada"), _upload(store, "bob")
    assert project_files.readable_source(store, mine, tenant_id=T, project_id=P, principal_id="ada")[1] is False
    assert project_files.readable_source(store, theirs, tenant_id=T, project_id=P, principal_id="ada") is None

    project_files.set_shared(store, tenant_id=T, project_id=P, artifact_id=theirs, actor_id="bob", shared=True)

    source, shared = project_files.readable_source(store, theirs, tenant_id=T, project_id=P, principal_id="ada")
    assert source.id == theirs and shared is True


def test_who_may_share_follows_the_projects_setting() -> None:
    assert may_share(ProjectSharing.MEMBERS, is_owner=True, is_admin=False)
    assert not may_share(ProjectSharing.MEMBERS, is_owner=False, is_admin=True)  # never another's file
    assert not may_share(ProjectSharing.ADMINS, is_owner=True, is_admin=False)
    assert may_share(ProjectSharing.ADMINS, is_owner=True, is_admin=True)
    assert not may_share(ProjectSharing.OFF, is_owner=True, is_admin=True)
    assert not may_share(None, is_owner=True, is_admin=True)  # the setting could not be read
    assert project_files.may_unshare(is_owner=False, is_admin=True) and project_files.may_unshare(
        is_owner=True, is_admin=False)
    assert not project_files.may_unshare(is_owner=False, is_admin=False)


def test_sharing_a_file_outside_the_project_is_refused(store: Any, chunk_marks: list, audit: list) -> None:
    with pytest.raises(project_files.FileShareError) as exc:
        project_files.set_shared(store, tenant_id=T, project_id=P, artifact_id="missing", actor_id="ada", shared=True)
    assert exc.value.code == "not_found" and chunk_marks == [] and audit == []


def _run_share(monkeypatch: pytest.MonkeyPatch, store: Any, *, caller: str, artifact_id: str, shared: bool,
               setting: Any) -> Any:
    from types import SimpleNamespace

    from motet.core.commands.builtin import artifacts as artifact_commands
    from motet.core.commands.command_data_classes import ArtifactShareData

    ctx = SimpleNamespace(tenant_id=T, project_id=P, principal_id=caller, command_id="cmd-1")
    monkeypatch.setattr(artifact_commands, "get_motet_context", lambda: ctx)
    monkeypatch.setattr("motet.core.artifacts.get_artifact_store", lambda: store)
    monkeypatch.setattr("motet.core.tenancy.project_sharing.projected_sharing", lambda *_a: setting)
    body = getattr(artifact_commands.artifact_share, "__wrapped__", artifact_commands.artifact_share)
    return body(ArtifactShareData(artifact_id=artifact_id, shared=shared))


def test_the_share_command_shares_the_callers_own_file_when_members_may(monkeypatch: pytest.MonkeyPatch, store: Any,
                                                                       chunk_marks: list, audit: list) -> None:
    aid = _upload(store, "ada")

    assert _run_share(monkeypatch, store, caller="ada", artifact_id=aid, shared=True,
                      setting=ProjectSharing.MEMBERS) == {"artifact_id": aid, "shared": True}
    assert audit == [("artifact.shared", aid, "ada")]

    with pytest.raises(PermissionError):  # someone else's file
        _run_share(monkeypatch, store, caller="bob", artifact_id=aid, shared=False, setting=ProjectSharing.MEMBERS)
    with pytest.raises(PermissionError):  # admins only: a bundle or member cannot share
        _run_share(monkeypatch, store, caller="ada", artifact_id=aid, shared=True, setting=ProjectSharing.ADMINS)
    with pytest.raises(RuntimeError):  # the setting is not projected yet
        _run_share(monkeypatch, store, caller="ada", artifact_id=aid, shared=True, setting=None)
    assert _run_share(monkeypatch, store, caller="ada", artifact_id=aid, shared=False,
                      setting=ProjectSharing.OFF)["shared"] is False  # the owner may always stop sharing


def test_usable_files_are_mine_and_the_projects_shared_ones_newest_first(
        monkeypatch: pytest.MonkeyPatch, store: Any, chunk_marks: list, audit: list) -> None:
    from types import SimpleNamespace

    monkeypatch.setattr("motet.core.rag.ArtifactChunkRepository", lambda: SimpleNamespace(
        indexed_files=lambda **_k: [], set_source_shared=lambda **_k: 1))
    mine, team, private = _upload(store, "ada"), _upload(store, "bob"), _upload(store, "bob")
    project_files.set_shared(store, tenant_id=T, project_id=P, artifact_id=team, actor_id="bob", shared=True)

    files, index_unavailable = project_files.usable_files(store, tenant_id=T, project_id=P, principal_id="ada")

    by_id = {f.meta.id: f for f in files}
    assert set(by_id) == {mine, team} and private not in by_id and index_unavailable is False
    assert by_id[mine].owned and not by_id[mine].project_file
    assert by_id[team].project_file and by_id[team].share["by"] == "bob"


def test_authorize_share_names_why_a_share_is_refused(store: Any) -> None:
    aid = _upload(store, "ada")
    refuse = lambda **kw: project_files.authorize_share(  # noqa: E731
        store, aid, tenant_id=T, project_id=P, **{"shared": True, "is_admin": False, **kw})

    assert refuse(actor_id="ada", setting=ProjectSharing.MEMBERS).id == aid
    for kw, code in ((dict(actor_id="bob", setting=ProjectSharing.MEMBERS), "forbidden"),
                     (dict(actor_id="ada", setting=ProjectSharing.OFF), "forbidden"),
                     (dict(actor_id="ada", setting=None), "setting_unknown")):
        with pytest.raises(project_files.FileShareError) as exc:
            refuse(**kw)
        assert exc.value.code == code


def _chat_image(store: Any, owner: str) -> str:
    return store.put(payload=b"png", content_type="image/png", kind=ArtifactKind.GENERATED_IMAGE,
                     metadata={"conversation_id": "c-1"}, tenant_id=T, principal_id=owner, project_id=P)


def test_a_shared_file_from_a_chat_is_a_colleagues_project_file(
        monkeypatch: pytest.MonkeyPatch, store: Any, chunk_marks: list, audit: list) -> None:
    from types import SimpleNamespace

    monkeypatch.setattr("motet.core.rag.ArtifactChunkRepository", lambda: SimpleNamespace(
        indexed_files=lambda **_k: [], set_source_shared=lambda **_k: 0))
    shared, private = _chat_image(store, "bob"), _chat_image(store, "bob")
    project_files.share(store, shared, tenant_id=T, project_id=P, actor_id="bob", shared=True,
                        setting=ProjectSharing.MEMBERS, is_admin=False)

    files, _ = project_files.usable_files(store, tenant_id=T, project_id=P, principal_id="ada")

    assert [f.meta.id for f in files] == [shared] and files[0].project_file and private not in {f.meta.id for f in files}
    assert project_files.readable_source(store, shared, tenant_id=T, project_id=P, principal_id="ada") is not None


def test_a_turns_stored_tool_data_cannot_be_shared(store: Any) -> None:
    arguments = store.put(payload="{}", content_type="application/json", kind=ArtifactKind.TOOL_ARGUMENTS,
                          metadata={"conversation_id": "c-1"}, tenant_id=T, principal_id="ada", project_id=P)

    with pytest.raises(project_files.FileShareError) as exc:
        project_files.authorize_share(store, arguments, tenant_id=T, project_id=P, actor_id="ada", shared=True,
                                      setting=ProjectSharing.MEMBERS, is_admin=False)
    assert exc.value.code == "not_shareable"


def test_a_payload_is_read_by_its_owner_and_by_colleagues_once_shared(
        store: Any, chunk_marks: list, audit: list) -> None:
    image = _chat_image(store, "bob")
    read = lambda who: project_files.readable_payload(store, image, tenant_id=T, project_id=P,  # noqa: E731
                                                      principal_id=who)

    assert read("bob") == b"png" and read("ada") is None
    project_files.share(store, image, tenant_id=T, project_id=P, actor_id="bob", shared=True,
                        setting=ProjectSharing.MEMBERS, is_admin=False)
    assert read("ada") == b"png"


def _tool_file(store: Any, owner: str, content_type: str = "text/markdown") -> str:
    aid = store.put(payload=b"# Q3 report", content_type=content_type, kind=ArtifactKind.TOOL_ARTIFACT,
                    metadata={"conversation_id": "c-7", "path": "out/report.md"}, tenant_id=T, principal_id=owner,
                    project_id=P)
    return aid


def test_only_a_text_file_a_tool_wrote_is_searchable_when_shared(store: Any) -> None:
    meta = lambda aid: store.get_metadata(aid, tenant_id=T, principal_id=None, project_id=P)  # noqa: E731
    assert project_files.searchable_when_shared(meta(_tool_file(store, "bob")))
    assert project_files.searchable_when_shared(meta(_tool_file(store, "bob", "application/json")))
    assert not project_files.searchable_when_shared(meta(_tool_file(store, "bob", "image/png")))
    assert not project_files.searchable_when_shared(meta(_chat_image(store, "bob")))
    assert not project_files.searchable_when_shared(meta(_upload(store, "bob")))


def test_unsharing_a_text_file_from_a_chat_drops_its_chunks(
        monkeypatch: pytest.MonkeyPatch, store: Any, chunk_marks: list, audit: list) -> None:
    dropped: List[tuple] = []
    monkeypatch.setattr("motet.core.rag.repository.drop_artifact_chunks",
                        lambda tenant_id, artifact_id: dropped.append((tenant_id, artifact_id)) or 4)
    report, upload = _tool_file(store, "bob"), _upload(store, "bob")
    for aid in (report, upload):
        project_files.set_shared(store, tenant_id=T, project_id=P, artifact_id=aid, actor_id="bob", shared=True)
        project_files.set_shared(store, tenant_id=T, project_id=P, artifact_id=aid, actor_id="bob", shared=False)

    assert dropped == [(T, report)]
    assert (T, upload, False) in chunk_marks and (T, report, False) not in chunk_marks


def test_a_share_indexes_a_text_file_from_a_chat_as_its_owner(monkeypatch: pytest.MonkeyPatch, store: Any) -> None:
    from types import SimpleNamespace

    from motet.core.commands.builtin.rag import shared_file_index_command

    meta = lambda aid: store.get_metadata(aid, tenant_id=T, principal_id=None, project_id=P)  # noqa: E731
    monkeypatch.setattr("motet.core.config.Config", lambda: SimpleNamespace(artifact_rag_enabled=True))
    report = meta(_tool_file(store, "bob"))

    command = shared_file_index_command(report, tenant_id=T, project_id=P)

    assert command.distributed_context.principal_id == "bob" and command.data.source_artifact_id == report.id
    assert shared_file_index_command(meta(_chat_image(store, "bob")), tenant_id=T, project_id=P) is None
    monkeypatch.setattr("motet.core.config.Config", lambda: SimpleNamespace(artifact_rag_enabled=False))
    assert shared_file_index_command(report, tenant_id=T, project_id=P) is None
