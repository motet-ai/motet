"""
Motet - Event visibility tests: observe permission and scope, lifecycle events without results, publish namespace

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-12

Description:
    What a bundle sees and says on the event bus. The ``events`` area of
    the manifest (levels and the mapping form) parses with the policy the
    seat applies; ``motet.observe_events`` is refused to bundle code
    without ``events: observe`` for the kinds and, in the default own
    scope, sees only the bundle's own events and commands and those of the
    conversation or task it runs in; a command's lifecycle events carry
    ids, status, timing and the tool name, never the result or the error's
    message; bundle code publishes only ``{bundle}.*`` kinds, and every
    published event carries an ``event_id`` and the runtime's provenance,
    whatever the publisher put there. The API's SSE stream reads a
    completed command's result from its stored outcome.

Dependencies:
    - motet_sdk.permissions / motet_sdk.events: the policy
    - motet.core.commands.context: MotetContext.observe_events / publish_event
    - motet.core.workers.command_tasks: _lifecycle_event
    - motet.core.workers.events: EventBus stamping
    - motet.interfaces.api.v1.events: completed_command_result

Usage:
    pytest tests/unit/workers/test_event_visibility.py -q
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from motet_sdk import permissions as policy

from motet.core.commands.context import MotetContext
from motet.core.workers.observers import Event

pytestmark = pytest.mark.unit


# --- the manifest's events area ---


@pytest.mark.parametrize("raw,publish,observe", [
    ("none", False, ()),
    ("publish", True, ()),
    ("observe", False, ("*",)),
    ("publish_observe", True, ("*",)),
    (True, True, ("*",)),
    (False, False, ()),
    ({"publish": True, "observe": ["core.tool_execution_*"]}, True, ("core.tool_execution_*",)),
    ({"observe": True}, False, ("*",)),
])
def test_the_events_area_takes_a_level_or_a_mapping(raw: Any, publish: bool, observe: tuple) -> None:
    block, problems = policy.parse_permissions({"permissions": {"events": raw}})
    assert problems == []
    assert block.events.publish is publish and block.events.observe == observe
    assert block.events.observe_scope == policy.SCOPE_OWN
    assert block.to_dict()["events"] == {"publish": publish, "observe": list(observe), "observe_scope": "own",
                                         "publishes": []}


def test_the_events_mapping_names_what_is_wrong() -> None:
    block, problems = policy.parse_permissions({"permissions": {"events": {
        "publish": "yes", "observe": "core.x", "observe_scope": "galaxy", "listen": 1}}})
    assert block.events == policy.NO_EVENTS
    assert any("unknown key 'listen'" in p for p in problems)
    assert any("events.publish is true or false" in p for p in problems)
    assert any("events.observe is a list of names" in p for p in problems)
    assert any("observe_scope is one of own, tenant" in p for p in problems)
    assert policy.parse_permissions({"permissions": {"events": "loud"}})[1] == [
        "permissions.events is one of none, publish, observe, publish_observe or a mapping (got 'loud')"]
    tenant, _ = policy.parse_permissions({"permissions": {"events": {"observe": True, "observe_scope": "tenant"}}})
    assert tenant.events.observe_scope == policy.SCOPE_TENANT


def test_observing_needs_every_kind_declared() -> None:
    declared, _ = policy.parse_permissions({"permissions": {"events": {"observe": ["core.tool_execution_*"]}}})
    assert policy.observe_refusal("sales", ["core.tool_execution_completed"], permissions=declared) is None
    assert "observe of 'core.agent_turn_completed'" in policy.observe_refusal(
        "sales", ["core.tool_execution_started", "core.agent_turn_completed"], permissions=declared)
    # An observer naming no kind would see everything: it needs "*".
    assert "observe of '*'" in policy.observe_refusal("sales", [], permissions=declared)
    assert "does not declare events observe" in policy.observe_refusal("sales", ["x"], permissions=policy.EMPTY)
    assert policy.observe_refusal(None, ["x"], permissions=policy.EMPTY) is None
    assert policy.refusal("sales", "events", permissions=declared, level="publish")


@pytest.mark.parametrize("event,seen", [
    ({"kind": "core.tool_execution_completed", "data": {"conversation_id": "conv-1"}}, True),
    ({"kind": "core.tool_execution_completed", "data": {"conversation_id": "conv-2", "task_id": "t1"}}, True),
    ({"kind": "core.tool_execution_completed", "data": {"conversation_id": "conv-2", "task_id": "t2"}}, False),
    ({"kind": "sales.lookup_completed", "data": {"conversation_id": "conv-2"}}, True),
    ({"kind": "core.x", "data": {"command_type": "sales.lookup"}}, True),
    ({"kind": "crm.order_placed", "data": {}, "provenance": {"publisher": "crm"}}, False),
    ({"kind": "x", "data": {}, "provenance": {"publisher": "sales"}}, True),
    ({"kind": "core.agent_turn_completed", "data": {}}, False),
])
def test_the_own_scope(event: Dict[str, Any], seen: bool) -> None:
    assert policy.event_in_own_scope("sales", event, conversation_id="conv-1", task_id="t1") is seen
    assert policy.event_in_own_scope(None, event, conversation_id="conv-1") is True


# --- observe_events on a worker ---


class _Observers:
    """The observer manager a worker has: delivers through each observer's filter."""

    def __init__(self) -> None:
        self.observers: List[Any] = []

    def register_observer(self, observer: Any) -> None:
        self.observers.append(observer)

    def unregister_observer(self, observer: Any) -> None:
        self.observers.remove(observer)

    def push(self, kind: str, **data: Any) -> None:
        event = Event(event_type=kind, source="test", data=data)
        for observer in list(self.observers):
            if event.matches_filter(observer.get_event_filter()):
                observer.on_event(event)


