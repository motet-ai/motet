"""
Motet - Project files

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-30

Description:
    A file shared with its project: everyone in the project can search,
    read and list it; it stays its owner's. A file is private until shared
    on purpose. ``set_shared`` is the one way a file becomes shared or
    stops being shared: it records the action (audit), writes the mark on
    the source artifact (``project_share``, which only the store's
    ``set_project_share`` writes) and on each of its indexed chunks (the
    ``shared`` TAG the agent's search filters on). ``project_sharing.may_share`` is who
    may share under the project's setting; the callers (the artifacts API,
    ``core.artifact_share``) check it first.

    ``readable_source`` resolves a file a person may read through the
    access check's ordinary bases (``motet.core.privacy.access``): their
    own, or one whose source is shared with the project, read at tenant and
    project scope (``project_store``, the owner's derived text included).
    ``file_item`` is a file as the check's item; ``readable_payload`` reads
    a file's payload on the same rule (the model's images, ``core.artifact_view``).
    ``usable_files`` is every file a person can use in the project (their
    uploads and the project's shared files, uploads or files from chats,
    with what the index knows of each), the list behind the Files panel and
    ``core.artifact_list``. ``share`` checks who may (``authorize_share``)
    and then shares. ``shareable`` is what can be shared at all: an upload,
    or a file a chat made (a screenshot, a generated image, a file a tool
    wrote); a turn's stored tool data never is. ``searchable_when_shared``
    names the files from chats that are indexed for search while shared (a
    text file a tool wrote); unsharing one drops its chunks.

Dependencies:
    - motet.core.artifacts.types: the reserved ``project_share`` key
    - motet.core.artifacts.sources: which artifacts are files from chats
    - motet.core.artifacts.scoped_store: the project-bound store a shared file is read through
    - motet.core.privacy.access: the ordinary bases (owner, project share)
    - motet.core.audit.events: the share and unshare rows
    - motet.core.rag.repository: the chunks' share mark
    - motet.core.tenancy.project_sharing: the project's file_sharing setting and who may share under it

Usage:
    from motet.core.artifacts.project_files import share, usable_files

    share(store, "a1", tenant_id="acme", project_id="default", actor_id=pid, shared=True,
          setting=ProjectSharing.MEMBERS, is_admin=False)
    files, index_unavailable = usable_files(store, tenant_id="acme", project_id="default", principal_id=pid)

Notes:
    - A derived artifact (extracted text, a page image) is shared through
      its source: ``source_of`` resolves it, and the mark is the source's.
      A tool's output that names a source file (a workspace result) is its
      maker's own artifact, not part of that file.
    - An admin shares only files they own; they may stop sharing any file
      of the project. Changing the project's setting unshares nothing.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

import structlog

from motet.core.artifacts.kind_labels import is_text_content_type
from motet.core.artifacts.sources import from_chats
from motet.core.artifacts.types import PROJECT_SHARE_KEY, ArtifactKind, ArtifactMetadata
from motet.core.privacy.access import AccessBasis, Item, ItemKind, Reader, ordinary_access
from motet.core.tenancy.project_sharing import ProjectSharing, may_share, may_unshare

logger = structlog.get_logger(__name__)

#: Kinds whose values start with this are derived from their source file.
DERIVED_KIND_PREFIX = "derived_"


class FileShareError(Exception):
    """A share that is not allowed or not possible; ``code`` is the public reason."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def share_of(meta: Optional[ArtifactMetadata]) -> Optional[Dict[str, Any]]:
    """The file's share record (``{"by", "at"}``, and ``name``, the sharer's name when it was known), or None when
    it is private."""
    raw = (getattr(meta, "metadata", None) or {}).get(PROJECT_SHARE_KEY)
    return raw if isinstance(raw, dict) and raw.get("by") else None


