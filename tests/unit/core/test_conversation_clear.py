"""
Motet - conversation_clear Cascade Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-21

Description:
    Unit tests for conversation_clear: isolated descendants are cleared
    with the parent; a child clear does not delete the parent; a descendant
    the caller cannot access is skipped; descendants from the durable
    registry parent pointers cascade even when the lineage index is empty,
    and ids present in both sources are cleared once; a descendant no one
    owns (a workflow's isolated conversation) is cleared, one another
    principal owns is skipped. Each conversation's
    memory is cleared through its own index, its vectors with its tenant
    named, and the files it made through the conversation artifact delete.
    Every deleted conversation's tombstone is written before anything is
    removed, and one platform discard takes all their workspaces as the
    person; a discard that fails is logged and the delete stands (the idle
    pass retries it), and a tombstone that cannot be written fails the
    delete with nothing removed.

Dependencies:
    - pytest
    - motet.core.commands.builtin.conversation
    - motet.core.commands.command_data_classes.ClearConversationData
    - motet.core.distributed.seats.workspace_tombstones and
      motet.core.execution.workspace_seat_client, patched: the tombstones
      and the platform discard

Usage:
    pytest tests/unit/core/test_conversation_clear.py -q
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, List, Set
from unittest.mock import patch

import pytest

from motet.core.commands.builtin.conversation import conversation_clear
from motet.core.commands.command_data_classes import ClearConversationData
from motet.core.conversations.ownership import ConversationAccessDenied


class _FakeStore:
    def __init__(self) -> None:
        self.cleared: List[str] = []

    def clear_conversation(self, conversation_id: str) -> int:
        self.cleared.append(conversation_id)
        return 1

    def clear_all(self, *, tenant_id: str, conversation_id: str) -> int:
        assert tenant_id == "tenant-1"  # a vector clear always names the tenant
        self.cleared.append(f"vector:{conversation_id}")
        return 1


@pytest.fixture(autouse=True)
def _allow_clear(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "motet.core.commands.builtin.conversation.authorize_conversation_access_sync",
        lambda **kwargs: kwargs["principal_id"],
    )
    monkeypatch.setattr(
        "motet.core.commands.builtin.conversation.require_conversation_exists_sync",
        lambda project_id, tenant_id, conversation_id: "principal-1",
    )


def _run_clear(
    *,
    conversation_id: str,
    descendants: List[str],
    registry_descendants: List[str] | None = None,
    denied: Set[str] | None = None,
    unowned: Set[str] | None = None,
    workspaces: Dict[str, Any] | None = None,
    delete_files: bool = False,
) -> tuple[Dict[str, Any], List[str], List[str]]:
    """Run the clear; ``workspaces`` (when given) records the tombstones and the platform discard, and may set
    ``discard`` (its answer, or an exception to raise) and ``mark_error`` (raised by the tombstone write)."""
    removed: List[str] = []
    ws: Dict[str, Any] = workspaces if workspaces is not None else {}
    ws.setdefault("events", [])
    ws["removed"] = removed

    def _mark(tenant_id: str, ids: List[str]) -> None:
        if ws.get("mark_error"):
            raise ws["mark_error"]
        ws["events"].append(("tombstones", tenant_id, list(ids), list(removed)))

    def _discard(**kwargs: Any) -> Dict[str, Any]:
        ws["events"].append(("discard", kwargs))
        answer = ws.get("discard", {"success": True, "discarded": [], "errors": {}})
        if isinstance(answer, Exception):
            raise answer
        return answer

    files_of: List[str] = []
    emptied: List[str] = []
    forgotten_activity: List[str] = []

    def _delete_files(store: Any, **kwargs: Any) -> tuple[int, int]:
        assert kwargs["principal_id"] == "principal-1" and kwargs["tenant_id"] == "tenant-1"
        files_of.append(kwargs["conversation_id"])
        assert kwargs["files"] is delete_files  # the chat's own files go only when asked
        return 2, 0

    forgotten: List[str] = []
    store = _FakeStore()
    fake_motet = SimpleNamespace(
        project_id="default",
        tenant_id="tenant-1",
        principal_id="principal-1",
        conversation_id=conversation_id,
        stack=SimpleNamespace(memory=store, vector=store),
    )
    denied_ids = denied or set()

    def _authorize(**kwargs: Any) -> str:
        cid = kwargs["conversation_id"]
        if cid in denied_ids:
            raise ConversationAccessDenied("denied", conversation_id=cid, principal_id="principal-1")
        return "principal-1"

    with (
        patch(
            "motet.core.commands.builtin.conversation.get_motet_context",
            return_value=fake_motet,
        ),
        patch(
            "motet.core.commands.builtin.conversation.authorize_conversation_access_sync",
            side_effect=_authorize,
        ),
        patch(
            "motet.core.commands.builtin.conversation.list_descendant_conversations_sync",
            return_value=list(descendants),
        ),
        patch(
            "motet.core.commands.builtin.conversation.list_descendant_conversations_from_registry_sync",
            return_value=list(registry_descendants or []),
        ),
        patch(
            "motet.core.commands.builtin.conversation.remove_conversation_sync",
            side_effect=lambda **kwargs: removed.append(kwargs["conversation_id"]),
        ),
        patch(
            "motet.core.commands.builtin.conversation.delete_conversation_owner_sync",
            return_value=True,
        ),
        patch(
            "motet.core.commands.builtin.conversation.get_conversation_owner_sync",
            side_effect=lambda _p, _t, cid: None if cid in (unowned or set()) else "principal-1",
        ),
        patch(
            "motet.core.commands.builtin.conversation._tenant_memory_store",
            return_value=store,
        ),
        patch(
            "motet.core.commands.builtin.conversation.forget_conversation_lineage_sync",
            side_effect=lambda **kwargs: forgotten.append(kwargs["conversation_id"]),
        ),
        patch("motet.core.artifacts.get_artifact_store", return_value=object()),
        patch("motet.core.artifacts.deletion.delete_conversation_artifacts", side_effect=_delete_files),
        patch("motet.core.activity.record.forget",
              side_effect=lambda tenant_id, **kw: forgotten_activity.append(kw["conversation_id"])),
        patch("motet.core.distributed.seats.workspace_tombstones.mark_conversations_deleted", side_effect=_mark),
        patch("motet.core.execution.workspace_seat_client.discard_conversation_workspaces", side_effect=_discard),
        patch("motet.core.conversations.inbox.ConversationInbox.forget", autospec=True,
              side_effect=lambda box: emptied.append(box.conversation_id)),
    ):
        out = conversation_clear.__wrapped__(
            ClearConversationData(conversation_id=conversation_id, delete_files=delete_files)
        )
    assert files_of == removed  # each cleared conversation's stored tool data goes with it
    assert emptied == removed  # and its queued messages
    assert forgotten_activity == removed  # and its activity record entries
    return out, removed, forgotten


def test_conversation_clear_cascades_isolated_descendants() -> None:
    out, removed, forgotten = _run_clear(
        conversation_id="parent",
        descendants=["iso-a", "iso-b"],
    )
    assert out["conversation_id"] == "parent"
    assert out["child_conversation_ids"] == ["iso-a", "iso-b"]
    assert out["cleared"] == {"memory": 3, "vector": 3, "artifacts": 6, "workspaces": 0, "mcp_server_seats": 0}
    assert removed == ["iso-a", "iso-b", "parent"]
    assert forgotten == ["iso-a", "iso-b", "parent"]


def test_conversation_clear_deletes_every_cleared_chats_files_only_when_asked() -> None:
    _out, removed, _forgotten = _run_clear(conversation_id="parent", descendants=["iso-a"], delete_files=True)
    assert removed == ["iso-a", "parent"]


def test_conversation_clear_child_does_not_delete_parent() -> None:
    out, removed, forgotten = _run_clear(
        conversation_id="iso-a",
        descendants=[],
    )
    assert out["child_conversation_ids"] == []
    assert removed == ["iso-a"]
    assert forgotten == ["iso-a"]
    assert "parent" not in removed


def test_conversation_clear_cascades_registry_descendants_after_lineage_ttl() -> None:
    """Registry parent pointers still cascade when the lineage index expired."""
    out, removed, forgotten = _run_clear(
        conversation_id="parent",
        descendants=[],
        registry_descendants=["iso-old"],
    )
    assert out["child_conversation_ids"] == ["iso-old"]
    assert removed == ["iso-old", "parent"]
    assert forgotten == ["iso-old", "parent"]


def test_conversation_clear_merges_lineage_and_registry_descendants_once() -> None:
    """An id present in both sources is cleared once; the union is sorted."""
    out, removed, _forgotten = _run_clear(
        conversation_id="parent",
        descendants=["iso-a", "iso-b"],
        registry_descendants=["iso-b", "iso-c"],
    )
    assert out["child_conversation_ids"] == ["iso-a", "iso-b", "iso-c"]
    assert removed == ["iso-a", "iso-b", "iso-c", "parent"]


def test_conversation_clear_skips_inaccessible_descendant() -> None:
    out, removed, _forgotten = _run_clear(
        conversation_id="parent",
        descendants=["iso-ok", "iso-other"],
        denied={"iso-other"},
    )
    assert out["child_conversation_ids"] == ["iso-ok"]
    assert removed == ["iso-ok", "parent"]
    assert "iso-other" not in removed


def test_conversation_clear_of_an_id_no_one_owns_is_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    """A never-created id is ConversationNotFound (API 404), not an access denial."""
    from motet.core.conversations.ownership import ConversationNotFound, require_conversation_exists_sync

    monkeypatch.setattr(
        "motet.core.commands.builtin.conversation.require_conversation_exists_sync",
        require_conversation_exists_sync,
    )
    monkeypatch.setattr(
        "motet.core.conversations.ownership.get_conversation_owner_sync",
        lambda project_id, tenant_id, conversation_id: None,
    )
    fake_motet = SimpleNamespace(
        project_id="default", tenant_id="tenant-1", principal_id="principal-1", conversation_id="never-made",
        stack=SimpleNamespace(),
    )
    with patch("motet.core.commands.builtin.conversation.get_motet_context", return_value=fake_motet):
        with pytest.raises(ConversationNotFound):
            conversation_clear.__wrapped__(ClearConversationData(conversation_id="never-made"))


def test_conversation_clear_clears_a_workflows_unowned_isolated_child() -> None:
    """A workflow run's isolated conversation has no owner; it goes with its parent, files included."""
    out, removed, _forgotten = _run_clear(
        conversation_id="parent",
        descendants=["iso-run", "iso-other"],
        denied={"iso-run", "iso-other"},
        unowned={"iso-run"},
    )
    assert out["child_conversation_ids"] == ["iso-run"]
    assert removed == ["iso-run", "parent"]


