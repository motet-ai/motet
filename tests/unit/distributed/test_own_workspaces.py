"""
Motet - A person's own workspaces: records, attachment, ensure and retirement

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-21

Description:
    A person's own workspace is a record of its own, outside any
    conversation: its owner sees and changes it and nobody else does; its
    days kept unused are 90 by default within the tenant's maximum; one
    default per owner. Its seat is keyed on its id (no conversation id may
    take the ``own:`` prefix), runs at the record's size, carries the id
    on its record, and is refused once the record is deleted. A
    conversation's code calls resolve to the attached workspace only for
    its owner; another principal, a deleted record, a skill workspace and a
    reset by a tool call each stay out; a spawn child works in its parent's
    attachment. A conversation delete detaches but never discards it. The
    idle pass keeps its seat past the seat TTL, deletes the record and
    discards the seat once it has gone its days unused (a call resets the
    clock), discards a seat whose record is gone, and drops attachments of
    deleted conversations. A new conversation gets the owner's default.

Dependencies:
    - motet.core.distributed.seats.own_workspaces: the records and attachments, on a MemoryRedis
    - motet.core.distributed.seats.tenant: workspace_names, ensure_workspace_seat, discard_conversation_workspaces
    - motet.core.distributed.tenant_idle: retire_idle_workspaces, workspace_retires_at
    - motet.core.execution.workspace_exec: resolve_workspace, reset
    - FirecrackerSeatBackend with _request patched to a fake host, over a SeatRegistry on MemorySeatStore

Usage:
    pytest tests/unit/distributed/test_own_workspaces.py -q

Notes:
    - The name is sealed by a fake store that wraps it, so the tests see
      what was sealed without a key.
    - No tenant domain is provisioned, so the platform's maximum (365 days)
      and storage (20 GiB) apply.
"""

from __future__ import annotations

import time
from typing import Any, Dict
from unittest.mock import Mock, patch

import pytest

from motet.core.distributed import tenant_idle
from motet.core.distributed.seats import own_workspaces as own
from motet.core.distributed.seats import registry as sr
from motet.core.distributed.seats import tenant as ts
from motet.core.distributed.seats import workspace_tombstones, workspace_usage
from motet.core.distributed.seats.backends_firecracker import FirecrackerSeatBackend
from motet.core.execution import workspace_exec
from motet.core.security import lockbox_uses
from tests.fixtures.memory_redis import MemoryRedis

ALICE, BOB = "user:alice", "user:bob"


class _NameStore:
    def seal_json(self, *, key: str, payload: Any, isolation: Any, context: str) -> Dict[str, str]:
        return {"_envelope": f"sealed:{isolation.principal_id}:{payload}"}

    def decrypt_json(self, *, key: str, data: Dict[str, Any], isolation: Any, context: str) -> Any:
        return data["_envelope"].split(":", 3)[-1]


@pytest.fixture(autouse=True)
def redis(monkeypatch: pytest.MonkeyPatch) -> MemoryRedis:
    store = MemoryRedis()
    for module in (own, workspace_tombstones, workspace_usage):
        monkeypatch.setattr(module, "_client", lambda: store)
    monkeypatch.setattr(own, "_name_store", lambda: _NameStore())
    monkeypatch.setattr(lockbox_uses, "_client", lambda redis=None: redis or store)
    monkeypatch.setattr("motet.core.tenancy.tenant_domains.get_tenant_domain", lambda _tid: None)
    monkeypatch.setattr("motet.core.distributed.seats.workspace_usage.get_portal_redis_client",
                        lambda *_a: store, raising=False)
    return store


@pytest.fixture()
def registry() -> sr.SeatRegistry:
    reg = sr.SeatRegistry(sr.MemorySeatStore())
    sr.set_seat_registry(reg)
    yield reg
    sr.set_seat_registry(None)