def project_metadata(store: Any, artifact_id: str, *, tenant_id: str, project_id: str) -> Optional[ArtifactMetadata]:
    """Any artifact of the project, whoever stored it (callers decide who may see it)."""
    meta: Optional[ArtifactMetadata] = store.get_metadata(artifact_id, tenant_id=tenant_id, principal_id=None,
                                                          project_id=project_id)
    return meta


def project_store(store: Any, *, tenant_id: str, project_id: str) -> Any:
    """``store`` bound to the project with no principal: for reading a file shared with the project."""
    from motet.core.artifacts.scoped_store import ScopedArtifactStore

    return ScopedArtifactStore(store, tenant_id=tenant_id, principal_id=None, project_id=project_id)


def kind_of(meta: Any) -> str:
    """An artifact's kind as its value (stores return the enum or its string)."""
    return str(getattr(meta.kind, "value", meta.kind))


def is_upload(meta: Any) -> bool:
    """A file the person uploaded (not one a chat made)."""
    return kind_of(meta) == ArtifactKind.USER_UPLOAD.value


def shareable(meta: ArtifactMetadata) -> bool:
    """An upload or a file a chat made; never a turn's stored tool data (arguments, results kept as JSON)."""
    return is_upload(meta) or from_chats(meta)


def searchable_when_shared(meta: ArtifactMetadata) -> bool:
    """A file a tool wrote in a chat whose bytes are text (text, JSON, XML, YAML): indexed for search while shared
    with the project, and its chunks dropped when it stops being shared. Uploads are indexed when uploaded."""
    return (kind_of(meta) == ArtifactKind.TOOL_ARTIFACT.value and from_chats(meta)
            and is_text_content_type(str(meta.content_type or "")))


def is_derived(meta: ArtifactMetadata) -> bool:
    """A derived artifact (extracted text, a page image, a poster) is part of its source file."""
    return kind_of(meta).startswith(DERIVED_KIND_PREFIX)


def source_of(store: Any, meta: ArtifactMetadata, *, tenant_id: str, project_id: str) -> ArtifactMetadata:
    """The file itself for a derived artifact (its source upload), else ``meta``.

    Only a derived kind folds under its source: a tool's output made from a
    file (a workspace result) names that file as its source but is its
    maker's own artifact, read and shared on its own.
    """
    source_id = getattr(meta, "source_artifact_id", None)
    if not source_id or not is_derived(meta):
        return meta
    return project_metadata(store, source_id, tenant_id=tenant_id, project_id=project_id) or meta


def file_item(source: ArtifactMetadata, *, tenant_id: str, project_id: str) -> Item:
    """The file (its source upload) as an item of its owner's content, for the access check."""
    return Item(ItemKind.FILE, source.id, owner_id=str(source.principal_id or ""), tenant_id=tenant_id,
                project_id=project_id, shared=share_of(source) is not None)


def readable_source(store: Any, artifact_id: str, *, tenant_id: str, project_id: str,
                    principal_id: str) -> Optional[Tuple[ArtifactMetadata, bool]]:
    """(the file's source metadata, whether it is another person's shared file) for a file the person may read.

    None when the file is not theirs and not shared with the project (or does not exist). The agent's
    and tools' reads: ordinary access only, never an admin's.
    """
    meta = project_metadata(store, artifact_id, tenant_id=tenant_id, project_id=project_id)
    if meta is None:
        return None
    source = source_of(store, meta, tenant_id=tenant_id, project_id=project_id)
    access = ordinary_access(Reader(principal_id=principal_id, project_id=project_id),
                             file_item(source, tenant_id=tenant_id, project_id=project_id))
    if access is None:
        return None
    return source, access.basis is AccessBasis.PROJECT_SHARE


