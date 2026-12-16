"""
Motet - Device command rules and the person's approval tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-25

Description:
    A ``core.device_shell`` command is held to three layers of rules: the
    organization's command patterns, the person's rules for the device and
    the device's own deny list (``motet.core.devices.shell_policy``). These
    tests pin:

    - the layers: an organization deny beats a person's allow, a person's
      ask and the device's deny apply, a sandboxed command no rule matches
      runs, an unsandboxed one asks, an escalation always asks and is
      refused while the device has it off, ``approve`` adds the approvers;
    - the gate a turn or a workflow reads (``call_gate.gate_calls``): which
      calls wait, who decides, on the device presence says will run them;
    - the request: only the person decides, "always allow" saves their
      rule, the approvers decide after them when a rule says ``approve``,
      their command is never edited, and a refusal says the person refused;
    - an approval binds the command as the broker reads it (defaults filled);
    - the notice: a request nobody showed is announced on the person's
      device once, and not when a client showed it.

Dependencies:
    - tests.fixtures.memory_redis: presence, rules, the request stream and what was decided
    - tests.fixtures.sealed_command_store: the tenant key the calls are sealed with
    - the per-test in-memory catalog (tests/unit/conftest.py)

Usage:
    pytest tests/unit/core/oversight/test_device_command_approvals.py -q
"""

from __future__ import annotations

import json
import time
from datetime import timedelta
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from motet.core.devices import presence
from motet.core.devices.registry import DeviceRegistry, device_rules
from motet.core.devices.shell_policy import DeviceShell, call_device, decide
from motet.core.oversight import approvals
from motet.core.oversight.approvals import ApprovalError, Deciders, Decision, Status
from motet.core.oversight.call_gate import CallContext, gate_calls
from motet.core.oversight.tool_policy import COMMAND_TOOL, Effect as ToolEffect, add_rule
from motet.core.security.encrypted_payload_store import SyncEncryptedPayloadStore
from motet_sdk.link.noise import KeyPair, encode_public_key
from motet_sdk.shell_rules import CommandRule, Effect
from tests.fixtures.memory_redis import MemoryRedis
from tests.fixtures.sealed_command_store import KeyService

ADA = SimpleNamespace(tenant_id="acme", principal_id="ada", project_id="default", conversation_id="c1", task_id="t1")
CTX = CallContext(tenant_id="acme", principal_id="ada", conversation_id="c1", project_id="default",
                  agent_id="core.default")
SANDBOXED = DeviceShell("dev_mac", sandboxed=True, escalation=True)


@pytest.fixture
def redis(monkeypatch: pytest.MonkeyPatch) -> MemoryRedis:
    client = MemoryRedis()
    sealer = SyncEncryptedPayloadStore(service_name="sealed_record", redis_client=client, encryption_service=KeyService())
    monkeypatch.setattr("motet.core.privacy.sealed_record._store", lambda: sealer)
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_portal_redis_client", lambda *_a, **_k: client)
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", lambda *_a, **_k: client)
    monkeypatch.setattr("motet.core.workers.core_events.publish_core_event", lambda *a, **k: None)
    monkeypatch.setattr("motet.core.audit.events.record_api_action", lambda envelope, strict=False: None)
    from motet.core.oversight import tool_policy

    tool_policy.forget_cache()
    return client


def _device(redis: MemoryRedis, device_id: str = "dev_mac", *, sandboxed: bool = True, escalation: bool = True,
            deny: tuple = (), linked_at: float = 0.0) -> str:
    """A registered device of ada's, online and described."""
    record, _token = DeviceRegistry(redis).register(principal_id="ada", tenant_id="acme", device_name=device_id,
                                                    public_key=encode_public_key(KeyPair.generate().public))
    presence.mark_online([SimpleNamespace(device_id=record.device_id, tenant_id="acme", principal_id="ada")], True)
    presence.write_described("acme", record.device_id, ["device_shell"], linked_at=linked_at or time.time(),
                             shell={"sandboxed": sandboxed, "escalation": escalation, "deny": list(deny)})
    return record.device_id