@pytest.fixture()
def backend(monkeypatch: pytest.MonkeyPatch, registry: sr.SeatRegistry) -> FirecrackerSeatBackend:
    fc = FirecrackerSeatBackend(base_url="http://host:9400", token="t")
    sent: list = []

    def _request(payload: Dict[str, Any], first: Any = None) -> Dict[str, Any]:
        sent.append(payload)
        if payload["action"] == "start":
            return {"success": True, "method": "firecracker", "shelf": "workspace", "snapshot_id": "workspace.medium",
                    "link": {"host": "10.77.3.2", "port": 7788, "secret": "s3", "proof": "tls-psk"}, "volume_id": payload["volume_id"]}
        return {"success": True, "method": "firecracker", "snapshot_id": f"workspace-{payload['seat_id']}-2"}

    monkeypatch.setattr(fc, "_request", _request)
    monkeypatch.setattr(fc, "forget_snapshot", lambda snapshot_id, volume_id="", **_kw: {
        "success": True, "snapshot_id": snapshot_id, "volume_deleted": bool(volume_id)})
    fc.sent = sent  # type: ignore[attr-defined]
    lifecycle = Mock()
    lifecycle._backend = fc
    monkeypatch.setattr("motet.core.distributed.seats.lifecycle.get_lifecycle_service", lambda: lifecycle)
    return fc


def _make(owner: str = ALICE, **kw: Any) -> own.OwnWorkspace:
    return own.create("acme", project_id="default", owner_id=owner, name=kw.pop("name", "my-app"), **kw)


# --- the record ---


def test_the_owner_sees_and_changes_it_and_another_person_sees_nothing() -> None:
    ws = _make(size_class="large")
    assert own.WORKSPACE_ID_RE.match(ws.id) and ws.retire_after_days == 90 and ws.size_class == "large"
    assert own.open_name("acme", ws) == "my-app" and "my-app" not in ws.name_sealed.split(":")[:2]
    assert [w.id for w in own.list_owned("acme", project_id="default", owner_id=ALICE)] == [ws.id]
    assert own.list_owned("acme", project_id="default", owner_id=BOB) == []
    assert own.owned("acme", ws.id, project_id="default", owner_id=BOB) is None
    assert own.owned("acme", ws.id, project_id="other", owner_id=ALICE) is None  # another project's
    assert own.get("globex", ws.id) is None  # another tenant's
    changed = own.update("acme", ws, name="renamed", retire_after_days=30)
    assert own.open_name("acme", changed) == "renamed" and own.get("acme", ws.id).retire_after_days == 30


def test_the_days_kept_unused_and_the_size_are_bounded() -> None:
    with pytest.raises(own.OwnWorkspaceRefused, match="between 1 and 365 days"):
        _make(retire_after_days=366)
    with pytest.raises(own.OwnWorkspaceRefused, match="small, medium, large"):
        _make(size_class="xlarge")
    with pytest.raises(own.OwnWorkspaceRefused, match="1 to 64"):
        _make(name=" ")
    with patch("motet.core.tenancy.tenant_domains.get_tenant_domain",
               return_value=Mock(workspace_retire_max_days=30)):
        assert _make().retire_after_days == 30  # the default never passes the tenant's maximum
        with pytest.raises(own.OwnWorkspaceRefused, match="between 1 and 30 days"):
            _make(retire_after_days=31)


def test_one_default_per_owner_and_a_new_conversation_gets_it() -> None:
    first = _make(default=True)
    second = _make(name="other", default=True)
    others = _make(owner=BOB, name="bobs", default=True)
    assert not own.get("acme", first.id).default and own.get("acme", second.id).default
    assert own.get("acme", others.id).default  # another owner's default is theirs
    assert own.attach_default("acme", "conv-new", project_id="default", owner_id=ALICE) == second.id
    assert own.attached_id("acme", "conv-new") == second.id


def test_every_write_is_logged_for_a_rebuild(redis: MemoryRedis) -> None:
    ws = _make()
    own.attach("acme", "conv-1", ws, principal_id=ALICE, project_id="default")
    families = [entry[1].get("family") for entry in redis.xrange("acme:changes:acme")]
    assert families and set(families) == {"workspace"}


