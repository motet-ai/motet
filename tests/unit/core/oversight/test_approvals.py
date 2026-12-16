"""
Motet - Approvals tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-25

Description:
    A request is appended with its Audit row (arguments sealed, the tool's
    name in clear) and ingested into the record; until a project has
    approvers its organization's admins decide, then only its approvers
    (the person too, when they are one); approving records what was
    approved for the resumed task (edited arguments in place of the
    model's) and resumes the turn with no refusals; rejecting resumes it
    with a refusal for each gated call; a request is decided once;
    expiry refuses requests past their end (a tenant whose Valkey sleeps
    waits for its wake, counted, and no approval is taken past the end
    meanwhile); ``approved_for_task`` matches
    the tool and its exact arguments only; a request and a decision are
    announced on the tenant's event stream with ids and tool names, never
    the arguments or the note.

Dependencies:
    - motet.core.oversight.approvals; tests.fixtures (memory records, MemoryRedis, KeyService)

Usage:
    pytest tests/unit/core/oversight/test_approvals.py -q
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from motet.core.oversight import approvals
from motet.core.oversight.approvals import ApprovalError, Decision, Status
from motet.core.security.encrypted_payload_store import SyncEncryptedPayloadStore
from tests.fixtures.memory_redis import MemoryRedis
from tests.fixtures.sealed_command_store import KeyService

ADA = SimpleNamespace(tenant_id="acme", principal_id="ada", project_id="default", conversation_id="c1", task_id="t1")
CALLS = [
    {"tool_call_id": "call_1", "tool_name": "core.tool_call",
     "parameters": {"tool_name": "mcp.github.create_issue", "parameters": {"title": "Broken"}}},
    {"tool_call_id": "call_2", "tool_name": "core.web_search", "parameters": {"query": "status"}},
]


@pytest.fixture
def redis(monkeypatch: pytest.MonkeyPatch) -> MemoryRedis:
    client = MemoryRedis()
    sealer = SyncEncryptedPayloadStore(service_name="sealed_record", redis_client=client, encryption_service=KeyService())
    monkeypatch.setattr("motet.core.privacy.sealed_record._store", lambda: sealer)
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_portal_redis_client", lambda *_a, **_k: client)
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", lambda *_a, **_k: client)
    return client


@pytest.fixture(autouse=True)
def events(monkeypatch: pytest.MonkeyPatch) -> List[Dict[str, Any]]:
    published: List[Dict[str, Any]] = []
    monkeypatch.setattr("motet.core.workers.core_events.publish_core_event",
                        lambda kind, data, **kw: published.append({"kind": kind, "data": data, **kw}))
    return published


@pytest.fixture
def rows(monkeypatch: pytest.MonkeyPatch) -> List[Dict[str, Any]]:
    written: List[Dict[str, Any]] = []
    monkeypatch.setattr("motet.core.audit.events.record_api_action",
                        lambda envelope, strict=False: written.append({**envelope, "strict": strict}))
    return written


def _requested(redis: MemoryRedis) -> approvals.Approval:
    approval = approvals.request_approval(ADA, checkpoint_id="cp1", calls=CALLS, gated_ids={"call_1"},
                                          agent_id="core.default")
    (entry,) = redis.xrange(approvals.stream_key("acme"))
    fields = {k.decode() if isinstance(k, bytes) else k: v.decode() if isinstance(v, bytes) else v
              for k, v in entry[1].items()}
    row = approvals.row_from_request_event(entry[0], fields)
    assert row is not None
    approvals.write_requests(None, [row])
    stored = approvals.get_approval_record().get("acme", approval.approval_id)
    assert stored is not None
    return stored


def test_a_request_is_audited_sealed_and_ingested(redis: MemoryRedis, rows: List[Dict[str, Any]]) -> None:
    approval = _requested(redis)
    assert approval.tool_names == ("mcp.github.create_issue",) and approval.pending
    assert (rows[0]["command_type"], rows[0]["strict"], rows[0]["subject_id"]) == ("approval.requested", True, "ada")
    raw = json.dumps(redis.xrange(approvals.stream_key("acme")), default=str)
    assert "Broken" not in raw  # the arguments are sealed
    calls = approvals.open_calls(approval)
    assert [(c["tool_name"], c["parameters"], c["gated"]) for c in calls] == [
        ("mcp.github.create_issue", {"title": "Broken"}, True), ("core.web_search", {"query": "status"}, False)]


def test_admins_decide_until_the_project_has_approvers(redis: MemoryRedis, rows: List[Dict[str, Any]]) -> None:
    from motet.core.privacy.grants import Grant, GrantKind, get_grant_record

    approval = _requested(redis)
    assert approvals.can_decide(approval, principal_id="admin", own_tenant_admin=True)
    assert not approvals.can_decide(approval, principal_id="bob", own_tenant_admin=False)
    get_grant_record().create(Grant(grant_id="g1", tenant_id="acme", kind=GrantKind.APPROVER, holder_id="ada",
                                    granted_by="admin", starts_at=datetime.now(timezone.utc) - timedelta(minutes=1),
                                    project_id="default"))
    assert approvals.can_decide(approval, principal_id="ada", own_tenant_admin=False)  # their own turn too
    assert not approvals.can_decide(approval, principal_id="admin", own_tenant_admin=True)


def test_approving_records_what_runs_and_resumes_the_turn(redis: MemoryRedis, rows: List[Dict[str, Any]],
                                                         monkeypatch: pytest.MonkeyPatch) -> None:
    approval = _requested(redis)
    started: List[Any] = []
    told: List[Any] = []
    monkeypatch.setattr("motet.core.records.changed.records_changed", lambda tid, records, **kw: told.append((tid, set(records))))
    decided = approvals.decide("acme", approval.approval_id, Decision.APPROVE, actor="lead",
                               edits={"call_1": {"title": "Broken login"}}, redis=redis, start=started.append)
    assert told == [("acme", {"approvals"})]  # once, after the resumed task is recorded
    assert decided.status is Status.APPROVED and decided.edited and decided.resume_task_id
    assert rows[-1]["command_type"] == "approval.approved" and "edited" in rows[-1]["detail"]
    (command,) = started
    assert command.data.observations == [] and command.data.parameter_overrides == {"call_1": {"title": "Broken login"}}
    assert command.distributed_context.principal_id == "ada"  # the turn resumes as its person
    task = decided.resume_task_id
    assert approvals.approved_for_task("acme", task, "mcp.github.create_issue", {"title": "Broken login"}, redis=redis)
    assert not approvals.approved_for_task("acme", task, "mcp.github.create_issue", {"title": "Broken"}, redis=redis)
    assert not approvals.approved_for_task("acme", "other-task", "mcp.github.create_issue",
                                           {"title": "Broken login"}, redis=redis)
    with pytest.raises(ApprovalError) as second:
        approvals.decide("acme", approval.approval_id, Decision.REJECT, actor="admin", redis=redis,
                         start=started.append)
    assert second.value.code is approvals.ApprovalErrorCode.NOT_PENDING
    assert len(told) == 1  # a refused decision publishes nothing


def test_rejecting_refuses_the_gated_calls(redis: MemoryRedis, rows: List[Dict[str, Any]]) -> None:
    approval = _requested(redis)
    started: List[Any] = []
    with pytest.raises(ApprovalError):
        approvals.decide("acme", approval.approval_id, Decision.REJECT, actor="lead", edits={"call_1": {}},
                         redis=redis, start=started.append)
    approvals.decide("acme", approval.approval_id, Decision.REJECT, actor="lead", note="Not today",
                     redis=redis, start=started.append)
    (command,) = started
    (refusal,) = command.data.observations
    assert refusal["tool_call_id"] == "call_1" and "did not approve" in refusal["content"]
    assert "Not today" in refusal["content"]
    assert redis.get(approvals.decided_key("acme", command.distributed_context.task_id)) is None


def test_requests_past_their_end_expire_as_refusals(redis: MemoryRedis, rows: List[Dict[str, Any]]) -> None:
    approval = _requested(redis)
    started: List[Any] = []
    assert approvals.expire_due(now=approval.created_at + timedelta(hours=1), start=started.append) == \
        {"expired": 0, "failed": 0, "waiting_asleep": 0}
    assert approvals.expire_due(now=approval.expires_at + timedelta(seconds=1), start=started.append) == \
        {"expired": 1, "failed": 0, "waiting_asleep": 0}
    assert approvals.get_approval_record().get("acme", approval.approval_id).status is Status.EXPIRED
    assert "24 hours" in started[0].data.observations[0]["content"]
    assert rows[-1]["command_type"] == "approval.expired"


def test_a_sleeping_tenants_request_past_its_end_waits_for_its_wake(
        redis: MemoryRedis, rows: List[Dict[str, Any]], monkeypatch: pytest.MonkeyPatch) -> None:
    """The expiry pass is no work of the tenant: a sleeping one's request stays pending (no row, no resume)."""
    from motet.core.distributed import tenant_valkey_sleep

    approval = _requested(redis)
    asleep = {"acme"}
    monkeypatch.setattr(tenant_valkey_sleep, "asleep_not_woken", lambda: frozenset(asleep))
    started: List[Any] = []
    after_end = approval.expires_at + timedelta(seconds=1)
    assert approvals.expire_due(now=after_end, start=started.append) == {"expired": 0, "failed": 0,
                                                                          "waiting_asleep": 1}
    assert approvals.get_approval_record().get("acme", approval.approval_id).pending
    assert started == [] and rows[-1]["command_type"] == "approval.requested"
    asleep.clear()  # it woke
    assert approvals.expire_due(now=after_end, start=started.append) == {"expired": 1, "failed": 0,
                                                                          "waiting_asleep": 0}


