"""
Motet - Action record tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-17

Description:
    The action record (``motet.core.oversight.action_record`` and the
    activity record's ``actions`` level):

    - a scope covers its project and agent; the longest retention wins;
    - turning it on writes its Audit row first and projects the scopes with
      the organization's setting; the recorder reads them, and a switch to
      ``off`` re-projects so entries keep their clear part only;
    - a finished tool call where the record is on appends one entry: the
      tool, its target system, the agent and the approval in clear, its
      arguments and result sealed; a turn's entry seals its message and
      reply; a call through
      ``core.tool_call`` is left to its target's own
      entry; nothing is appended where the record is off;
    - a reviewer's grant opens an entry in its project under
      ``with_reason`` (basis ``review``), never under ``off``;
    - the members' notice says the record is on and that reviewers read it.

Dependencies:
    - pytest; tests.fixtures (MemoryRedis, KeyService, memory records)
    - motet.core.oversight.action_record, motet.core.activity, motet.core.audit.events

Usage:
    pytest tests/unit/core/oversight/test_action_record.py -q
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from motet.core.activity import record, store
from motet.core.oversight import action_record
from motet.core.oversight.action_record import RecordScope, scope_for
from motet.core.security.encrypted_payload_store import SyncEncryptedPayloadStore
from tests.fixtures.memory_redis import MemoryRedis
from tests.fixtures.sealed_command_store import KeyService

SECRET = "refund order 4411 to ada@example.com"
TOOL_ENVELOPE = {"command_id": "cmd-1", "command_type": "core.tool_execution", "tenant_id": "acme",
                 "project_id": "default", "principal_id": "ada", "conversation_id": "c-1", "task_id": "t-1",
                 "metadata": {"agent_id": "core.default.spawn-0", "oversight_agent_id": "core.default"}}


@pytest.fixture
def redis(monkeypatch: pytest.MonkeyPatch, memory_records: Dict[str, Any]) -> MemoryRedis:
    client = MemoryRedis()
    sealer = SyncEncryptedPayloadStore(service_name="sealed_record", redis_client=client, encryption_service=KeyService())
    monkeypatch.setattr("motet.core.privacy.sealed_record._store", lambda: sealer)
    monkeypatch.setattr(record, "_client", lambda: client)
    monkeypatch.setattr(action_record, "_redis", lambda: client)
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", lambda *_a, **_k: client)
    monkeypatch.setattr("motet.core.audit.events._emit_sync", lambda fields, strict=False: None)
    memory_records["tenant"].seed("acme", "research")
    record._scope_cache.clear()
    action_record.forget_cache()
    return client


@pytest.fixture
def rows(monkeypatch: pytest.MonkeyPatch) -> List[Dict[str, Any]]:
    written: List[Dict[str, Any]] = []
    monkeypatch.setattr("motet.core.audit.events.record_api_action",
                        lambda envelope, strict=False: written.append({**envelope, "strict": strict}))
    return written


def _set_off(memory_records: Dict[str, Any]) -> None:
    tenant = memory_records["tenant"].get_tenant("acme")
    memory_records["tenant"].update_tenant({**tenant, "admin_data_access": "off"})


def _entries(redis: MemoryRedis) -> List[Dict[str, Any]]:
    out = []
    for entry_id, fields in redis.xrange(record.stream_key("acme")):
        decoded = {k.decode() if isinstance(k, bytes) else k: v.decode() if isinstance(v, bytes) else v
                   for k, v in fields.items()}
        row = store.row_from_activity_event(entry_id, decoded)
        assert row is not None
        if row["sealed"]:
            row["sealed"] = json.loads(row["sealed"])
        out.append(row)
    return out


def _tool_call(tool: str = "mcp.shop.refund", approval_id: str = "") -> None:
    from motet.core.audit.events import CommandAuditRecorder

    data = SimpleNamespace(model_dump=lambda mode: {"tool_name": tool, "parameters": {"note": SECRET},
                                                    "tool_call_id": "call_1"})
    recorder = CommandAuditRecorder(envelope=dict(TOOL_ENVELOPE), enabled=True, subject={"tool_name": tool},
                                    command=SimpleNamespace(data=data))
    if approval_id:
        recorder.note_approval(approval_id)
    recorder.finished({"status": "completed", "result": {"status": "success", "data": {"refunded": SECRET}}})


def test_a_scope_covers_its_project_and_agent_and_the_longest_retention_wins() -> None:
    scopes = [RecordScope("s1", "acme", 30), RecordScope("s2", "acme", 120, project_id="default"),
              RecordScope("s3", "acme", 365, project_id="default", agent_id="sales.bot")]
    assert scope_for(scopes, "default", "core.default") == 120
    assert scope_for(scopes, "default", "sales.bot") == 365
    assert scope_for(scopes, "research", "sales.bot") == 30
    assert scope_for(scopes[1:], "research", "core.default") is None


def test_turning_it_on_audits_first_and_projects_with_the_setting(redis: MemoryRedis, rows: List[Dict[str, Any]],
                                                                  memory_records: Dict[str, Any]) -> None:
    with pytest.raises(action_record.ActionRecordError):
        action_record.add_scope("acme", actor="admin", retention_days=3)
    scope = action_record.add_scope("acme", actor="admin", project_id="default")
    assert scope.retention_days == 90 and rows[-1]["command_type"] == "action_record.scope_added" and rows[-1]["strict"]
    with pytest.raises(action_record.ActionRecordError):
        action_record.add_scope("acme", actor="admin", project_id="default", retention_days=30)
    assert action_record.actions_scope("acme", "default", "core.default") == action_record.ActionScope(90, True)
    assert action_record.actions_scope("acme", "research", "core.default") is None

    _set_off(memory_records)
    action_record.setting_changed("acme")
    assert action_record.actions_scope("acme", "default", "core.default") == action_record.ActionScope(90, False)

    assert action_record.remove_scope("acme", scope.scope_id, actor="admin") is not None
    assert rows[-1]["command_type"] == "action_record.scope_removed"
    assert action_record.actions_scope("acme", "default", "core.default") is None


def test_a_tool_call_is_recorded_with_its_content_sealed(redis: MemoryRedis, rows: List[Dict[str, Any]]) -> None:
    _tool_call()
    assert _entries(redis) == []  # off until a tenant admin turns it on
    action_record.add_scope("acme", actor="admin", project_id="default", retention_days=30)
    _tool_call(approval_id="appr-1")
    raw = json.dumps([{k: str(v) for k, v in f.items()} for _i, f in redis.xrange(record.stream_key("acme"))])
    assert SECRET not in raw
    (entry,) = _entries(redis)
    assert (entry["level"], entry["tool_name"], entry["target"], entry["agent_id"], entry["approval_id"]) == \
        ("actions", "mcp.shop.refund", "mcp.shop", "core.default", "appr-1")
    kept = datetime.fromisoformat(entry["expires_at"]) - datetime.fromisoformat(entry["created_at"])
    assert kept.days == 30
    content = store.open_entry(entry)
    assert content["data"]["parameters"] == {"note": SECRET} and content["outcome"] == {"refunded": SECRET}


def test_under_off_an_entry_keeps_its_clear_part_only(redis: MemoryRedis, rows: List[Dict[str, Any]],
                                                     memory_records: Dict[str, Any]) -> None:
    _set_off(memory_records)
    action_record.add_scope("acme", actor="admin")
    _tool_call()
    (entry,) = _entries(redis)
    assert entry["tool_name"] == "mcp.shop.refund" and entry["sealed"] is None


def test_a_call_through_core_tool_call_is_left_to_its_target(redis: MemoryRedis, rows: List[Dict[str, Any]]) -> None:
    action_record.add_scope("acme", actor="admin")
    _tool_call(tool="core.tool_call")
    assert _entries(redis) == []


def test_a_tool_call_is_recorded_under_its_oversight_agent_not_its_label(redis: MemoryRedis,
                                                                        rows: List[Dict[str, Any]]) -> None:
    """The record is kept for one agent only: a call labelled with that agent, in no turn of it, is not recorded."""
    from motet.core.audit.events import CommandAuditRecorder

    action_record.add_scope("acme", actor="admin", agent_id="sales.bot")

    def call(metadata: Dict[str, Any]) -> None:
        data = SimpleNamespace(model_dump=lambda mode: {"tool_name": "mcp.shop.refund", "parameters": {}})
        CommandAuditRecorder(envelope={**TOOL_ENVELOPE, "metadata": metadata}, enabled=True,
                             subject={"tool_name": "mcp.shop.refund"}, command=SimpleNamespace(data=data)).finished(
            {"status": "completed", "result": {"status": "success", "data": {}}})

    call({"agent_id": "sales.bot", "parent_agent_id": "sales.bot"})
    assert _entries(redis) == []
    call({"agent_id": "sales.bot.spawn-0", "oversight_agent_id": "sales.bot"})
    (entry,) = _entries(redis)
    assert entry["agent_id"] == "sales.bot"


def test_a_turn_seals_its_message_and_reply(redis: MemoryRedis, rows: List[Dict[str, Any]]) -> None:
    from motet.core.audit.events import CommandAuditRecorder

    action_record.add_scope("acme", actor="admin", agent_id="sales.bot")
    data = SimpleNamespace(agent_id="sales.bot", model_dump=lambda mode: {
        "agent_id": "sales.bot", "messages": [{"role": "user", "content": "Refund order 4411"}]})
    envelope = {**TOOL_ENVELOPE, "command_type": "core.agent_turn", "metadata": {}}
    recorder = CommandAuditRecorder(envelope=envelope, enabled=True, command=SimpleNamespace(data=data))
    recorder.finished({"status": "completed",
                       "result": {"status": "success", "data": {"agent_id": "sales.bot", "final_response": "Done"}}})
    (entry,) = _entries(redis)
    assert entry["command_type"] == "core.agent_turn" and entry["agent_id"] == "sales.bot" and not entry["tool_name"]
    assert store.open_entry(entry) == {"data": {"message": "Refund order 4411"}, "outcome": {"reply": "Done"}}


def test_a_reviewer_opens_entries_in_their_project_under_with_reason_only() -> None:
    from motet.core.privacy.access import (
        AccessBasis, AccessRefused, Item, ItemKind, Reader, content_access,
    )
    from motet.core.privacy.grants import Grant, GrantKind
    from motet.core.tenancy.admin_data_access import AdminDataAccess

    now = datetime.now(timezone.utc)
    grant = Grant(grant_id="g-r", tenant_id="acme", kind=GrantKind.REVIEWER, holder_id="rita", granted_by="admin",
                  starts_at=now, project_id="default")
    reader = Reader(principal_id="rita", project_id="default")
    entry = Item(ItemKind.ACTION, "e1", "ada", "acme", "default", agent_id="core.default")
    access = content_access(reader, entry, setting=AdminDataAccess.WITH_REASON, grants=[grant])
    assert access.basis is AccessBasis.REVIEW and access.grant_id == "g-r" and access.recorded
    with pytest.raises(AccessRefused):
        content_access(reader, entry, setting=AdminDataAccess.OFF, grants=[grant])
    with pytest.raises(AccessRefused):
        content_access(reader, Item(ItemKind.ACTION, "e2", "ada", "acme", "research"),
                       setting=AdminDataAccess.WITH_REASON, grants=[grant])
    with pytest.raises(AccessRefused):  # never a person's files
        content_access(reader, Item(ItemKind.FILE, "f1", "ada", "acme", "default"),
                       setting=AdminDataAccess.WITH_REASON, grants=[grant])


def test_the_notice_says_the_record_is_on_and_reviewed(redis: MemoryRedis, rows: List[Dict[str, Any]],
                                                       memory_records: Dict[str, Any]) -> None:
    from motet.core.oversight.tool_policy import REVIEW_TEXT, oversight_notice
    from motet.core.privacy.grants import Grant, GrantKind

    assert oversight_notice("acme", "default").record_text is None
    action_record.add_scope("acme", actor="admin", project_id="default", retention_days=60)
    memory_records["access_grants"].create(Grant(grant_id="g-r", tenant_id="acme", kind=GrantKind.REVIEWER,
                                                 holder_id="rita", granted_by="admin",
                                                 starts_at=datetime.now(timezone.utc)))
    notice = oversight_notice("acme", "default")
    assert notice.record_text is not None and "60 days" in notice.record_text and notice.review_text == REVIEW_TEXT
    assert oversight_notice("acme", "research").record_text is None
    _set_off(memory_records)
    notice = oversight_notice("acme", "default")
    assert notice.review_text is None and notice.record_text is not None and "not what was said" in notice.record_text


