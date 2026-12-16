"""
Motet - Command Audit Event Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-25

Description:
    The write side of the command audit record. A dispatch appends a
    ``dispatched`` event naming the command, tenant, principal, parent and
    target worker to ``{tid}:audit:events``; the executing worker appends
    ``started`` and a final event whose status follows the body's outcome
    (completed, failed including an error inside a completed envelope,
    cancelled, suspended with its resume epoch, failed when the body
    raises). A model call's row names the model it resolved
    (``note_model``), not the model settings its envelope inherited.
    Nothing is emitted when audit is off, and no payload reaches an event.
    Rows are placed by the envelope's ``created_at``. A row for a tenant
    whose Valkey answers ``ASLEEP`` goes to the platform's stream for
    tenants' rows, strict or not.

Dependencies:
    - motet.core.audit.events: emitters and status mapping
    - motet.core.audit.store: row_from_event, partition helpers
    - motet.core.workers.command_tasks: the execute wrapper

Usage:
    pytest tests/unit/audit/test_audit_events.py -q

Notes:
    - Redis is a recording fake; MOTET_AUDIT_ENABLED is set per test.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Dict, List

import pytest

from motet.core.audit import events as ev
from motet.core.audit.store import month_start, next_month, parse_created_at, partition_name, row_from_event

ENVELOPE = {
    "command_id": "cmd-1", "command_type": "core.tool_execution", "task_id": "task-1",
    "conversation_id": "conv-1", "tenant_id": "acme", "principal_id": "user-1", "project_id": "default",
    "parent_command_id": None, "created_at": "2026-09-25T12:00:00.123456",
    "metadata": {"agent_id": "core.default", "model_provider": "openai", "model_name": "gpt-x"},
}


def _transport(**overrides: Any) -> str:
    return json.dumps({"envelope": {**ENVELOPE, **overrides}, "data": {"secret_payload": "never-recorded"}})


class _Stream:
    def __init__(self) -> None:
        self.added: List[tuple] = []

    def xadd(self, key: str, fields: Dict[str, str], **kw: Any) -> str:
        self.added.append((key, dict(fields), kw))
        return "1-0"


@pytest.fixture()
def stream(monkeypatch: pytest.MonkeyPatch) -> _Stream:
    fake = _Stream()
    monkeypatch.setenv("MOTET_AUDIT_ENABLED", "true")
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", lambda *_a, **_k: fake)
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_portal_redis_client", lambda *_a, **_k: fake)
    return fake


async def test_a_dispatch_appends_one_event_to_the_tenants_stream(stream: _Stream) -> None:
    await ev.emit_dispatched(_transport(), queue_name="worker.core_seat1")
    ((key, fields, kw),) = stream.added
    assert key == "acme:audit:events" and kw["approximate"] is True and kw["maxlen"] >= 1000
    assert fields["event"] == "dispatched" and fields["side"] == "dispatch" and fields["worker_id"] == "core_seat1"
    assert fields["root_command_id"] == "cmd-1"  # no parent: its own root
    assert fields["agent_id"] == "core.default" and fields["model_name"] == "gpt-x"
    assert "never-recorded" not in json.dumps(stream.added)


async def test_a_child_names_its_parent_and_leaves_the_root_to_ingest(stream: _Stream) -> None:
    await ev.emit_dispatched(_transport(command_id="cmd-2", parent_command_id="cmd-1"), queue_name="command_processing")
    fields = stream.added[0][1]
    assert fields["parent_command_id"] == "cmd-1" and fields["root_command_id"] == "" and fields["worker_id"] == ""


async def test_nothing_is_emitted_when_audit_is_off(stream: _Stream, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOTET_AUDIT_ENABLED", "false")
    await ev.emit_dispatched(_transport(), queue_name="worker.w")
    recorder = ev.CommandAuditRecorder.from_transport(_transport(), worker_id="w")
    recorder.started()
    recorder.finished({"status": "completed"})
    assert stream.added == []


async def test_a_stream_failure_never_reaches_the_command(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Down:
        def xadd(self, *a: Any, **k: Any) -> None:
            raise ConnectionError("valkey down")

    monkeypatch.setenv("MOTET_AUDIT_ENABLED", "true")
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", lambda *_a, **_k: _Down())
    await ev.emit_dispatched(_transport(), queue_name="worker.w")  # no exception


@pytest.mark.parametrize(
    "outcome, expected",
    [
        ({"status": "completed", "result": {"status": "success"}}, ("completed", "")),
        ({"status": "completed", "result": {"status": "error", "error": {"type": "ValueError"}}}, ("failed", "ValueError")),
        ({"status": "completed", "cancelled": True}, ("cancelled", "")),
        ({"status": "suspended", "resume_epoch": 2}, ("suspended", "")),
        ({"status": "error", "error_type": "TimeoutError"}, ("failed", "TimeoutError")),
        (None, ("failed", "UnhandledError")),
    ],
)
def test_the_final_status_follows_the_outcome(outcome: Any, expected: tuple) -> None:
    assert ev.outcome_status(outcome) == expected


def test_the_execute_side_reports_start_and_end(stream: _Stream, monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.workers import command_tasks as ct

    monkeypatch.setattr("motet.core.workers.worker_utils.get_worker_id", lambda: "core_seat1")
    monkeypatch.setattr(ct, "_process_distributed_command_body",
                        lambda data, worker_id, **_k: {"status": "suspended", "resume_epoch": 3, "execution_time_ms": 42})
    assert ct._process_distributed_command_sync(_transport(resume_epoch=2))["status"] == "suspended"
    started, finished = (fields for _key, fields, _kw in stream.added)
    assert (started["event"], started["side"], started["worker_id"], started["resume_epoch"]) == ("started", "execute", "core_seat1", "2")
    assert (finished["event"], finished["resume_epoch"], finished["duration_ms"]) == ("suspended", "3", "42")


def test_a_body_that_raises_is_recorded_failed_and_still_raises(stream: _Stream, monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.workers import command_tasks as ct

    def _boom(data: str, worker_id: str, **_k: Any) -> Dict[str, Any]:
        raise RuntimeError("worker died")

    monkeypatch.setattr(ct, "_process_distributed_command_body", _boom)
    with pytest.raises(RuntimeError):
        ct._process_distributed_command_sync(_transport())
    assert [f["event"] for _k, f, _kw in stream.added] == ["started", "failed"]
    assert stream.added[-1][1]["error_class"] == "UnhandledError"


def test_the_slice_records_the_grant_it_ran_under_by_jti(stream: _Stream, monkeypatch: pytest.MonkeyPatch) -> None:
    """ADR-0158 slice 5: the audit row names the grant (its jti), never the grant itself."""
    from motet.core.security.user_grant_token import UserGrantToken
    from motet.core.workers import command_tasks as ct

    grant = UserGrantToken("e30.eyJqdGkiOiJqdGktMSIsInN1YiI6InUxIn0.sig")

    def _body(data: str, worker_id: str, audit: Any = None) -> Dict[str, Any]:
        audit.note_user_grant(grant)
        return {"status": "success"}

    monkeypatch.setattr(ct, "_process_distributed_command_body", _body)
    ct._process_distributed_command_sync(_transport())
    finished = stream.added[-1][1]
    assert finished["grant_jti"] == "jti-1" and grant.reveal() not in str(finished)
    assert row_from_event(finished)["grant_jti"] == "jti-1"


def test_a_model_call_records_the_model_it_resolved_not_the_one_it_inherited(
        stream: _Stream, monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.workers import command_tasks as ct

    def _model_body(data: str, worker_id: str, **_k: Any) -> Dict[str, Any]:
        ev.note_model("anthropic", "claude-sonnet-4.5")  # what model.py does once it has resolved the call
        return {"status": "success"}

    monkeypatch.setattr(ct, "_process_distributed_command_body", _model_body)
    ct._process_distributed_command_sync(_transport(command_type="core.model_stream"))
    started, finished = (fields for _key, fields, _kw in stream.added)
    # The envelope's model settings are the dispatching turn's; the row takes the resolved one.
    assert (started["model_provider"], started["model_name"]) == ("", "")
    assert (finished["model_provider"], finished["model_name"]) == ("anthropic", "claude-sonnet-4.5")
    row = row_from_event(finished)
    assert (row["model_provider"], row["model_name"]) == ("anthropic", "claude-sonnet-4.5")
    dispatched = ev.dispatched_event({**ENVELOPE, "command_type": "core.model_inference"}, queue_name="worker.w1")
    assert dispatched["model_name"] == ""  # the dispatch side does not know the model either


def test_a_model_note_reaches_only_a_model_commands_own_row(stream: _Stream, monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.workers import command_tasks as ct

    ev.note_model("openai", "gpt-y")  # no slice running: nothing to note, nothing raised

    def _tool_body(data: str, worker_id: str, **_k: Any) -> Dict[str, Any]:
        ev.note_model("openai", "gpt-y")  # a tool that calls a model body directly is not a model call
        return {"status": "success"}

    monkeypatch.setattr(ct, "_process_distributed_command_body", _tool_body)
    ct._process_distributed_command_sync(_transport())
    finished = stream.added[-1][1]
    assert finished["model_name"] == "gpt-x"  # a tool execution keeps the model settings it inherited


def test_an_event_becomes_a_row_keyed_by_the_envelopes_created_at() -> None:
    fields = ev.dispatched_event(ENVELOPE, queue_name="worker.w1")
    row = row_from_event(fields)
    assert row["created_at"] == datetime(2026, 9, 25, 12, 0, 0, 123456, tzinfo=timezone.utc)
    assert row["status"] == "dispatched" and row["dispatched_at"] is not None and row["started_at"] is None
    assert row["recorded_by"] == ["dispatch"] and row["tenant_id"] == "acme" and row["error_class"] is None
    assert row_from_event({**fields, "created_at": "not a time"}) is None
    assert row_from_event({**fields, "tenant_id": ""})["tenant_id"] == "platform"


def test_monthly_partitions_are_named_and_bounded() -> None:
    moment = parse_created_at("2026-12-31T23:59:59")
    start = month_start(moment)
    assert partition_name(start) == "command_events_y2026m12"
    assert next_month(start) == datetime(2027, 1, 1, tzinfo=timezone.utc)


def test_an_api_action_keeps_its_detail_and_a_strict_one_raises_when_unrecorded(
    stream: _Stream, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An admin's reason rides on the row (whitespace collapsed, capped); a strict action fails when unrecorded."""
    envelope = {"command_id": "act-1", "command_type": "api.memory_view",
                "tenant_id": "acme", "principal_id": "admin", "created_at": "2026-10-12T10:00:00",
                "detail": "  Support ticket\n4411 " + "x" * 600, "subject_id": "ada", "access_basis": "reason",
                "item_ref": "memory:ada"}
    ev.record_api_action(envelope)
    _key, fields, _kw = stream.added[-1]
    assert fields["detail"].startswith("Support ticket 4411 x") and len(fields["detail"]) == ev.DETAIL_MAX_CHARS
    row = row_from_event(fields)
    assert row["detail"] == fields["detail"]
    assert (row["subject_id"], row["access_basis"], row["grant_id"], row["item_ref"]) == (
        "ada", "reason", None, "memory:ada")

    class _Down:
        def xadd(self, *a: Any, **k: Any) -> None:
            raise ConnectionError("valkey down")

    monkeypatch.setattr("motet.core.distributed.redis_manager.get_portal_redis_client", lambda *_a, **_k: _Down())
    ev.record_api_action(envelope)  # not strict: swallowed
    with pytest.raises(ConnectionError):
        ev.record_api_action(envelope, strict=True)


