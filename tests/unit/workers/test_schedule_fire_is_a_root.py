"""
Motet - Schedule fire tests: a fire is a root command

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-19

Description:
    A schedule made through ``core.schedule`` stores its target's context,
    which names the ``core.schedule`` command as the target's parent and
    carries that command's cancel scopes. A fire is a new root: it runs with
    no parent and none of those scopes, so it pushes its own command id as a
    cancel scope and the user grant minted for it (rooted in the fire) holds
    on every child command it dispatches. These tests drive
    ``imf.commands.schedule`` with a stored context that has a parent and
    check the envelope the target is built from, then build a command from
    such an envelope and check the grant's root rule on its child. A fire's
    command is made when it fires, whenever the schedule was stored.

Dependencies:
    - motet.core.workers.schedule_tasks: schedule_distributed_command, fire_command_id
    - motet.core.distributed.task_control: apply_command_cancel_scopes
    - tests.fixtures.memory_redis: the schedule storage's Redis
    - tests.unit.core.test_schedule_storage: the plaintext sealing stand-in for schedule rows

Usage:
    pytest tests/unit/workers/test_schedule_fire_is_a_root.py -q
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from motet.core.commands.distributed import ScheduleType
from motet.core.distributed.task_control import (
    apply_command_cancel_scopes,
    carry_schedule_fire,
    fire_mark,
    fire_parts,
    fired_by_schedule,
    schedule_fire_scope,
)
from motet.core.orchestration.scheduling import due
from motet.core.orchestration.scheduling.manager import ScheduledCommandManager
from motet.core.orchestration.scheduling.models import (
    ScheduleMetadata,
    ScheduleStatus,
    schedule_target_digest,
    target_digest,
)
from motet.core.orchestration.scheduling.storage import ScheduleStorage
from motet.core.workers import schedule_tasks
from tests.fixtures.memory_redis import MemoryRedis
from tests.unit.core.test_schedule_storage import _open, _seal

pytestmark = pytest.mark.unit

DUE = datetime.now(timezone.utc) - timedelta(seconds=5)
FIRE_ID = schedule_tasks.fire_command_id("s1", DUE.isoformat())

# What core.schedule stored: the target as a child of the command that made the schedule.
STORED_CONTEXT = {
    "tenant_id": "acme", "principal_id": "u-1", "project_id": "default", "conversation_id": "conv-1",
    "task_id": "task-that-made-it", "parent_command_id": "the-core-schedule-command",
    "parent_worker_id": "platform_a", "cancel_scopes": ["task-that-made-it", "the-turn-that-asked"],
    "own_cancel_scope": "the-turn-that-asked",
}


@pytest.fixture
def envelopes(monkeypatch: pytest.MonkeyPatch) -> List[Dict[str, Any]]:
    """The envelope each fire built its target from; the target itself is a stand-in that completes."""
    storage = ScheduleStorage.__new__(ScheduleStorage)
    storage._record = None
    storage._redis = MemoryRedis()
    storage._encryption_service = None
    storage._encrypt_sensitive_fields = _seal
    storage._decrypt_sensitive_fields = _open
    manager = ScheduledCommandManager.__new__(ScheduledCommandManager)
    manager.storage = storage
    assert storage.store_schedule(ScheduleMetadata(
        schedule_id="s1", command_id="c1", command_type="core.tool_execution", schedule_type=ScheduleType.DELAYED,
        tenant_id="acme", project_id="default", scheduled_at=DUE, next_execution_at=DUE,
        status=ScheduleStatus.ACTIVE, created_by="u-1", made_by="u-1", max_consecutive_failures=5, metadata={}))
    storage._redis.zrem(due.DUE_KEY, "s1")  # the delayed check took it off before sending the fire
    monkeypatch.setattr(schedule_tasks, "ScheduledCommandManager", lambda: manager)

    seen: List[Dict[str, Any]] = []

    def _deserialize(data_json: str, command_type: str, tenant_id: str) -> Any:
        envelope = json.loads(data_json)["envelope"]
        seen.append(envelope)
        return SimpleNamespace(command_id=envelope["command_id"], get_command_type=lambda: command_type,
                               distributed_context=SimpleNamespace(tenant_id="acme", project_id="default"))

    monkeypatch.setattr(schedule_tasks, "_deserialize_scheduled", _deserialize)
    monkeypatch.setattr(schedule_tasks, "_fire_outcome", lambda *args: None)
    monkeypatch.setattr("motet.core.workers.invoker_context.get_distributed_invoker",
                        lambda: SimpleNamespace(execute_command=lambda command: {"status": "completed"}))
    monkeypatch.setattr("motet.core.workers.tasks._create_worker_context", lambda: {})
    monkeypatch.setattr("motet.core.security.user_grant_dispatch.mint_for", lambda command, **_k: None)
    monkeypatch.setattr("motet.core.orchestration.scheduling.owner_roles.owner_roles", lambda *_a: [])  # no identity provider here
    return seen


def _fire() -> Dict[str, Any]:
    data = json.dumps({"schedule_id": "s1", "tenant_id": "acme", "due_at": DUE.isoformat(), "one_time": True,
                       "command_data": {"tool_name": "mcp.github.get_me", "parameters": {}},
                       "distributed_context": STORED_CONTEXT})
    task = schedule_tasks.schedule_distributed_command
    return getattr(task, "original_func", task)(data)


def test_a_fire_drops_the_lineage_its_schedule_was_stored_with(envelopes: List[Dict[str, Any]]) -> None:
    assert _fire()["status"] == "success"
    (envelope,) = envelopes
    for stored in ("parent_command_id", "parent_worker_id", "cancel_scopes", "own_cancel_scope"):
        assert stored not in envelope, stored
    assert envelope["command_id"] == FIRE_ID
    assert envelope["task_id"] != STORED_CONTEXT["task_id"]
    # Whose it is and where it runs are kept.
    assert (envelope["tenant_id"], envelope["principal_id"], envelope["project_id"], envelope["conversation_id"]) == (
        "acme", "u-1", "default", "conv-1")


def _scopes_of(envelope: Dict[str, Any]) -> List[str]:
    """The cancel scopes a command built from ``envelope`` carries, and hands to its children."""
    command = SimpleNamespace(command_id=envelope["command_id"], distributed_context=SimpleNamespace(
        task_id=envelope["task_id"], parent_command_id=envelope.get("parent_command_id"),
        cancel_scopes=list(envelope.get("cancel_scopes") or []), own_cancel_scope=envelope.get("own_cancel_scope")))
    apply_command_cancel_scopes(command)
    return list(command.distributed_context.cancel_scopes)


def test_a_fires_grant_holds_on_its_children(envelopes: List[Dict[str, Any]]) -> None:
    """The grant is rooted in the fire, and a child accepts a grant whose root is one of its cancel scopes."""
    _fire()
    scopes = _scopes_of(envelopes[0])
    assert FIRE_ID in scopes
    assert "the-turn-that-asked" not in scopes and "task-that-made-it" not in scopes

    # With the stored lineage kept, the fire is taken for a child and never pushes its own id.
    kept = {**envelopes[0], **{k: STORED_CONTEXT[k] for k in ("parent_command_id", "cancel_scopes")}}
    assert FIRE_ID not in _scopes_of(kept)


def test_a_fires_command_carries_its_schedule_among_its_cancel_scopes(
    envelopes: List[Dict[str, Any]], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The mark that a schedule, not a person's own turn, started the work; its children inherit the list."""
    run: List[Any] = []
    monkeypatch.setattr("motet.core.workers.invoker_context.get_distributed_invoker", lambda: SimpleNamespace(
        execute_command=lambda command: run.append(command) or {"status": "completed"}))
    assert _fire()["status"] == "success"
    (command,) = run
    # The mark names the schedule and the digest of what this fire runs.
    data = {"tool_name": "mcp.github.get_me", "parameters": {}}
    assert fire_parts(fired_by_schedule(command.distributed_context.cancel_scopes)) == (
        "s1", target_digest("core.tool_execution", data))