def _shell(call_id: str, command: str, **params: Any) -> Dict[str, Any]:
    return {"tool_call_id": call_id, "tool_name": COMMAND_TOOL, "parameters": {"command": command, **params}}


# --- the layers ---


def test_an_organization_deny_beats_the_persons_allow() -> None:
    decision = decide("git push origin main", org_rules=[CommandRule("git push *", Effect.DENY, "organization")],
                      device=SANDBOXED, person_rules=[CommandRule("git push *", Effect.ALLOW, "person")])
    assert decision.effect is Effect.DENY and "organization's tool policy does not allow" in decision.refusal


def test_the_persons_ask_and_the_devices_deny_apply() -> None:
    asked = decide("git status && git push", device=SANDBOXED, person_rules=[CommandRule("git push *", Effect.ASK,
                                                                                          "person")])
    assert asked.person and not asked.approvers and asked.suggested_patterns == ()
    refused = decide("curl https://x", device=DeviceShell("dev_mac", deny=("curl *",)))
    assert refused.effect is Effect.DENY and "device refuses 'curl https://x'" in refused.refusal


def test_a_sandboxed_command_runs_and_an_unsandboxed_one_asks() -> None:
    assert decide("make test", device=SANDBOXED).effect is Effect.ALLOW
    unsandboxed = decide("make test", device=DeviceShell("dev_win", sandboxed=False))
    assert unsandboxed.person and unsandboxed.suggested_patterns == ("make test *",)
    assert "without a sandbox" in unsandboxed.asks[0]


def test_an_escalation_always_asks_the_person_and_is_refused_while_the_device_has_it_off() -> None:
    allow_all = [CommandRule("*", Effect.ALLOW, "person")]
    escalated = decide("docker compose up", escalate=True, reason="needs the socket", device=SANDBOXED,
                       person_rules=allow_all)
    assert escalated.person and escalated.suggested_patterns == () and escalated.note()["reason"] == "needs the socket"
    off = decide("docker ps", escalate=True, device=DeviceShell("dev_mac", escalation=False))
    assert off.effect is Effect.DENY and "exec_escalation is off" in off.refusal


def test_an_organization_approve_adds_the_approvers_after_the_person() -> None:
    decision = decide("git push", org_rules=[CommandRule("git push *", Effect.APPROVE, "organization")],
                      device=SANDBOXED)
    assert decision.person and decision.approvers


# --- the gate a turn reads ---


def test_the_gate_holds_each_command_to_the_rules_of_the_device_that_will_run_it(redis: MemoryRedis) -> None:
    older = _device(redis, "dev_old", sandboxed=False, linked_at=time.time() - 60)
    newer = _device(redis, "dev_new", linked_at=time.time())
    DeviceRegistry(redis).add_rule("acme", "ada", newer, pattern="git push *", effect=Effect.ASK)
    calls = [_shell("a", "git status"), _shell("b", "git push origin main"),
             {"tool_call_id": "c", "tool_name": "core.web_search", "parameters": {"query": "q"}}]
    gated = gate_calls(calls, CTX, approved=lambda tool, params: False)
    assert gated.ids == ["b"] and gated.deciders() is Deciders.PERSON
    assert gated.notes["b"]["device_id"] == newer and gated.notes["b"]["asks"]
    # The conversation's last device runs it instead: that device has no sandbox, so both commands ask.
    presence.note_used("acme", "c1", older)
    on_old = gate_calls(calls[:2], CTX, approved=lambda tool, params: False)
    assert on_old.ids == ["a", "b"] and on_old.notes["a"]["suggested_patterns"] == ["git status *"]
    # An approval for the task lets it through.
    assert gate_calls(calls[:2], CTX, approved=lambda tool, params: True).ids == []