# --- the seat ---


def test_its_seat_is_keyed_on_its_id_and_no_conversation_takes_the_prefix() -> None:
    names = ts.workspace_names(tenant_id="acme", conversation_id="", bundle_id="", skill_name="",
                               workspace_id="ws_0123456789abcdef")
    conversation = ts.workspace_names(tenant_id="acme", conversation_id="ws_0123456789abcdef", bundle_id="",
                                      skill_name="")
    assert names["seat_id"] != conversation["seat_id"]
    assert own.seat_id("acme", "ws_0123456789abcdef") == names["seat_id"]
    with pytest.raises(ValueError, match="'own:'"):
        ts.workspace_names(tenant_id="acme", conversation_id="own:ws_0123456789abcdef", bundle_id="", skill_name="")


def test_an_ensure_makes_its_seat_at_its_size_and_refuses_it_once_deleted(backend, registry) -> None:
    ws = _make(size_class="large")
    answer = ts.ensure_workspace_seat(tenant_id="acme", conversation_id="", bundle_id="", skill_name="",
                                      image_stack="code", owner_seat_id="core_w1", workspace_id=ws.id)
    record = registry.get(answer["seat_id"])
    assert record.fields["workspace_id"] == ws.id and record.fields["conversation_id"] == ""
    assert record.fields["size_class"] == "large" and backend.sent[-1]["size_class"] == "large"
    with pytest.raises(ValueError, match="by its id alone"):
        ts.ensure_workspace_seat(tenant_id="acme", conversation_id="c1", bundle_id="", skill_name="",
                                 image_stack="code", owner_seat_id="core_w1", workspace_id=ws.id)
    own.delete("acme", ws.id)
    with pytest.raises(ts.OwnWorkspaceDeleted):
        ts.ensure_workspace_seat(tenant_id="acme", conversation_id="", bundle_id="", skill_name="",
                                 image_stack="code", owner_seat_id="core_w1", workspace_id=ws.id)


def test_the_storage_check_is_the_one_a_new_seat_takes(registry) -> None:
    registry.record_start("workspace_full", role="workspace", tenant_id="acme", host_id="h", owner="core_w1",
                          service_id="code", instance_key="full", snapshot_id="workspace.medium",
                          fields={"conversation_id": "c9", "volume_id": "ws-acme-full", "image_stack": "code"})
    workspace_usage.note_usage("acme", "workspace_full", {"used_bytes": 21 << 30, "total_bytes": 22 << 30})
    with pytest.raises(ts.WorkspaceStorageFull, match="hold 21.00 GiB of its 20.00 GiB"):
        ts.require_workspace_storage("acme")


def test_a_conversation_delete_detaches_and_never_discards_it(backend, registry) -> None:
    ws = _make()
    own.attach("acme", "conv-1", ws, principal_id=ALICE, project_id="default")
    answer = ts.ensure_workspace_seat(tenant_id="acme", conversation_id="", bundle_id="", skill_name="",
                                      image_stack="code", owner_seat_id="core_w1", workspace_id=ws.id)
    with patch("motet.core.execution.workspace_seat_client.end_previews"):
        report = ts.discard_conversation_workspaces(tenant_id="acme", conversation_ids=["conv-1"])
    assert report["discarded"] == [] and registry.get(answer["seat_id"]) is not None
    assert own.attached_id("acme", "conv-1") == "" and own.get("acme", ws.id) is not None


