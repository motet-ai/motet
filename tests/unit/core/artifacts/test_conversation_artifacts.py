"""
Motet - A conversation's artifacts

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-29

Description:
    The conversation and kind index on both artifact stores (Redis, S3):
    ``list(kind=..., conversation_id=...)`` finds a conversation's artifact
    even when newer artifacts of that kind belong to other conversations,
    and a delete takes the artifact out of it. ``delete_conversation_artifacts``
    deletes what a conversation stored for its turns (tool arguments, tool
    results that are not files) and, only when asked, the files it made
    (generated images, screenshots, files tools wrote, and what was derived
    from them); it leaves the person's uploads and other conversations'
    artifacts. ``delete_chat_files`` deletes every file the person's chats
    made and nothing else; ``delete_person_files`` deletes those and the
    person's uploads, and leaves the turns' stored tool data. A share puts a file in the project's shared set
    (``list_shared``); unsharing or deleting it takes it out.

Dependencies:
    - pytest; tests.fixtures.memory_redis.MemoryRedis
    - the store builders of the Redis source-index and S3 store tests
    - motet.core.artifacts.deletion: system under test

Usage:
    pytest tests/unit/core/artifacts/test_conversation_artifacts.py -q
"""

from __future__ import annotations

from typing import Any, Dict

import pytest

from motet.core.artifacts.deletion import delete_chat_files, delete_conversation_artifacts, delete_person_files
from motet.core.artifacts.types import ArtifactKind
from tests.fixtures.memory_redis import MemoryRedis
from tests.unit.core.artifacts.test_redis_artifact_store_source_index import _make_store as _redis_store
from tests.unit.core.artifacts.test_s3_artifact_store import FakeRedis, FakeS3Client
from tests.unit.core.artifacts.test_s3_artifact_store import _make_store as _s3_store

OWNER: Dict[str, str] = {"tenant_id": "tenant-a", "principal_id": "principal-1", "project_id": "default"}


@pytest.fixture(params=["redis", "s3"])
def store(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr("motet.core.rag.repository.drop_artifact_chunks", lambda *_a, **_k: None)
    if request.param == "redis":
        return _redis_store(monkeypatch, MemoryRedis())
    return _s3_store(FakeRedis(), FakeS3Client())


def _put(store: Any, kind: ArtifactKind, conversation_id: str = "", **kwargs: Any) -> str:
    metadata = {"conversation_id": conversation_id} if conversation_id else {}
    return store.put(payload="x", content_type=kwargs.pop("content_type", "application/json"), kind=kind,
                     metadata=metadata, **kwargs, **OWNER)


def test_a_conversations_artifact_is_listed_past_newer_ones_of_other_conversations(store: Any) -> None:
    mine = _put(store, ArtifactKind.TOOL_ARTIFACT, "c-1")
    _put(store, ArtifactKind.TOOL_ARTIFACT, "c-2")
    listed = store.list(kind=ArtifactKind.TOOL_ARTIFACT, conversation_id="c-1", limit=1, **OWNER)
    assert [m.id for m in listed] == [mine]

    assert store.delete(mine, **OWNER) is True
    assert store.list(kind=ArtifactKind.TOOL_ARTIFACT, conversation_id="c-1", **OWNER) == []


def _conversation(store: Any) -> Dict[str, str]:
    """One conversation's artifacts of every kind, an upload in it and another conversation's result."""
    return {
        "result": _put(store, ArtifactKind.TOOL_ARTIFACT, "c-1"),
        "arguments": _put(store, ArtifactKind.TOOL_ARGUMENTS, "c-1"),
        "image": (image := _put(store, ArtifactKind.GENERATED_IMAGE, "c-1", content_type="image/png")),
        "thumb": _put(store, ArtifactKind.DERIVED_IMAGE_THUMB, source_artifact_id=image, content_type="image/png"),
        "upload": _put(store, ArtifactKind.USER_UPLOAD, "c-1", content_type="application/pdf"),
        "other": _put(store, ArtifactKind.TOOL_ARTIFACT, "c-2"),
    }


def _left(store: Any) -> list:
    return sorted(m.id for m in store.list(limit=50, **OWNER))


def test_deleting_a_conversation_keeps_the_files_it_made_uploads_and_other_conversations(store: Any) -> None:
    made = _conversation(store)

    assert delete_conversation_artifacts(store, conversation_id="c-1", **OWNER) == (2, 0)
    assert _left(store) == sorted([made["image"], made["thumb"], made["upload"], made["other"]])


def test_deleting_a_conversation_with_its_files_deletes_them_and_what_was_derived(store: Any) -> None:
    made = _conversation(store)

    assert delete_conversation_artifacts(store, conversation_id="c-1", files=True, **OWNER) == (4, 0)
    assert _left(store) == sorted([made["upload"], made["other"]])


def test_deleting_the_chat_files_deletes_every_chats_files_and_nothing_else(store: Any) -> None:
    made = _conversation(store)
    written = _put(store, ArtifactKind.TOOL_ARTIFACT, "c-2", content_type="text/plain")
    store.update_metadata(written, {"path": "out/report.txt"}, **OWNER)

    assert delete_chat_files(store, **OWNER) == (3, 0)
    assert _left(store) == sorted([made["result"], made["arguments"], made["upload"], made["other"]])


def test_deleting_the_persons_files_deletes_uploads_and_chat_files_not_the_turns_data(store: Any) -> None:
    made = _conversation(store)

    assert delete_person_files(store, **OWNER) == (3, 0)
    assert _left(store) == sorted([made["result"], made["arguments"], made["other"]])


def test_a_share_puts_a_file_in_the_projects_shared_set_and_unsharing_or_deleting_takes_it_out(store: Any) -> None:
    project = {"tenant_id": OWNER["tenant_id"], "project_id": OWNER["project_id"]}
    image = _put(store, ArtifactKind.GENERATED_IMAGE, "c-1", content_type="image/png")
    upload = _put(store, ArtifactKind.USER_UPLOAD, content_type="application/pdf")
    for artifact_id in (image, upload):
        store.set_project_share(artifact_id, {"by": OWNER["principal_id"], "at": 1}, **project)
    assert {m.id for m in store.list_shared(**project)} == {image, upload}

    store.set_project_share(upload, None, **project)
    assert [m.id for m in store.list_shared(**project)] == [image]

    assert store.delete(image, **OWNER) is True
    assert store.list_shared(**project) == []