class _Trips:
    """A Valkey client that counts round trips: each direct call, and each pipeline's ``execute``."""

    def __init__(self, inner: MemoryRedis) -> None:
        self.inner, self.trips = inner, 0

    def pipeline(self, transaction: bool = True) -> Any:
        pipe = self.inner.pipeline(transaction)
        execute = pipe.execute

        def counted() -> Any:
            self.trips += 1
            return execute()

        pipe.execute = counted
        return pipe

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self.inner, name)
        if not callable(attr):
            return attr

        def counted(*args: Any, **kwargs: Any) -> Any:
            self.trips += 1
            return attr(*args, **kwargs)

        return counted


def test_a_turn_reads_the_device_and_the_persons_rules_in_two_round_trips(redis: MemoryRedis,
                                                                          monkeypatch: pytest.MonkeyPatch) -> None:
    older = _device(redis, "dev_old", linked_at=time.time() - 60)
    newer = _device(redis, "dev_new", linked_at=time.time())
    DeviceRegistry(redis).add_rule("acme", "ada", older, pattern="git push *", effect=Effect.ASK)
    presence.note_used("acme", "c1", older)
    trips = _Trips(redis)
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", lambda *_a, **_k: trips)
    device, rules = call_device("acme", "ada", named=None, conversation_id="c1")
    assert trips.trips == 2
    assert device is not None and device.device_id == older and [r.pattern for r in rules] == ["git push *"]
    assert call_device("acme", "ada", named=newer, conversation_id="c1")[1] == []  # named: its own rules
    assert call_device("acme", "bob", named=None, conversation_id="c1") == (None, [])  # nobody online


def test_an_organization_approve_on_a_command_makes_the_approvers_decide_after_the_person(redis: MemoryRedis) -> None:
    _device(redis)
    add_rule("acme", tool=COMMAND_TOOL, command="git push *", effect=ToolEffect.APPROVE, actor="admin", redis=redis)
    gated = gate_calls([_shell("a", "git push")], CTX, approved=lambda tool, params: False)
    assert gated.deciders() is Deciders.PERSON_THEN_APPROVERS


def test_a_command_rule_never_applies_to_the_tool_itself(redis: MemoryRedis) -> None:
    from motet.core.oversight.tool_policy import ToolPolicyError, effect_for, tenant_rules

    add_rule("acme", tool=COMMAND_TOOL, command="rm -rf *", effect=ToolEffect.DENY, actor="admin", redis=redis)
    assert effect_for(tenant_rules("acme"), COMMAND_TOOL, project_id="default", agent_id=None) is ToolEffect.ALLOW
    with pytest.raises(ToolPolicyError, match="Only a rule on core.device_shell"):
        add_rule("acme", tool="mcp.github.*", command="x", effect=ToolEffect.DENY, actor="admin", redis=redis)
    with pytest.raises(ToolPolicyError, match="ask applies to a command pattern"):
        add_rule("acme", tool=COMMAND_TOOL, effect=ToolEffect.ASK, actor="admin", redis=redis)


# --- the request and the person's decision ---


def _requested(redis: MemoryRedis, calls: List[Dict[str, Any]], deciders: Deciders) -> approvals.Approval:
    gated = gate_calls(calls, CTX, approved=lambda tool, params: False)
    approval = approvals.request_approval(ADA, checkpoint_id="cp1", calls=calls, gated_ids=set(gated.ids),
                                          agent_id="core.default", deciders=deciders, notes=gated.notes)
    (entry,) = redis.xrange(approvals.stream_key("acme"))[-1:]
    fields = {k.decode() if isinstance(k, bytes) else k: v.decode() if isinstance(v, bytes) else v
              for k, v in entry[1].items()}
    approvals.write_requests(None, [approvals.row_from_request_event(entry[0], fields)])
    stored = approvals.get_approval_record().get("acme", approval.approval_id)
    assert stored is not None and stored.deciders == deciders.value
    return stored