def test_a_delete_forgets_what_the_agents_own_code_was_allowed_there() -> None:
    """A deleted chat's uses go with the chat, and a deleted workspace's with the workspace; nothing else does."""
    ws, kept = _make(), _make(name="kept")
    chat, other = lockbox_uses.conversation_consumer("conv-1"), lockbox_uses.conversation_consumer("conv-2")
    mine, theirs = lockbox_uses.workspace_consumer(ws.id), lockbox_uses.workspace_consumer(kept.id)
    for consumer in (chat, other, mine, theirs, lockbox_uses.ALL_CONVERSATIONS_CONSUMER, "mcp:github"):
        lockbox_uses.set_use("acme", "github", "default", ALICE, consumer)

    def left() -> set:
        return {use["consumer"] for use in lockbox_uses.uses_of("acme", "github", ALICE)}

    with patch("motet.core.execution.workspace_seat_client.end_previews"):
        ts.discard_conversation_workspaces(tenant_id="acme", conversation_ids=["conv-1"])
    assert left() == {other, mine, theirs, lockbox_uses.ALL_CONVERSATIONS_CONSUMER, "mcp:github"}
    own.delete("acme", ws.id)
    assert left() == {other, theirs, lockbox_uses.ALL_CONVERSATIONS_CONSUMER, "mcp:github"}


def test_a_delete_stands_when_the_use_records_cannot_be_forgotten(monkeypatch: pytest.MonkeyPatch) -> None:
    ws = _make()

    def _down(*_a: Any, **_k: Any) -> int:
        raise ConnectionError("valkey is down")

    monkeypatch.setattr(lockbox_uses, "forget_consumers", _down)
    own.delete("acme", ws.id)
    assert own.get("acme", ws.id) is None
    with patch("motet.core.execution.workspace_seat_client.end_previews"):
        assert ts.discard_conversation_workspaces(tenant_id="acme", conversation_ids=["conv-1"])["success"] is True


# --- a call ---


def _resolve(conversation: str = "conv-1", principal: str = ALICE, kept: str = workspace_exec.CONVERSATION,
             **kw: Any) -> workspace_exec.Workspace:
    with patch.object(workspace_exec, "_spawn_parent", kw.pop("parent", lambda c, t: None)):
        return workspace_exec.resolve_workspace(None, kept=kept, tenant_id="acme", conversation_id=conversation,
                                                command_id="cmd-1", image_stack="code", principal_id=principal, **kw)


def test_a_conversations_code_runs_in_the_attached_workspace_for_its_owner_only() -> None:
    ws = _make()
    assert _resolve().workspace_id == ""  # nothing attached: the conversation's own
    own.attach("acme", "conv-1", ws, principal_id=ALICE, project_id="default")
    workspace = _resolve()
    assert workspace.workspace_id == ws.id and workspace.conversation_id == "conv-1"
    with pytest.raises(workspace_exec.WorkspaceRefused, match="not this call's person's"):
        _resolve(principal=BOB)
    with pytest.raises(workspace_exec.WorkspaceRefused, match="not this call's person's"):
        _resolve(principal=None)
    # A skill workspace stays the conversation's.
    skill = _resolve(kept=workspace_exec.SKILL, bundle_id="acme", skill_name="pdf")
    assert skill.workspace_id == "" and skill.skill_name == "pdf"
    # A spawn child works in its parent's attachment.
    assert _resolve(conversation="child-1", parent=lambda c, t: "conv-1").workspace_id == ws.id


def test_another_persons_workspace_cannot_be_attached_and_a_deleted_one_refuses() -> None:
    bobs = _make(owner=BOB, name="bobs")
    with pytest.raises(own.OwnWorkspaceRefused, match="only its owner"):
        own.attach("acme", "conv-1", bobs, principal_id=ALICE, project_id="default")
    ws = _make()
    own.attach("acme", "conv-1", ws, principal_id=ALICE, project_id="default")
    own.delete("acme", ws.id)
    assert own.attached_id("acme", "conv-1") == ""  # the delete detached it
    own.attach("acme", "conv-2", _make(name="second"), principal_id=ALICE, project_id="default")
    with patch.object(own, "get", return_value=None):
        with pytest.raises(workspace_exec.WorkspaceRefused, match="was deleted"):
            _resolve(conversation="conv-2")


def test_only_its_owner_resets_it_not_a_tool_call() -> None:
    ws = _make()
    own.attach("acme", "conv-1", ws, principal_id=ALICE, project_id="default")
    with pytest.raises(workspace_exec.WorkspaceRefused, match="only they reset it"):
        workspace_exec.reset(_resolve())