def set_shared(store: Any, *, tenant_id: str, project_id: str, artifact_id: str, actor_id: str, shared: bool,
               side: str = "api", parent_command_id: str = "", actor_name: str = "") -> ArtifactMetadata:
    """Share the file (``artifact_id`` or its source) with its project, or stop sharing it.

    The caller has checked who may; this records the action, then writes the
    source's mark and its chunks' marks. ``actor_name`` (the sharer's name, as
    the sign-in knew it) goes in the mark, so an agent on a seat, which has no
    people directory, can say whose a project file is. Raises
    ``FileShareError`` when the file is not in the project.
    """
    from motet.core.audit.events import ARTIFACT_SHARED, ARTIFACT_UNSHARED, record_share_action
    from motet.core.rag.repository import ArtifactChunkRepository

    meta = project_metadata(store, artifact_id, tenant_id=tenant_id, project_id=project_id)
    if meta is None:
        raise FileShareError("not_found", "File not found in this project")
    source = source_of(store, meta, tenant_id=tenant_id, project_id=project_id)
    record_share_action(
        ARTIFACT_SHARED if shared else ARTIFACT_UNSHARED, tenant_id=tenant_id, project_id=project_id,
        actor_id=actor_id, subject_kind="artifact", subject_id=source.id, owner_id=str(source.principal_id or ""), side=side,
        parent_command_id=parent_command_id,
    )
    record: Optional[Dict[str, Any]] = None
    if shared:
        record = {"by": actor_id, "at": int(time.time())}
        if actor_name:
            record["name"] = actor_name
    updated: Optional[ArtifactMetadata] = store.set_project_share(source.id, record, tenant_id=tenant_id, project_id=project_id)
    if updated is None:
        raise FileShareError("not_found", "File not found in this project")
    if not shared and searchable_when_shared(source):
        # A file from a chat is searchable only while shared: its chunks go, as they were indexed for the share.
        from motet.core.rag.repository import drop_artifact_chunks

        marked = drop_artifact_chunks(tenant_id, source.id)
    else:
        marked = ArtifactChunkRepository().set_source_shared(
            tenant_id=tenant_id, source_artifact_id=source.id, shared=shared)
    logger.info("project_file_shared" if shared else "project_file_unshared", tenant_id=tenant_id,
                project_id=project_id, artifact_id=source.id, actor_id=actor_id, chunks_marked=marked)
    return updated


def authorize_share(store: Any, artifact_id: str, *, tenant_id: str, project_id: str, actor_id: str, shared: bool,
                    setting: Optional[ProjectSharing], is_admin: bool) -> ArtifactMetadata:
    """The file's source when ``actor_id`` may share it (``shared``) or stop sharing it; else ``FileShareError``.

    Codes: ``not_found``, ``forbidden``, and ``setting_unknown`` when the
    project's setting could not be read (a share then waits; retryable).
    """
    meta = project_metadata(store, artifact_id, tenant_id=tenant_id, project_id=project_id)
    if meta is None:
        raise FileShareError("not_found", "File not found in this project")
    source = source_of(store, meta, tenant_id=tenant_id, project_id=project_id)
    owned = bool(actor_id) and str(source.principal_id or "") == actor_id
    if shared:
        if not shareable(source):
            raise FileShareError("not_shareable", "Only uploaded files and files from chats can be shared")
        if setting is None:
            raise FileShareError("setting_unknown",
                                 "The project's file sharing setting is not readable yet; try again shortly")
        if not may_share(setting, is_owner=owned, is_admin=is_admin):
            raise FileShareError("forbidden", "Only the file's owner may share it" if not owned else
                                 f"The project's file sharing setting ({setting.value}) does not let you share files")
    elif not may_unshare(is_owner=owned, is_admin=is_admin):
        raise FileShareError("forbidden", "Only the file's owner or an admin may stop sharing it")
    return source


def share(store: Any, artifact_id: str, *, tenant_id: str, project_id: str, actor_id: str, shared: bool,
          setting: Optional[ProjectSharing], is_admin: bool, side: str = "api",
          parent_command_id: str = "", actor_name: str = "") -> ArtifactMetadata:
    """``authorize_share``, then ``set_shared``: the one path a person, a bundle or core code shares a file by."""
    source = authorize_share(store, artifact_id, tenant_id=tenant_id, project_id=project_id, actor_id=actor_id,
                             shared=shared, setting=setting, is_admin=is_admin)
    return set_shared(store, tenant_id=tenant_id, project_id=project_id, artifact_id=source.id, actor_id=actor_id,
                      shared=shared, side=side, parent_command_id=parent_command_id, actor_name=actor_name)