def test_conversation_clear_discards_every_deleted_conversations_workspaces_after_their_tombstones() -> None:
    """One platform discard takes the parent's and each child's workspaces, as the person; marks come first."""
    ws: Dict[str, Any] = {"discard": {"success": True, "errors": {},
                                      "discarded": ["workspace_code", "workspace_skill_a", "workspace_skill_b"],
                                      "mcp_server_seats_discarded": ["mcp_0a1b2c3d4e"]}}
    out, removed, _forgotten = _run_clear(conversation_id="parent", descendants=["iso-a"], workspaces=ws)
    (mark, discard) = ws["events"]
    assert mark == ("tombstones", "tenant-1", ["iso-a", "parent"], [])  # written before anything was removed
    assert discard == ("discard", {"tenant_id": "tenant-1", "conversation_ids": ["iso-a", "parent"],
                                   "identity": {"project_id": "default", "principal_id": "principal-1"}})
    assert removed == ["iso-a", "parent"] and out["cleared"]["workspaces"] == 3
    assert out["cleared"]["mcp_server_seats"] == 1


def test_conversation_clear_stands_when_the_workspace_discard_fails_and_says_so() -> None:
    """The tombstones are written, so the idle pass discards what is left; the failure is an error log."""
    from structlog.testing import capture_logs

    for failure in (RuntimeError("No platform member is running"),
                    {"success": False, "discarded": ["workspace_code"], "errors": {"workspace_skill_a": "host busy"}}):
        with capture_logs() as logs:
            out, removed, _forgotten = _run_clear(conversation_id="parent", descendants=[],
                                                  workspaces={"discard": failure})
        assert removed == ["parent"]  # the delete stands
        failed = [e for e in logs if e["event"] in ("clear_workspaces_failed", "clear_workspaces_incomplete")]
        assert len(failed) == 1 and failed[0]["log_level"] == "error"
        assert out["cleared"]["workspaces"] == (0 if isinstance(failure, Exception) else 1)


def test_conversation_clear_fails_with_nothing_removed_when_the_tombstones_cannot_be_written() -> None:
    ws: Dict[str, Any] = {"mark_error": ConnectionError("valkey down")}
    with pytest.raises(ConnectionError):
        _run_clear(conversation_id="parent", descendants=["iso-a"], workspaces=ws)
    assert ws["events"] == [] and ws["removed"] == []  # no discard asked, nothing removed
