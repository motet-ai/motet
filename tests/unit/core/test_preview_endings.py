"""
Motet - How a preview ends on a reset or a delete, and how its owner wakes it

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-16

Description:
    Records on ``MemoryRedis``. Covered: resetting the conversation
    workspace ends its open previews ``reset`` (a skill workspace's reset
    does not); deleting conversations ends theirs ``conversation_deleted``
    after the tombstones; a preview store that cannot be written leaves
    the reset standing; ``core.preview_wake`` wakes the workspace with a
    ``preview`` request as the owner and answers once the relay holds the
    dial, refuses another person and an ended preview, and reports a
    preview that ended while waking; ``POST /api/v1/previews/{id}/wake``
    runs it as the owner and answers 409 for an ended preview.

Dependencies:
    - motet.core.execution.workspace_seat_client: reset_workspace, end_previews
    - motet.core.distributed.seats.tenant: discard_conversation_workspaces
    - motet.core.commands.builtin.previews: preview_wake
    - tests.fixtures.memory_redis: MemoryRedis

Usage:
    pytest tests/unit/core/test_preview_endings.py -q
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, List

import pytest
from fastapi.testclient import TestClient

from motet.core.previews import store as store_module
from motet.core.previews.store import PreviewStore, RelaySettings
from tests.fixtures.memory_redis import MemoryRedis


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> PreviewStore:
    redis = MemoryRedis()
    monkeypatch.setattr(store_module.PreviewStore, "redis", property(lambda self: redis))
    s = PreviewStore()
    s.announce_relay(RelaySettings(base_url="https://preview.example", dial="tls://motet.example:6395"))
    return s


def _open(store: PreviewStore, conversation: str = "c1", owner: str = "u1") -> Any:
    record, _ = store.create(tenant_id="acme", project_id="default", conversation_id=conversation, owner_id=owner,
                             process="web", port=5173)
    return record


def test_a_reset_of_the_conversation_workspace_ends_its_previews(store, monkeypatch) -> None:
    from motet.core.execution import workspace_seat_client as client

    broker = SimpleNamespace(reset=lambda **_kw: {"success": True, "seat_id": "workspace_x"})
    monkeypatch.setattr(client, "get_workspace_seat_broker", lambda: broker)
    mine, other = _open(store), _open(store, conversation="c2")
    client.reset_workspace(tenant_id="acme", conversation_id="c1", bundle_id="acme.pdf", skill_name="pdf")
    assert store.get("acme", mine.id).is_open  # a skill workspace shows no previews
    client.reset_workspace(tenant_id="acme", conversation_id="c1")
    assert store.get("acme", mine.id).ended_reason == "reset"
    assert store.get("acme", other.id).is_open


def test_a_store_that_cannot_be_written_leaves_the_reset_standing(monkeypatch) -> None:
    from motet.core.execution import workspace_seat_client as client

    broker = SimpleNamespace(reset=lambda **_kw: {"success": True, "seat_id": "workspace_x"})
    monkeypatch.setattr(client, "get_workspace_seat_broker", lambda: broker)

    def _down(self, *_a, **_kw):
        raise ConnectionError("valkey is away")

    monkeypatch.setattr(store_module.PreviewStore, "end_for_conversations", _down)
    client.reset_workspace(tenant_id="acme", conversation_id="c1")  # no raise


def test_deleting_conversations_ends_their_previews_after_the_tombstones(store, monkeypatch) -> None:
    from motet.core.distributed.seats import registry as registry_module
    from motet.core.distributed.seats import tenant
    from motet.core.distributed.seats import workspace_tombstones

    order: List[str] = []
    monkeypatch.setattr(workspace_tombstones, "mark_conversations_deleted", lambda tid, ids: order.append("tombstones"))
    monkeypatch.setattr(registry_module, "get_seat_registry", lambda: SimpleNamespace(list=lambda **_kw: []))
    real_end = store_module.PreviewStore.end_for_conversations

    def _end(self, tenant_id, conversation_ids, reason):
        order.append("previews")
        return real_end(self, tenant_id, conversation_ids, reason)

    monkeypatch.setattr(store_module.PreviewStore, "end_for_conversations", _end)
    gone, kept = _open(store, conversation="c1"), _open(store, conversation="c3")
    report = tenant.discard_conversation_workspaces(tenant_id="acme", conversation_ids=["c1", "c2"])
    assert report["success"] is True and order == ["tombstones", "previews"]
    assert store.get("acme", gone.id).ended_reason == "conversation_deleted"
    assert store.get("acme", kept.id).is_open


def _wake(monkeypatch, store, principal: str, *, on_request=None) -> Dict[str, Any]:
    from motet.core.commands.builtin import previews as wake_module
    from motet.core.execution import workspace_exec

    requests: List[Dict[str, Any]] = []

    def _run_preview(workspace, header, *, send_entries=False):
        assert send_entries is True  # the owner's wake brings the accounts its processes were started with
        requests.append({"conversation": workspace.conversation_id, "header": header})
        if on_request is not None:
            on_request()
        return {"type": "result", "previews": []}

    monkeypatch.setattr(workspace_exec, "run_preview", _run_preview)
    monkeypatch.setattr(workspace_exec, "_spawn_parent", lambda conversation, tenant: None)
    monkeypatch.setattr(wake_module, "WAKE_WAIT_S", 1.0)
    ctx = SimpleNamespace(tenant_id="acme", principal_id=principal, command_id="cmd-1")
    record = _open(store)
    try:
        out = wake_module.preview_wake.__wrapped__(data=wake_module.PreviewWakeData(preview_id=record.id), motet=ctx)
    except (PermissionError, ValueError) as exc:
        out = {"error": str(exc)}
    out["requests"], out["record"] = requests, record
    return out


def test_a_wake_sends_the_workspace_a_request_and_answers_once_the_relay_holds_the_dial(store, monkeypatch) -> None:
    holder: Dict[str, Any] = {}

    def _relay_hears_it() -> None:
        store.update("acme", holder["id"], live=True)

    original_create = store.create

    def _create(**kw):
        record, token = original_create(**kw)
        holder["id"] = record.id
        return record, token

    monkeypatch.setattr(store, "create", _create)
    out = _wake(monkeypatch, store, "u1", on_request=_relay_hears_it)
    assert out["live"] is True and out["state"] == "open"
    assert out["requests"] == [{"conversation": "c1", "header": {"action": "list"}}]


def test_a_wake_refuses_another_person_and_reports_a_preview_that_ended(store, monkeypatch) -> None:
    out = _wake(monkeypatch, store, "u2")
    assert "no preview" in out["error"] and out["requests"] == []
    holder: Dict[str, Any] = {}
    original_create = store.create

    def _create(**kw):
        record, token = original_create(**kw)
        holder["id"] = record.id
        return record, token

    monkeypatch.setattr(store, "create", _create)
    out = _wake(monkeypatch, store, "u1", on_request=lambda: store.end("acme", holder["id"], "process_stopped"))
    assert out["live"] is False and out["state"] == "ended"
    assert out["ended_because"] == "the process it showed stopped"


def test_the_wake_route_runs_the_command_as_the_owner(store, monkeypatch) -> None:
    from motet.core.conversations import ownership
    from motet.core.types import Principal
    from motet.interfaces.api.shared import run_as
    from motet.interfaces.api.shared.auth import get_current_principal
    from motet.interfaces.http import app

    record = _open(store, owner="acme-user")
    calls: List[Dict[str, Any]] = []

    async def _run(command_fn, data, **identity):
        calls.append({"command": command_fn.__name__, "preview_id": data.preview_id, **identity})
        return {"preview_id": data.preview_id, "live": True, "state": "open", "ended_because": ""}

    monkeypatch.setattr(run_as, "run_command_data", _run)
    monkeypatch.setattr(ownership, "authorize_conversation_access_sync", lambda **_kw: "acme-user")
    app.dependency_overrides[get_current_principal] = lambda: Principal(id="acme-user", roles=["user"],
                                                                        tenant_id="acme", project_id="default")
    try:
        client = TestClient(app)
        r = client.post(f"/api/v1/previews/{record.id}/wake")
        assert r.status_code == 200, r.text
        assert r.json()["live"] is True
        assert calls == [{"command": "preview_wake", "preview_id": record.id, "project_id": "default",
                          "tenant_id": "acme", "principal_id": "acme-user"}]
        store.end("acme", record.id, "closed")
        assert client.post(f"/api/v1/previews/{record.id}/wake").status_code == 409
    finally:
        app.dependency_overrides.pop(get_current_principal, None)