class _AsleepTenant(_Stream):
    """A platform pass's client: the tenant's own keys answer ASLEEP (its Valkey sleeps), the platform's take writes."""

    def xadd(self, key: str, fields: Dict[str, str], **kw: Any) -> str:
        if not key.startswith("platform:"):
            raise RuntimeError("ASLEEP tenant 'acme''s Valkey is asleep")
        return super().xadd(key, fields, **kw)


def test_a_row_for_a_sleeping_tenant_goes_to_the_platforms_stream_for_tenants(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A platform pass writes a sleeping tenant's row without waking it, a strict one too; the row names its tenant."""
    fake = _AsleepTenant()
    monkeypatch.setenv("MOTET_AUDIT_ENABLED", "true")
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_portal_redis_client", lambda *_a, **_k: fake)
    envelope = {"command_id": "act-1", "command_type": "keep_awake.stopped", "tenant_id": "acme",
                "principal_id": "platform", "created_at": "2026-11-25T15:17:16", "detail": "workspace_1: lapsed"}
    ev.record_api_action(envelope, strict=True)
    ev.record_api_action({**envelope, "command_id": "act-2"})
    assert [(key, fields["command_id"], fields["tenant_id"]) for key, fields, _kw in fake.added] == [
        ("platform:audit:events:tenants", "act-1", "acme"), ("platform:audit:events:tenants", "act-2", "acme")]
    assert ev.tenant_actions_stream_key() == "platform:audit:events:tenants"


def test_any_other_failure_of_the_tenants_write_fails_a_strict_row_and_writes_nothing_elsewhere(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only ASLEEP moves a row to the platform's stream: a down Valkey still refuses a strict row's action."""

    class _Down(_Stream):
        def xadd(self, key: str, fields: Dict[str, str], **kw: Any) -> str:
            super().xadd(key, fields, **kw)
            raise ConnectionError("Error 111 connecting to the tenant's Valkey")

    fake = _Down()
    monkeypatch.setenv("MOTET_AUDIT_ENABLED", "true")
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_portal_redis_client", lambda *_a, **_k: fake)
    envelope = {"command_id": "act-1", "command_type": "api.memory_view", "tenant_id": "acme",
                "principal_id": "admin", "created_at": "2026-11-25T15:17:16"}
    with pytest.raises(ConnectionError):
        ev.record_api_action(envelope, strict=True)
    assert [key for key, _f, _kw in fake.added] == ["acme:audit:events"]  # never the platform's stream


def test_a_built_command_names_its_tool_workflow_or_agent() -> None:
    from types import SimpleNamespace

    def _cmd(command_type: str, **data: Any) -> Any:
        return SimpleNamespace(data=SimpleNamespace(**data), get_command_type=lambda: command_type)

    assert ev.command_subject(_cmd("core.tool_execution", tool_name="mcp.github.x")) == {"tool_name": "mcp.github.x"}
    assert ev.command_subject(_cmd("core.workflow_execution", workflow_id="research")) == {"workflow_id": "research"}
    assert ev.command_subject(_cmd("core.agent_turn", agent_id="sales.assistant")) == {"agent_id": "sales.assistant"}
    # A turn that names no agent runs the default one; its envelope's metadata often names none at all.
    assert ev.command_subject(_cmd("core.agent_turn", agent_id=None)) == {"agent_id": "core.default"}
    assert ev.command_subject(_cmd("core.model_stream", agent_id="x")) == {}