def test_only_the_person_decides_their_command_and_always_allow_saves_their_rule(redis: MemoryRedis) -> None:
    device = _device(redis, sandboxed=False)
    approval = _requested(redis, [_shell("a", "make test")], Deciders.PERSON)
    assert approval.awaits_person
    assert approvals.can_decide(approval, principal_id="ada", own_tenant_admin=False)
    assert not approvals.can_decide(approval, principal_id="admin", own_tenant_admin=True)
    with pytest.raises(ApprovalError, match="runs as it was written"):
        approvals.decide("acme", approval.approval_id, Decision.APPROVE, actor="ada",
                         edits={"a": {"command": "make all"}}, redis=redis, start=lambda c: None)
    started: List[Any] = []
    decided = approvals.decide("acme", approval.approval_id, Decision.APPROVE, actor="ada", remember=True,
                               redis=redis, start=started.append)
    assert decided.status is Status.APPROVED
    assert [(r.pattern, r.effect) for r in device_rules("acme", device, redis)] == [("make test *", Effect.ALLOW)]
    assert approvals.approved_for_task("acme", decided.resume_task_id, COMMAND_TOOL, {"command": "make test"},
                                       redis=redis)


def test_always_allow_is_refused_where_it_would_not_stop_the_prompt(redis: MemoryRedis) -> None:
    _device(redis)
    approval = _requested(redis, [_shell("a", "docker ps", escalate=True, reason="socket")], Deciders.PERSON)
    with pytest.raises(ApprovalError, match="Nothing in this request can be always allowed"):
        approvals.decide("acme", approval.approval_id, Decision.APPROVE, actor="ada", remember=True, redis=redis,
                         start=lambda c: None)


def test_the_approvers_decide_after_the_person_when_a_rule_says_approve(redis: MemoryRedis) -> None:
    _device(redis)
    add_rule("acme", tool=COMMAND_TOOL, command="git push *", effect=ToolEffect.APPROVE, actor="admin", redis=redis)
    approval = _requested(redis, [_shell("a", "git push")], Deciders.PERSON_THEN_APPROVERS)
    assert not approvals.can_decide(approval, principal_id="admin", own_tenant_admin=True)  # the person first
    started: List[Any] = []
    waiting = approvals.decide("acme", approval.approval_id, Decision.APPROVE, actor="ada", redis=redis,
                               start=started.append)
    assert waiting.pending and waiting.person_decided_by == "ada" and not started
    stored = approvals.get_approval_record().get("acme", approval.approval_id)
    assert not stored.awaits_person
    assert approvals.can_decide(stored, principal_id="admin", own_tenant_admin=True)
    assert not approvals.can_decide(stored, principal_id="ada", own_tenant_admin=True)  # never the person again
    assert not approvals.can_decide(stored, principal_id="bob", own_tenant_admin=False)
    with pytest.raises(ApprovalError, match="runs as it was written"):
        approvals.decide("acme", approval.approval_id, Decision.APPROVE, actor="admin",
                         edits={"a": {"command": "git push --force"}}, redis=redis, start=started.append)
    final = approvals.decide("acme", approval.approval_id, Decision.APPROVE, actor="admin", redis=redis,
                             start=started.append)
    assert final.status is Status.APPROVED and len(started) == 1


def test_a_refusal_says_the_person_refused(redis: MemoryRedis) -> None:
    _device(redis, sandboxed=False)
    approval = _requested(redis, [_shell("a", "make test")], Deciders.PERSON)
    started: List[Any] = []
    approvals.decide("acme", approval.approval_id, Decision.REJECT, actor="ada", redis=redis, start=started.append)
    (refusal,) = started[0].data.observations
    assert refusal["content"].startswith(approvals.REFUSED_BY_PERSON)


def test_an_approval_binds_the_command_as_the_broker_reads_it() -> None:
    written = {"command": "make test"}
    as_read = {"command": "make test", "cwd": None, "timeout_seconds": None, "stdin": None, "device_id": None,
               "escalate": False, "reason": None}
    assert approvals.approval_arguments_hash(COMMAND_TOOL, written) == \
        approvals.approval_arguments_hash(COMMAND_TOOL, as_read)
    assert approvals.approval_arguments_hash(COMMAND_TOOL, written) != \
        approvals.approval_arguments_hash(COMMAND_TOOL, {"command": "make test", "escalate": True})


