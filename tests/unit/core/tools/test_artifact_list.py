"""
Motet - Artifact List Tool Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-29

Description:
    Unit tests for core.artifact_list: the person's indexed files and recent
    uploads together, newest first, with name, kind, date and
    this-conversation filters, pages and searchability from the index, and
    the store's uploads still listed when the index cannot be read.

Dependencies:
    - pytest monkeypatch; SimpleNamespace stand-ins for the store and repository
    - motet.core.tools.builtin.artifact_list

Usage:
    pytest tests/unit/core/tools/test_artifact_list.py -q

Notes:
    - Upload times are fixed Unix times so the dates are stable.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Optional

import pytest

from motet.core.rag.types import IndexedFile
from motet.core.tools.builtin import artifact_list

pytestmark = pytest.mark.unit

_DAY = 86_400.0
_T0 = 1_790_000_000.0  # 2026-09-21


def _meta(aid: str, name: str, ct: str, days_ago: float, conv: str, owner: str = "ada", shared: bool = False) -> Any:
    bag = {"filename": name, "conversation_id": conv}
    if shared:
        bag["project_share"] = {"by": owner, "at": 1, "name": owner.title()}
    return SimpleNamespace(id=aid, kind="user_upload", content_type=ct, created_at=_T0 - days_ago * _DAY,
                           principal_id=owner, metadata=bag)


class _Store:
    """The raw store's listing and lookup at tenant and project scope."""

    def __init__(self, extra: Optional[list] = None) -> None:
        self.metas = {m.id: m for m in (
            _meta("msa", "master-services-agreement.pdf", "application/pdf", 10, "c-old"),
            _meta("hb", "employee-handbook.docx",
                  "application/vnd.openxmlformats-officedocument.wordprocessingml.document", 5, "c-old"),
            _meta("pic", "whiteboard.png", "image/png", 0, "c1"),
            *(extra or []),
        )}

    def list(self, *, principal_id: Optional[str] = None, **_k: Any) -> list[Any]:
        recent = [self.metas["pic"], self.metas["hb"]]  # the msa is older than the recent window
        return recent if principal_id else recent + [m for m in self.metas.values() if m.principal_id != "ada"]

    def get_metadata(self, aid: str, **_k: Any) -> Optional[Any]:
        return self.metas.get(aid)

    def list_shared(self, **_k: Any) -> list[Any]:
        return [m for m in self.metas.values() if (m.metadata or {}).get("project_share")]


def _run(monkeypatch: pytest.MonkeyPatch, params: dict, *, index_fails: bool = False,
         extra: Optional[list] = None, stored: Optional[list] = None) -> dict:
    indexed = [IndexedFile(source_artifact_id="msa", conversation_id="c-old", content_type="application/pdf",
                           pages=120, created_at=_T0 - 10 * _DAY),
               IndexedFile(source_artifact_id="hb", conversation_id="c-old", created_at=_T0 - 5 * _DAY),
               *(extra or [])]

    def _indexed(**_k: Any) -> list[IndexedFile]:
        if index_fails:
            raise RuntimeError("index unreachable")
        return indexed

    monkeypatch.setattr("motet.core.rag.ArtifactChunkRepository", lambda: SimpleNamespace(indexed_files=_indexed))
    monkeypatch.setattr("motet.core.artifacts.get_artifact_store", lambda: _Store(stored))
    motet = SimpleNamespace(tenant_id="acme", project_id="default", principal_id="ada", conversation_id="c1")
    monkeypatch.setattr(artifact_list, "get_motet_context_optional", lambda: motet)
    return artifact_list.run(params)


def test_lists_indexed_files_and_recent_uploads_newest_first(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _run(monkeypatch, {})

    assert [f["artifact_id"] for f in result["files"]] == ["pic", "hb", "msa"]
    pic, hb, msa = result["files"]
    assert pic == {"file": "whiteboard.png", "artifact_id": "pic", "kind": "image", "uploaded": "2026-09-21",
                   "searchable": False, "this_conversation": True}
    assert msa["pages"] == 120 and msa["searchable"] is True and msa["kind"] == "PDF"
    assert hb["kind"] == "Word document"
    assert result["count"] == 3 and "index_unavailable" not in result


def test_filters_by_name_kind_date_and_conversation(monkeypatch: pytest.MonkeyPatch) -> None:
    assert [f["artifact_id"] for f in _run(monkeypatch, {"name": "AGREEMENT"})["files"]] == ["msa"]
    assert [f["artifact_id"] for f in _run(monkeypatch, {"kind": "Word document"})["files"]] == ["hb"]
    assert [f["artifact_id"] for f in _run(monkeypatch, {"since": "2026-09-15"})["files"]] == ["pic", "hb"]
    assert [f["artifact_id"] for f in _run(monkeypatch, {"this_conversation": True})["files"]] == ["pic"]
    assert _run(monkeypatch, {"limit": 1})["shown"] == 1


def test_a_bad_date_is_an_error_not_an_empty_list(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _run(monkeypatch, {"since": "last week"})
    assert result["status"] == "error" and "YYYY-MM-DD" in result["error"]


def test_an_unreadable_index_still_lists_the_stores_uploads(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _run(monkeypatch, {}, index_fails=True)
    assert [f["artifact_id"] for f in result["files"]] == ["pic", "hb"] and result["index_unavailable"] is True


def test_another_persons_shared_file_is_listed_as_a_project_file(monkeypatch: pytest.MonkeyPatch) -> None:
    team = _meta("team", "team-handbook.pdf", "application/pdf", 2, "c-bob", owner="bob", shared=True)
    private = _meta("theirs", "bob-notes-handbook.pdf", "application/pdf", 1, "c-bob", owner="bob")
    shared = IndexedFile(source_artifact_id="team", conversation_id="c-bob", content_type="application/pdf",
                         principal_id="bob", shared=True, pages=8, created_at=_T0 - 2 * _DAY)

    result = _run(monkeypatch, {"name": "handbook"}, extra=[shared], stored=[team, private])

    by_id = {f["artifact_id"]: f for f in result["files"]}
    assert by_id["team"]["project_file"] is True and by_id["team"]["pages"] == 8
    assert by_id["team"]["owner"] == "Bob" and "owner" not in by_id["hb"]  # whose it is, for a project file only
    assert "project_file" not in by_id["hb"] and "theirs" not in by_id  # another person's private file
