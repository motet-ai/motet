"""
Motet - Deleting a person's or a conversation's artifacts

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-29

Description:
    ``delete_principal_artifacts`` deletes every artifact one principal
    stored in a project (uploads, the artifacts derived from them, tool
    artifacts), in batches, through the store's principal scope, and counts
    what was deleted and what was not. The artifacts API's "delete all of
    mine" and an admin's deletion of all of a person's data (the privacy
    API, recorded first) both use it.

    ``delete_conversation_artifacts`` deletes what one conversation stored
    for its turns: offloaded tool-call arguments and tool results that are
    not files (the JSON a large result is kept as, a spawned agent's
    results), and the artifacts derived from them. The files it made
    (screenshots, generated images, files tools wrote: ``sources.from_chats``)
    are the person's and stay, unless ``files`` asks to delete them too.
    Files the person uploaded in it always stay. Deleting a conversation
    calls it.

    ``delete_chat_files`` deletes every file the person's chats made in the
    project (the Files panel's "From your chats"), with what was derived
    from them; uploads and the turns' stored data stay. ``delete_person_files``
    deletes every file the Files panel lists as theirs: their uploads and
    the files their chats made, each with what was derived from it; the
    turns' stored data stays (``delete_principal_artifacts`` takes that too).

Dependencies:
    - an artifact store (``ArtifactStoreProtocol``): list and delete

Usage:
    from motet.core.artifacts.deletion import delete_principal_artifacts

    deleted, failed = delete_principal_artifacts(store, tenant_id="acme", project_id="default", principal_id="u-1")
    deleted, failed = delete_conversation_artifacts(store, tenant_id="acme", project_id="default",
                                                    principal_id="u-1", conversation_id="c-1", files=True)
    deleted, failed = delete_chat_files(store, tenant_id="acme", project_id="default", principal_id="u-1")
    deleted, failed = delete_person_files(store, tenant_id="acme", project_id="default", principal_id="u-1")

Notes:
    - A delete that fails is counted and the batch goes on; the loop stops
      when a batch deletes nothing, so a failing artifact never loops forever.
    - A conversation's artifacts are read through the store's conversation
      and kind index, one kind at a time.
    - A file shared with the project is deleted like any other: deleting it
      removes it for everyone in the project.
"""

from __future__ import annotations

from typing import Any, Dict, List, Tuple

from .sources import from_chats
from .types import ArtifactKind

#: Artifacts listed and deleted per round.
BATCH_SIZE = 100
#: What a conversation makes; an upload is the person's and outlives the chat it was added in, as do the files it made.
CONVERSATION_ARTIFACT_KINDS = (ArtifactKind.TOOL_ARTIFACT, ArtifactKind.TOOL_ARGUMENTS, ArtifactKind.GENERATED_IMAGE)
DERIVED_KINDS = tuple(kind for kind in ArtifactKind if kind.value.startswith("derived_"))


def delete_principal_artifacts(store: Any, *, tenant_id: str, project_id: str, principal_id: str) -> Tuple[int, int]:
    """Delete every artifact ``principal_id`` stored in the project; (deleted, failed)."""
    deleted = failed = 0
    while True:
        items = store.list(limit=BATCH_SIZE, offset=failed, tenant_id=tenant_id, principal_id=principal_id,
                           project_id=project_id)
        if not items:
            break
        round_deleted = 0
        for item in items:
            if store.delete(artifact_id=item.id, tenant_id=tenant_id, principal_id=principal_id, project_id=project_id):
                round_deleted += 1
            else:
                failed += 1
        deleted += round_deleted
        if round_deleted == 0:
            break
    return deleted, failed


def _list_all(store: Any, **scope: Any) -> List[Any]:
    items: List[Any] = []
    while True:
        page = store.list(limit=BATCH_SIZE, offset=len(items), **scope)
        items.extend(page)
        if len(page) < BATCH_SIZE:
            return items


def _delete_with_derived(store: Any, items: List[Any], owner: Dict[str, str]) -> Tuple[int, int]:
    """Delete each artifact after what was derived from it; (deleted, failed)."""
    deleted = failed = 0
    for item in items:
        derived = [d for kind in DERIVED_KINDS for d in _list_all(store, kind=kind, source_artifact_id=item.id, **owner)]
        for artifact in [*derived, item]:
            if store.delete(artifact_id=artifact.id, **owner):
                deleted += 1
            else:
                failed += 1
    return deleted, failed


def delete_conversation_artifacts(store: Any, *, tenant_id: str, project_id: str, principal_id: str,
                                  conversation_id: str, files: bool = False) -> Tuple[int, int]:
    """Delete what ``conversation_id`` stored for its turns (tool arguments, tool results that are not files) and,
    with ``files``, the files it made, each with what was derived from it; (deleted, failed). Uploads stay."""
    owner = {"tenant_id": tenant_id, "principal_id": principal_id, "project_id": project_id}
    made: List[Any] = []
    for kind in CONVERSATION_ARTIFACT_KINDS:
        made.extend(m for m in _list_all(store, kind=kind, conversation_id=conversation_id, **owner)
                    if files or not from_chats(m))
    return _delete_with_derived(store, made, owner)


def delete_chat_files(store: Any, *, tenant_id: str, project_id: str, principal_id: str) -> Tuple[int, int]:
    """Delete every file the person's chats made in the project, each with what was derived from it;
    (deleted, failed). Uploads and the turns' stored data stay."""
    owner = {"tenant_id": tenant_id, "principal_id": principal_id, "project_id": project_id}
    made = [m for kind in CONVERSATION_ARTIFACT_KINDS for m in _list_all(store, kind=kind, **owner) if from_chats(m)]
    return _delete_with_derived(store, made, owner)


def delete_person_files(store: Any, *, tenant_id: str, project_id: str, principal_id: str) -> Tuple[int, int]:
    """Delete every file the person's Files panel lists as theirs in the project (uploads and the files their chats
    made), each with what was derived from it; (deleted, failed). The turns' stored tool data stays."""
    owner = {"tenant_id": tenant_id, "principal_id": principal_id, "project_id": project_id}
    uploads = _list_all(store, kind=ArtifactKind.USER_UPLOAD, **owner)
    chats = [m for kind in CONVERSATION_ARTIFACT_KINDS for m in _list_all(store, kind=kind, **owner) if from_chats(m)]
    return _delete_with_derived(store, [*uploads, *chats], owner)


__all__ = [
    "BATCH_SIZE", "CONVERSATION_ARTIFACT_KINDS", "DERIVED_KINDS", "delete_chat_files", "delete_conversation_artifacts", "delete_person_files",
    "delete_principal_artifacts",
]