def test_a_request_past_its_end_is_never_approved_before_the_expiry_pass_reaches_it(
        redis: MemoryRedis, rows: List[Dict[str, Any]]) -> None:
    """A sleeping tenant's request waits past its end for the pass; an approval meanwhile is refused, nothing runs."""
    from dataclasses import replace

    approval = _requested(redis)
    record = approvals.get_approval_record()
    past = replace(approval, expires_at=datetime.now(timezone.utc) - timedelta(seconds=1))
    record.get = lambda tenant_id, approval_id: past  # type: ignore[method-assign]
    started: List[Any] = []
    with pytest.raises(ApprovalError) as refused:
        approvals.decide("acme", approval.approval_id, Decision.APPROVE, actor="lead", redis=redis,
                         start=started.append)
    assert refused.value.code is approvals.ApprovalErrorCode.NOT_PENDING and "reached its end" in str(refused.value)
    assert started == [] and rows[-1]["command_type"] == "approval.requested"
    del record.get  # the stored row: still pending, nothing decided
    assert record.get("acme", approval.approval_id).pending


def test_a_request_and_its_decision_are_announced_without_content(redis: MemoryRedis, rows: List[Dict[str, Any]],
                                                                   events: List[Dict[str, Any]]) -> None:
    from motet_sdk.events import ApprovalDecided, ApprovalRequested, catalog_model

    approval = _requested(redis)
    approvals.decide("acme", approval.approval_id, Decision.REJECT, actor="lead", note="secret reason",
                     redis=redis, start=lambda _c: None)
    assert [e["kind"] for e in events] == ["core.approval_requested", "core.approval_decided"]
    requested, decided = events
    assert requested["data"]["tool_names"] == ["mcp.github.create_issue"] and requested["tenant_id"] == "acme"
    assert (decided["data"]["status"], decided["data"]["decided_by"]) == ("rejected", "lead")
    assert "Broken" not in json.dumps(events) and "secret reason" not in json.dumps(events)
    assert catalog_model("core.approval_requested") is ApprovalRequested
    assert catalog_model("core.approval_decided") is ApprovalDecided
    ApprovalRequested.model_validate({"event_id": "e1", "kind": "core.approval_requested", "source": "approvals",
                                      "timestamp": "2026-10-25T00:00:00Z", "data": {**requested["data"], "tenant_id": "acme"}})