def readable_payload(store: Any, artifact_id: str, *, tenant_id: str, project_id: Optional[str],
                     principal_id: Optional[str]) -> Any:
    """The artifact's payload for a person who may read it: their own, else one shared with the project (read at
    project scope); None when it is neither. The model's image loading and ``core.artifact_view`` read this way."""
    payload = store.get(artifact_id, tenant_id=tenant_id, principal_id=principal_id, project_id=project_id)
    if payload is not None or not (project_id and principal_id):
        return payload
    found = readable_source(store, artifact_id, tenant_id=tenant_id, project_id=project_id, principal_id=principal_id)
    if found is None or not found[1]:
        return None
    return store.get(artifact_id, tenant_id=tenant_id, principal_id=None, project_id=project_id)


@dataclass(frozen=True)
class UsableFile:
    """A file a person can use in the project: theirs, or shared with the project."""

    meta: ArtifactMetadata
    #: What the chunk index knows of it (pages, conversation); None when it has no indexed text yet.
    indexed: Any
    owned: bool
    share: Optional[Dict[str, Any]]

    @property
    def project_file(self) -> bool:
        """Another person's file shared with the project."""
        return self.share is not None and not self.owned

    @property
    def from_chat(self) -> bool:
        """A file a chat made (no indexed text: listed and read, never found by search), not an upload."""
        return not is_upload(self.meta)


def usable_files(store: Any, *, tenant_id: str, project_id: str, principal_id: str,
                 limit: int = 200) -> Tuple[List[UsableFile], bool]:
    """Every file a person can use in the project, newest first, and whether the chunk index was unreadable.

    Their newest ``limit`` uploads, the project's newest ``limit`` shared
    files (uploads and files from chats, from the project's shared set), and
    every indexed file of theirs or shared (the index is exact per person,
    so an older indexed file is listed too).
    """
    from motet.core.rag import ArtifactChunkRepository

    indexed: Dict[str, Any] = {}
    index_unavailable = False
    try:
        for f in ArtifactChunkRepository().indexed_files(tenant_id=tenant_id, project_id=project_id,
                                                         principal_id=principal_id):
            indexed[f.source_artifact_id] = f
    except Exception as e:
        index_unavailable = True
        logger.warning("usable_files_index_unavailable", tenant_id=tenant_id, project_id=project_id,
                       error=str(e), error_type=type(e).__name__, exc_info=True)
    metas: Dict[str, ArtifactMetadata] = {
        m.id: m for m in store.list(kind=ArtifactKind.USER_UPLOAD, limit=limit, tenant_id=tenant_id,
                                    principal_id=principal_id, project_id=project_id)}
    for m in store.list_shared(tenant_id=tenant_id, project_id=project_id, limit=limit):
        if shareable(m):
            metas.setdefault(m.id, m)
    for artifact_id in indexed:
        if artifact_id not in metas:
            found = project_metadata(store, artifact_id, tenant_id=tenant_id, project_id=project_id)
            if found is not None and (str(found.principal_id or "") == principal_id or share_of(found)):
                metas[artifact_id] = found
    files = [UsableFile(meta=m, indexed=indexed.get(aid), owned=str(m.principal_id or "") == principal_id,
                        share=share_of(m)) for aid, m in metas.items()]
    files.sort(key=lambda f: float(f.meta.created_at or 0.0), reverse=True)
    return files, index_unavailable


__all__ = [
    "FileShareError",
    "UsableFile",
    "authorize_share",
    "is_upload",
    "kind_of",
    "project_metadata",
    "project_store",
    "readable_payload",
    "searchable_when_shared",
    "readable_source",
    "set_shared",
    "share",
    "share_of",
    "shareable",
    "source_of",
    "usable_files",
]