@pytest.fixture()
def bundles(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> Any:
    from motet.core.bundles import bundle_reload, permissions

    monkeypatch.setattr(bundle_reload, "PLUGIN_ROOT", tmp_path)
    monkeypatch.delenv(permissions.MODE_ENV, raising=False)

    def write(name: str, events: str) -> None:
        (tmp_path / name).mkdir(exist_ok=True)
        (tmp_path / name / "manifest.yaml").write_text(
            f"format_version: '1'\ntype: tools\nnamespace: {name}\nname: {name}\nversion: '1.0.0'\npermissions:\n  events: {events}\n")
        permissions._declared_cache.clear()

    return write


def _context(observers: _Observers, bundle_id: Any = "sales", bus: Any = None, project_id: str = "default") -> MotetContext:
    return MotetContext(
        worker_context={"observer_manager": observers, "event_bus": bus},
        task_id="t1", command_id="c1", tenant_id="acme", project_id=project_id,
        principal_id="user-1", conversation_id="conv-1", bundle_id=bundle_id,
    )


def test_bundle_code_observes_only_what_it_declares_and_only_its_own_scope(bundles: Any) -> None:
    from motet.core.bundles.permissions import BundlePermissionRefused

    observers = _Observers()
    bundles("sales", "publish")
    with pytest.raises(BundlePermissionRefused, match="does not declare events observe"):
        _context(observers).observe_events({"core.tool_execution_completed"}, lambda e: None)
    assert observers.observers == []

    bundles("sales", "observe")
    seen: List[str] = []
    with _context(observers).observe_events({"core.tool_execution_completed"}, lambda e: seen.append(e.data["n"])):
        observers.push("core.tool_execution_completed", n="mine", conversation_id="conv-1")
        observers.push("core.tool_execution_completed", n="theirs", conversation_id="conv-9", task_id="t9")
        observers.push("core.tool_execution_completed", n="my-task", conversation_id="conv-9", task_id="t1")
    assert seen == ["mine", "my-task"]

    bundles("sales", "{observe: true, observe_scope: tenant}")
    seen.clear()
    with _context(observers).observe_events({"core.tool_execution_completed"}, lambda e: seen.append(e.data["n"])):
        observers.push("core.tool_execution_completed", n="theirs", conversation_id="conv-9", task_id="t9")
    assert seen == ["theirs"]


def test_runtime_code_observes_everything(bundles: Any) -> None:
    observers = _Observers()
    seen: List[str] = []
    with _context(observers, bundle_id=None).observe_events({"reasoning_meta"}, lambda e: seen.append(e.data["n"])):
        observers.push("reasoning_meta", n="any", conversation_id="conv-9")
    assert seen == ["any"]


# --- publish: namespace and provenance ---


class _Bus:
    def __init__(self) -> None:
        self.events: List[Dict[str, Any]] = []

    def publish(self, event: Dict[str, Any]) -> None:
        self.events.append(dict(event))


def test_bundle_code_publishes_in_its_namespace_with_the_runtimes_provenance(bundles: Any) -> None:
    bundles("sales", "publish")
    bus = _Bus()
    motet = _context(_Observers(), bus=bus, project_id="west")
    motet.metadata["event_depth"] = 2

    motet.publish_event({"kind": "order_placed", "data": {"id": 1}, "event_id": "forged",
                         "provenance": {"publisher": "core", "depth": 0}})
    motet.publish_event({"kind": "sales.order_shipped"})
    for kind in ("core.tool_execution_completed", "webhook.github.push", "crm.order_placed", ""):
        with pytest.raises(PermissionError):
            motet.publish_event({"kind": kind})

    assert [e["kind"] for e in bus.events] == ["sales.order_placed", "sales.order_shipped"]
    first = bus.events[0]
    assert first["event_id"] != "forged" and len(first["event_id"]) == 32
    # The project is the publishing command's: the event's handlers run there.
    assert first["provenance"] == {"publisher": "sales", "command_id": "c1", "principal_id": "user-1",
                                   "tenant_id": "acme", "project_id": "west", "depth": 2}
    assert bus.events[0]["event_id"] != bus.events[1]["event_id"]


def test_runtime_code_publishes_any_kind_as_core(bundles: Any) -> None:
    bus = _Bus()
    _context(_Observers(), bundle_id=None, bus=bus).publish_event({"kind": "core.anything"})
    assert bus.events[0]["kind"] == "core.anything" and bus.events[0]["provenance"]["publisher"] == "core"


def test_the_bus_gives_a_runtime_event_an_id_and_core_provenance(monkeypatch: pytest.MonkeyPatch) -> None:
    import json

    from motet.core.workers.events import EventBus

    sent: List[str] = []
    monkeypatch.setattr("motet.core.workers.events.portal_redis_call", lambda op, **kw: op(kw["sync_client"]))
    monkeypatch.setattr("motet.core.workers.worker_assignment.get_worker_assignment", lambda: None)
    bus = EventBus()
    bus._redis = SimpleNamespace(publish=lambda channel, payload: sent.append(payload))
    bus.publish({"kind": "mcp_proxy_ready", "data": {"tenant_id": "acme"}})
    bus.publish({"kind": "x", "data": {"tenant_id": "acme"}, "event_id": "e1",
                 "provenance": {"publisher": "sales", "depth": 1}})

    first, second = (json.loads(p) for p in sent)
    assert len(first["event_id"]) == 32 and first["provenance"] == {"publisher": "core", "depth": 0}
    assert second["event_id"] == "e1" and second["provenance"]["publisher"] == "sales"


# --- lifecycle events ---


def _command(command_type: str = "core.tool_execution", depth: int = 0) -> Any:
    ctx = SimpleNamespace(conversation_id="conv-1", tenant_id="acme", principal_id="user-1", project_id="default",
                          metadata={"event_depth": depth} if depth else {})
    return SimpleNamespace(
        command_id="cmd-1", distributed_context=ctx, data=SimpleNamespace(tool_name="mcp.github.list_prs"),
        get_command_type=lambda: command_type,
    )


def test_lifecycle_events_carry_ids_status_timing_and_the_tool_name_never_the_result() -> None:
    from motet.core.workers.command_tasks import _lifecycle_event

    done = _lifecycle_event(_command(depth=1), "completed", status="success", worker_id="w1", task_id="t1",
                            execution_time_ms=12, started_at="a", completed_at="b")
    assert done["kind"] == "core.tool_execution_completed"
    assert done["data"] == {
        "command_id": "cmd-1", "command_type": "core.tool_execution", "status": "success", "worker_id": "w1",
        "task_id": "t1", "conversation_id": "conv-1", "tenant_id": "acme", "principal_id": "user-1",
        "project_id": "default", "execution_time_ms": 12, "started_at": "a", "completed_at": "b",
        "tool_name": "mcp.github.list_prs",
    }
    assert "result" not in done["data"] and done["event_id"]
    assert done["provenance"] == {"publisher": "core", "command_id": "cmd-1", "principal_id": "user-1",
                                  "tenant_id": "acme", "project_id": "default", "depth": 1}

    failed = _lifecycle_event(_command("sales.lookup"), "failed", status="error", worker_id="w1", task_id="t1",
                              error={"type": "ValueError"})
    assert failed["kind"] == "sales.lookup_failed" and failed["data"]["error"] == {"type": "ValueError"}
    assert "tool_name" not in failed["data"]


def test_a_command_that_returns_an_error_envelope_publishes_failed(monkeypatch: pytest.MonkeyPatch) -> None:
    """The decorator answers a body that raised with an error envelope: that is ``_failed``, never ``_completed``."""
    from motet.core.workers import command_tasks

    published: List[Dict[str, Any]] = []
    monkeypatch.setattr(command_tasks, "_publish_lifecycle",
                        lambda command, suffix, **fields: published.append({"suffix": suffix, **fields}))

    failed = {"status": "error", "error": {"type": "ValueError", "message": "secret detail", "details": {}},
              "metadata": {}}
    command_tasks._publish_finished(_command("sales.lookup"), failed, worker_id="w1", task_id="t1",
                                    execution_time=5, start_time=0.0)
    ok = {"status": "success", "data": {"n": 1}, "metadata": {}}
    command_tasks._publish_finished(_command("sales.lookup"), ok, worker_id="w1", task_id="t1",
                                    execution_time=5, start_time=0.0)

    first, second = published
    assert first["suffix"] == "failed" and first["status"] == "error"
    assert first["error"] == {"type": "ValueError"}
    assert second["suffix"] == "completed" and second["status"] == "success" and "error" not in second


def test_the_sse_stream_reads_a_completed_commands_result_from_its_outcome(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.interfaces.api.v1 import events as events_api

    asked: List[Any] = []

    class _Manager:
        def find_command_wait_outcome(self, command_id: str, *, tenant_id: str, project_id: Any) -> Any:
            asked.append((command_id, tenant_id, project_id))
            return {"status": "completed", "result": {"status": "success", "data": {"artifact_id": "a1"}}}

    monkeypatch.setattr("motet.core.distributed.redis_command_data_manager.get_redis_command_data_manager",
                        lambda: _Manager())
    result = events_api.completed_command_result({"command_id": "cmd-1"}, "acme", "default")
    assert result == {"status": "success", "data": {"artifact_id": "a1"}}
    assert asked == [("cmd-1", "acme", "default")]
    assert events_api.completed_command_result({}, "acme", "default") is None