def test_a_fire_is_made_when_it_fires(envelopes: List[Dict[str, Any]], monkeypatch: pytest.MonkeyPatch) -> None:
    """A command rebuilt from its transport keeps when it was made; a fire is a new command, made now, so its
    audit row is keyed by the fire and not by the time the schedule was stored."""
    run: List[Any] = []
    monkeypatch.setattr("motet.core.workers.invoker_context.get_distributed_invoker", lambda: SimpleNamespace(
        execute_command=lambda command: run.append(command) or {"status": "completed"}))
    before = datetime.utcnow()
    assert _fire()["status"] == "success"
    (command,) = run
    assert before <= command.distributed_context.created_at <= datetime.utcnow()


def test_a_targets_digest_is_the_same_for_the_same_type_and_data_and_no_other() -> None:
    data = {"tool_name": "core.code_shell", "parameters": {"command": "gh pr list", "timeout": 30}}
    same = {"parameters": {"timeout": 30, "command": "gh pr list"}, "tool_name": "core.code_shell"}
    digest = target_digest("core.tool_execution", data)
    assert digest == target_digest("core.tool_execution", same) and len(digest) == 20
    assert digest != target_digest("core.agent_turn", data)
    assert digest != target_digest("core.tool_execution", {**data, "parameters": {"command": "gh pr merge 7"}})
    # A stored schedule's digest is the one its fires carry: the same type and the data they are built from.
    stored = ScheduleMetadata(schedule_id="s9", command_id="c9", command_type="core.tool_execution",
                              schedule_type=ScheduleType.DELAYED, metadata={"original_command_data": same})
    assert schedule_target_digest(stored) == digest


def test_the_fires_scope_leaves_the_root_rule_and_other_work_alone() -> None:
    assert schedule_fire_scope("s1") == "schedule:s1" and schedule_fire_scope("") == "" and schedule_fire_scope(None) == ""
    assert fire_mark("s1", "t1") == "s1:t1" and fire_mark("s1") == "s1" and fire_mark("", "t1") == ""
    assert fire_parts("s1:t1") == ("s1", "t1") and fire_parts("s1") == ("s1", "") and fire_parts(None) == ("", "")
    assert fired_by_schedule(["t-1", schedule_fire_scope(fire_mark("s1", "t1"))]) == "s1:t1"
    # A root still pushes its own id, so its grant holds on its children.
    command = SimpleNamespace(command_id=FIRE_ID, distributed_context=SimpleNamespace(
        task_id="t-1", parent_command_id=None, cancel_scopes=[], own_cancel_scope=None))
    apply_command_cancel_scopes(command)
    carry_schedule_fire(command.distributed_context, "s1")
    assert command.distributed_context.cancel_scopes == ["t-1", FIRE_ID, "schedule:s1"]
    assert command.distributed_context.own_cancel_scope == FIRE_ID
    carry_schedule_fire(command.distributed_context, "s1")  # once
    assert command.distributed_context.cancel_scopes.count("schedule:s1") == 1
    carry_schedule_fire(command.distributed_context, None)  # no schedule, nothing added
    carry_schedule_fire(None, "s1")  # no context, nothing to do
    assert len(command.distributed_context.cancel_scopes) == 3
    # Work no schedule fired, and anything that is not a list of scopes.
    for scopes in (None, [], ["t-1", "a-turn"], ["schedule:"], "schedule:s1", 7, [None, 3]):
        assert fired_by_schedule(scopes) is None, scopes