def test_its_session_opens_the_seat_keyed_on_its_id() -> None:
    ws = _make()
    own.attach("acme", "conv-1", ws, principal_id=ALICE, project_id="default")
    with patch.object(workspace_exec, "open_workspace_seat") as opened:
        workspace_exec._session(_resolve())
    assert opened.call_args.kwargs["workspace_id"] == ws.id and opened.call_args.kwargs["conversation_id"] == ""


# --- the idle pass ---


def _seat(registry: sr.SeatRegistry, ws: own.OwnWorkspace, backend: FirecrackerSeatBackend) -> str:
    seat_id = own.seat_id("acme", ws.id)
    registry.record_start(seat_id, role="workspace", tenant_id="acme", host_id=backend.registry_host_id, owner="core_w1", service_id="code",
                          instance_key=seat_id[-4:], snapshot_id="workspace.medium",
                          fields={"conversation_id": "", "workspace_id": ws.id, "volume_id": f"ws-acme-{seat_id[-4:]}",
                                  "image_stack": "code"})
    registry.record_release(seat_id, "hibernated", snapshot_id="workspace.medium")
    return seat_id


def test_the_idle_pass_keeps_it_past_the_seat_ttl_and_retires_it_past_its_days(backend, registry, monkeypatch) -> None:
    monkeypatch.setenv("MOTET_WORKSPACE_RETIRE_TTL_S", "60")
    monkeypatch.setattr(tenant_idle, "_domain_tenants", lambda _e: {"acme"})
    now = time.time()
    ws = own.create("acme", project_id="default", owner_id=ALICE, name="kept", retire_after_days=2, now=now - 3 * 86400)
    seat_id = _seat(registry, ws, backend)
    record = registry.get(seat_id)
    assert tenant_idle.workspace_retires_at(record, ttl=60, now=now + 3600) is None  # no seat TTL for it
    workspace_usage.note_usage("acme", seat_id, {"used_bytes": 1, "total_bytes": 2}, now=now - 86400)  # a call a day ago
    report = tenant_idle.retire_idle_workspaces(now=now + 3600)
    assert report["own_retired"] == [] and registry.get(seat_id) is not None  # the call reset its clock
    report = tenant_idle.retire_idle_workspaces(now=now + 2 * 86400)
    assert report["own_retired"] == [ws.id] and seat_id in report["retired"]
    assert own.get("acme", ws.id) is None and registry.get(seat_id) is None


def test_a_seat_whose_record_is_gone_is_discarded_and_stale_attachments_dropped(backend, registry, monkeypatch) -> None:
    monkeypatch.setattr(tenant_idle, "_domain_tenants", lambda _e: {"acme"})
    ws = _make()
    seat_id = _seat(registry, ws, backend)
    kept = _make(name="kept")
    own.attach("acme", "conv-gone", kept, principal_id=ALICE, project_id="default")
    own.attach("acme", "conv-live", kept, principal_id=ALICE, project_id="default")
    workspace_tombstones.mark_conversations_deleted("acme", ["conv-gone"])
    own._client().hdel(own._key("acme", own.OWN_LOGICAL), ws.id)  # an owner's delete whose discard failed
    report = tenant_idle.retire_idle_workspaces()
    assert seat_id in report["retired"] and registry.get(seat_id) is None, report
    assert own.attachments("acme") == {"conv-live": kept.id}


def test_records_that_cannot_be_read_keep_their_seats(backend, registry, monkeypatch) -> None:
    monkeypatch.setattr(tenant_idle, "_domain_tenants", lambda _e: {"acme"})
    seat_id = _seat(registry, _make(), backend)
    with patch.object(own, "all_workspaces", side_effect=ConnectionError("valkey down")):
        report = tenant_idle.retire_idle_workspaces()
    assert "own:acme" in report["errors"] and registry.get(seat_id) is not None