def test_the_suspended_frame_carries_the_card(redis: MemoryRedis) -> None:
    _device(redis, sandboxed=False)
    calls = [_shell("a", "make test --verbose")]
    approval = _requested(redis, calls, Deciders.PERSON)
    notes = gate_calls(calls, CTX, approved=lambda tool, params: False).notes
    frame = approvals.approval_frame(approval, notes)
    assert frame["you_decide"] and frame["choices"] == ["approve", "always_allow", "reject"]
    assert frame["commands"][0]["suggested_patterns"] == ["make test *"]
    assert frame["decide"]["approve"] == f"/api/v1/approvals/{approval.approval_id}/approve"
    assert "--verbose" not in json.dumps(frame)  # the command itself is in the frame's handed-back calls


# --- the notice ---


def _failing(command: Any) -> None:
    raise ConnectionError("the invoker is down")


def test_a_request_nobody_showed_is_announced_on_the_persons_device_once(redis: MemoryRedis) -> None:
    device = _device(redis, sandboxed=False)
    shown = _requested(redis, [_shell("a", "make test")], Deciders.PERSON)
    unseen = _requested(redis, [_shell("b", "make lint")], Deciders.PERSON)
    approvals.mark_seen("acme", [shown.approval_id])
    sent: List[Any] = []
    later = unseen.created_at + timedelta(seconds=approvals.NOTIFY_AFTER_SECONDS + 1)
    assert approvals.notify_unseen(now=unseen.created_at, start=sent.append)["sent"] == 0  # too soon
    assert approvals.notify_unseen(now=later, start=_failing)["failed"] == 1
    assert approvals.notify_unseen(now=later, start=sent.append)["sent"] == 1  # tried again
    (command,) = sent
    assert command.get_command_type() == "core.device_notify"
    assert (command.data.device_id, command.distributed_context.principal_id) == (device, "ada")
    assert "make lint" not in command.data.body  # the command stays in the conversation
    assert approvals.notify_unseen(now=later, start=sent.append)["sent"] == 0  # once


def test_a_sleeping_tenants_request_waits_for_its_wake_and_the_pass_reads_no_tenant_valkey(
        redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.distributed import tenant_valkey_sleep

    _device(redis, sandboxed=False)
    unseen = _requested(redis, [_shell("a", "make test")], Deciders.PERSON)
    later = unseen.created_at + timedelta(seconds=approvals.NOTIFY_AFTER_SECONDS + 1)
    asleep = {"acme"}
    monkeypatch.setattr(tenant_valkey_sleep, "asleep_not_woken", lambda: frozenset(asleep))

    def _no_tenant_valkey(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("the notice pass read a tenant's Valkey")

    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", _no_tenant_valkey)
    sent: List[Any] = []
    counts = approvals.notify_unseen(now=later, start=sent.append)
    assert (counts["sent"], counts["failed"], counts["waiting_asleep"]) == (0, 0, 1) and not sent
    asleep.clear()  # the tenant woke
    assert approvals.notify_unseen(now=later, start=sent.append)["sent"] == 1
    assert approvals.notify_unseen(now=later, start=sent.append)["sent"] == 0  # once


def test_requests_already_seen_or_told_are_not_read_again(redis: MemoryRedis) -> None:
    _device(redis, sandboxed=False)
    shown = _requested(redis, [_shell("a", "make test")], Deciders.PERSON)
    told = _requested(redis, [_shell("b", "make lint")], Deciders.PERSON)
    waiting = _requested(redis, [_shell("c", "make docs")], Deciders.PERSON)
    record = approvals.get_approval_record()
    record.mark_seen("acme", [shown.approval_id])
    record.mark_notified("acme", told.approval_id)
    later = waiting.created_at + timedelta(seconds=approvals.NOTIFY_AFTER_SECONDS + 1)
    assert [a.approval_id for a in record.awaiting_person(later, limit=1)] == [waiting.approval_id]
