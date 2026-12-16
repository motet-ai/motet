"""
Motet - Schedules whose target is a bundle's command

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-30

Description:
    ``core.schedule`` runs on the platform worker, whose registry holds the
    core commands and none of a tenant's bundles. A schedule's target is
    resolved through the schedule tenant's install of the bundle:

    - a command of the version the tenant's install runs, as the catalog's
      describe descriptors (``hosted_descriptors``) name it, is scheduled,
      its data checked against the descriptor's schema, and its fire
      rebuilds it as a proxy that routes to the bundle's seat (waking it
      when parked), as the schedule's owner;
    - a bundle the tenant has not installed (or uninstalled), a command
      its version lacks, or a bundle whose catalog holds no describe
      descriptors, is refused with an error naming them, never rewritten
      to ``core.<name>``;
    - a bare name (no dot) is a core command.

    The bundle policy judges a schedule's target as a command the bundle
    sends itself: its own commands, a ``depends_on`` bundle's, the core
    commands it declares. background-thinker's own ``stop_thinking`` code
    (``commands/_insights.py``) lists, suspends, resumes and cancels its
    schedule through the runtime's ``motet.schedules`` helper, each
    request checked by ``require_command`` under its real manifest.

Dependencies:
    - tests.fixtures.memory_redis.MemoryRedis: the bundle registries and the due set
    - tests.fixtures.bundle_installs: install_bundle
    - the unit conftest's in-memory schedule record (``memory_schedule_record``)
    - motet.core.commands.builtin.schedule: ScheduleCommand, schedule_list, schedule_change
    - motet.core.workers.schedule_tasks: the recurring check and the fire
    - motet_sdk.permissions: command_refusal

Usage:
    pytest tests/unit/core/test_schedule_bundle_target.py -q

Notes:
    - background-thinker is installed hosted for globex: its catalog holds
      the command descriptors describe produced in its image at publish.
    - The fire's invoker is a recorder: what it receives is what the router
      sees, and the routing and wake decisions are asked of it directly.
"""

from __future__ import annotations

import importlib.util
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from pathlib import Path
from typing import Any, Dict, Iterator, List

import pytest
import yaml
from motet_sdk.permissions import EMPTY, command_refusal, parse_permissions

from motet.core.bundles.hosted_proxies import is_hosted_proxy
from motet.core.commands.builtin import schedule as schedule_mod
from motet.core.commands.command_data_classes import ScheduleData
from motet.core.commands.command_type_registry import command_type_registry
from motet.core.commands.response_models import parse_command_envelope
from motet.core.orchestration.scheduling import due
from motet.core.orchestration.scheduling.storage import ScheduleStorage
from motet.core.workers import schedule_tasks
from tests.fixtures.bundle_installs import install_bundle
from tests.fixtures.memory_redis import MemoryRedis

pytestmark = pytest.mark.unit

TENANT = "globex"
USER = "globex-user"
BUNDLE = "background-thinker"
REFLECT = f"{BUNDLE}.reflect"
REFLECT_SCHEMA = {
    "type": "object",
    "properties": {
        "topic": {"type": "string"},
        "provider": {"anyOf": [{"type": "string"}, {"type": "null"}], "default": None},
        "model_name": {"anyOf": [{"type": "string"}, {"type": "null"}], "default": None},
    },
    "required": ["topic"],
}


def _seal(data: Any, schedule_id: str) -> Any:
    payload = {k: data.get(k) for k in ("metadata", "last_error")}
    return {**data, "metadata": None, "last_error": None, "_sensitive_envelope": {"plain": payload}}


def _open(data: Any, schedule_id: str) -> Any:
    return {**data, **data.pop("_sensitive_envelope")["plain"]}


class _World:
    def __init__(self, storage: ScheduleStorage, redis: MemoryRedis) -> None:
        self.storage = storage
        self.redis = redis
        self.fires: List[Dict[str, Any]] = []

    def make_due(self, schedule_id: str) -> None:
        due.set_next(self.redis, schedule_id, datetime.now(timezone.utc) - timedelta(seconds=1))

    def fired(self, schedule_id: str) -> List[Dict[str, Any]]:
        return [f for f in self.fires if f["schedule_id"] == schedule_id]


def _command(name: str, schema: Dict[str, Any], description: str = "") -> Dict[str, Any]:
    """A command descriptor as describe produces it at publish."""
    return {"kind": "command", "name": name, "description": description, "schema": schema}


def _hosted_catalog(*commands: Dict[str, Any]) -> Dict[str, Any]:
    """A hosted bundle's catalog: the command names from source and the descriptors describe produced."""
    from motet.core.bundles.hosting import HOSTED_DESCRIPTORS_KEY

    return {"type": "tools", "namespace": commands[0]["name"].split(".", 1)[0], "commands": [c["name"] for c in commands],
            HOSTED_DESCRIPTORS_KEY: list(commands)}


def _thinker_catalog() -> Dict[str, Any]:
    return _hosted_catalog(_command(REFLECT, REFLECT_SCHEMA, "Reflect on a topic once"),
                           _command(f"{BUNDLE}.start_thinking", {"type": "object", "properties": {}}))


@pytest.fixture()
def world(monkeypatch: pytest.MonkeyPatch, memory_schedule_record: Any) -> Iterator[_World]:
    redis = MemoryRedis()
    redis.set(due.BUILT_KEY, "1")
    install_bundle(redis, BUNDLE, "v1", tenants=[TENANT], catalog=_thinker_catalog(), hosted=True)
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", lambda *a, **k: redis)
    storage = ScheduleStorage.__new__(ScheduleStorage)
    storage._record, storage._redis, storage._encryption_service = None, redis, None
    storage._encrypt_sensitive_fields, storage._decrypt_sensitive_fields = _seal, _open
    monkeypatch.setattr("motet.core.orchestration.scheduling.manager.ScheduleStorage", lambda *a, **k: storage)
    built = _World(storage, redis)

    granted = lambda **kw: SimpleNamespace(release_sync=lambda: True)  # noqa: E731
    monkeypatch.setattr("motet.core.distributed.redis_manager.acquire_distributed_lock_sync", granted)
    monkeypatch.setattr("motet.core.tenancy.tenant_status.tenant_disabled", lambda tenant_id: False)
    monkeypatch.setattr(schedule_tasks, "enqueue_named_task",
                        lambda task, payload, **kw: built.fires.append(json.loads(payload)) or "w-1")
    assert command_type_registry.get(REFLECT) is None  # this process does not hold the bundle
    yield built


EXAMPLE = Path(__file__).resolve().parents[3] / "motet-sdk" / "examples" / "bundles" / f"{BUNDLE}-tools"


@pytest.fixture(autouse=True)
def _example_manifest(monkeypatch: pytest.MonkeyPatch) -> None:
    """The runtime judges background-thinker's requests by its real manifest."""
    permissions, problems = parse_permissions(yaml.safe_load((EXAMPLE / "manifest.yaml").read_text()))
    assert problems == []
    monkeypatch.setattr("motet.core.bundles.permissions.declared",
                        lambda bundle: permissions if bundle == BUNDLE else EMPTY)


def _bundle_code(tenant_id: str = TENANT) -> Any:
    """The MotetContext background-thinker's code runs under.

    Each schedule request is checked as the runtime checks a child command
    (``require_command``), then served as the platform serves it.
    """
    from motet.core.bundles.permissions import require_command

    ctx = SimpleNamespace(task_id="t-1", conversation_id="", tenant_id=tenant_id, principal_id=USER, project_id="",
                          bundle_id=BUNDLE)

    def do(command: Any, **_kw: Any) -> Any:
        kind = command.get_command_type()
        require_command(ctx, kind, command.data)
        if kind == "core.schedule":
            return _envelope(command)
        served = {"core.schedule_change": schedule_mod.schedule_change, "core.schedule_list": schedule_mod.schedule_list}
        run = served[kind]
        return getattr(run, "__wrapped__", run)(command.data, ctx)

    ctx.do = do
    return ctx


def _example_store() -> Any:
    """background-thinker's own ``commands/_insights.py`` (standard library only), where stop_thinking changes a schedule."""
    spec = importlib.util.spec_from_file_location("background_thinker_insights", EXAMPLE / "commands" / "_insights.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _envelope(command: Any) -> Any:
    envelope = parse_command_envelope(command._do_execute({}))
    if envelope.status != "success":
        raise RuntimeError(str(envelope.error))
    return envelope.data


def _schedule(target: str, data: Dict[str, Any], tenant_id: str = TENANT, **fields: Any) -> Any:
    """``core.schedule`` as the platform runs it: the envelope it answers."""
    command = schedule_mod.ScheduleCommand(
        task_id="t-2", tenant_id=tenant_id, principal_id=USER,
        data=ScheduleData(target_command_type=target, target_command_data=data, schedule_type="delayed",
                          delay_seconds=600, **fields),
    )
    return parse_command_envelope(command._do_execute({}))


def _list() -> List[Dict[str, Any]]:
    from motet.core.commands.context.helpers import MotetSchedulesHelper

    return MotetSchedulesHelper(_bundle_code()).list()


def _change(schedule_id: str, action: str) -> Dict[str, Any]:
    """stop_thinking's change, through background-thinker's own code and the runtime's ``motet.schedules``."""
    from motet.core.commands.context.helpers import MotetSchedulesHelper

    ctx = _bundle_code()
    ctx.schedules = MotetSchedulesHelper(ctx)
    return _example_store().change_schedule(ctx, schedule_id, action)


def _run_fire(monkeypatch: pytest.MonkeyPatch, fire: Dict[str, Any]) -> Any:
    """Run one fire (``imf.commands.schedule``); the command its invoker was handed."""
    received: List[Any] = []
    monkeypatch.setattr(schedule_tasks, "_fire_outcome", lambda cid, tenant_id, project_id: None)
    monkeypatch.setattr("motet.core.workers.tasks._create_worker_context", lambda: {})
    monkeypatch.setattr("motet.core.security.user_grant_dispatch.mint_for", lambda cmd, **kw: False)
    monkeypatch.setattr("motet.core.orchestration.scheduling.owner_roles.owner_roles", lambda *_a: [])  # no identity provider here
    invoker = SimpleNamespace(execute_command=lambda command: received.append(command) or {
        "status": "completed", "result": {"status": "completed", "insight": "noted"}})
    monkeypatch.setattr("motet.core.workers.invoker_context.get_distributed_invoker", lambda: invoker)
    task = schedule_tasks.schedule_distributed_command
    answer = getattr(task, "original_func", task)(json.dumps(fire))
    assert answer["status"] == "success", answer
    (command,) = received
    return command


# --- a tenant's bundle command ---


def test_bundle_code_schedules_its_own_command_which_fires_to_its_seat_and_stops(
    world: _World, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from motet.core.commands.context.helpers import MotetSchedulesHelper

    created = MotetSchedulesHelper(_bundle_code()).create(
        REFLECT, {"topic": "tides", "provider": None, "model_name": None}, "recurring", interval_seconds=60,
        name="Background Thinking: tides",
    )
    sid = created["schedule_id"]
    assert created["target_command_type"] == REFLECT
    row = world.storage.record.get(sid)
    assert (row.tenant_id, row.created_by, row.command_type, row.status) == (TENANT, USER, REFLECT, "active")
    assert [s["schedule_id"] for s in _list()] == [sid]

    world.make_due(sid)
    assert schedule_tasks.check_recurring_schedules.original_func()["executed_count"] == 1
    (fire,) = world.fired(sid)
    assert fire["command_data"]["topic"] == "tides"

    # The fire runs on the platform worker too: it rebuilds the target from the
    # tenant's catalog, as the schedule's owner, and hands it to the invoker.
    target = _run_fire(monkeypatch, fire)
    assert is_hosted_proxy(type(target)) and target.get_command_type() == REFLECT
    assert (target.distributed_context.tenant_id, target.distributed_context.principal_id) == (TENANT, USER)
    assert target.data.model_dump()["topic"] == "tides"
    assert command_type_registry.get(REFLECT) is None

    # The router sends it to the bundle's seat, and a parked seat is woken for it.
    from motet.core.workers.components import component_of
    from motet.core.workers.tenant_wake import SeatWake, seat_to_wake

    assert component_of(REFLECT, target.data) == f"bundle:{BUNDLE}"
    assert seat_to_wake(target) == SeatWake("bundle", BUNDLE)

    # stop_thinking through the runtime's schedules helper: suspend, resume, cancel, each a
    # core.schedule_change the runtime judges under the bundle's manifest; a cancelled schedule never fires again.
    assert _change(sid, "suspend")["current_status"] == "paused"
    assert _change(sid, "resume")["current_status"] == "active"
    assert _change(sid, "cancel")["current_status"] == "cancelled"
    world.make_due(sid)
    assert schedule_tasks.check_recurring_schedules.original_func()["executed_count"] == 0
    assert len(world.fired(sid)) == 1


def test_data_that_does_not_fit_the_descriptor_is_refused(world: _World) -> None:
    envelope = _schedule(REFLECT, {"provider": "openai"})
    assert envelope.status != "success"
    assert f"target_command_data does not fit {REFLECT}" in str(envelope.error)
    assert "'topic' is a required property" in str(envelope.error)
    assert world.storage.record.rows == {}

    wrong_type = _schedule(REFLECT, {"topic": 7})
    assert wrong_type.status != "success" and "topic: 7 is not of type 'string'" in str(wrong_type.error)


@pytest.mark.parametrize("target,expected", [
    ("other-bundle.cmd", "Cannot schedule other-bundle.cmd: no bundle tenant 'globex' installed serves it"),
    (f"{BUNDLE}.nope", f"Cannot schedule {BUNDLE}.nope: no bundle tenant 'globex' installed serves it"),
    (f"{BUNDLE}.skill.runner", f"Unknown command: {BUNDLE}.skill.runner"),
    ("mcp.github.list", "Unknown command: mcp.github.list"),
])
def test_a_target_the_tenant_cannot_run_is_refused_by_name_and_never_rewritten(
    world: _World, target: str, expected: str,
) -> None:
    envelope = _schedule(target, {"topic": "x"})
    assert envelope.status != "success"
    assert expected in str(envelope.error)
    assert f"core.{target}" not in str(envelope.error)


def test_another_tenants_bundle_is_not_installed_for_this_one(world: _World) -> None:
    envelope = _schedule(REFLECT, {"topic": "tides"}, tenant_id="acme")
    assert envelope.status != "success"
    assert f"Cannot schedule {REFLECT}: no bundle tenant 'acme' installed serves it" in str(envelope.error)


def test_an_uninstalled_bundle_is_refused_and_its_schedules_fail_to_fire(
    world: _World, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from motet.core.bundles import bundle_registry

    created = _schedule(REFLECT, {"topic": "tides"})
    assert created.status == "success", created.error
    sid = created.data["schedule_id"]

    bundle_registry.remove_install(world.redis, TENANT, BUNDLE)
    refused = _schedule(REFLECT, {"topic": "tides"})
    assert refused.status != "success"
    assert f"Cannot schedule {REFLECT}: no bundle tenant '{TENANT}' installed serves it" in str(refused.error)
    with pytest.raises(ValueError, match="Unknown command type"):
        schedule_tasks._deserialize_scheduled(json.dumps({"envelope": {
            "command_type": REFLECT, "command_id": "f-1", "task_id": "t", "tenant_id": TENANT,
            "principal_id": USER, "project_id": "default", "conversation_id": "c"}, "payload": {"topic": "t"}}),
            REFLECT, TENANT)
    assert world.storage.record.get(sid) is not None  # the schedule stays; its fires fail until it is cancelled


def test_a_bundle_whose_catalog_holds_no_describe_descriptors_has_no_command_to_schedule(world: _World) -> None:
    """Command names and schemas from source alone are not descriptors: nothing describes that code."""
    install_bundle(world.redis, "hello-world", "v1", tenants=[TENANT], catalog={
        "commands": ["hello-world.hello_world"]})
    envelope = _schedule("hello-world.hello_world", {"name": "anything"})
    assert envelope.status != "success"
    assert ("Cannot schedule hello-world.hello_world: bundle 'hello-world' has no command 'hello_world' in the "
            "version tenant 'globex' runs") in str(envelope.error)
    assert world.storage.record.rows == {}


def test_a_hosted_bundle_is_scheduled_from_its_describe_descriptors(world: _World) -> None:
    from motet.core.bundles.hosting import HOSTED_DESCRIPTORS_KEY

    install_bundle(world.redis, "hosted-demo", "v1", tenants=[TENANT], hosted=True, catalog={
        "commands": ["hosted-demo.echo"],
        HOSTED_DESCRIPTORS_KEY: [{
            "kind": "command", "name": "hosted-demo.echo", "description": "Echo",
            "schema": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]},
            "timeout_seconds": 30,
        }],
    })
    assert _schedule("hosted-demo.echo", {"text": "hi"}).status == "success"
    refused = _schedule("hosted-demo.echo", {})
    assert refused.status != "success" and "'text' is a required property" in str(refused.error)


def test_a_bundle_the_platform_installs_for_every_tenant_is_scheduled(world: _World) -> None:
    world.redis.sadd("motet:tenant:index", "acme")  # a provisioned tenant: the platform writes its name index
    install_bundle(world.redis, "shared-tools", "v1", hosted=True, catalog=_hosted_catalog(
        _command("shared-tools.sweep", {"type": "object", "properties": {}})))
    envelope = _schedule("shared-tools.sweep", {}, tenant_id="acme")
    assert envelope.status == "success", envelope.error


# --- core commands ---


def test_a_bare_name_is_a_core_command(world: _World) -> None:
    envelope = _schedule("agent_turn", {"messages": [{"role": "user", "content": "report"}]})
    assert envelope.status == "success", envelope.error
    assert envelope.data["target_command_type"] == "core.agent_turn"
    assert world.storage.record.get(envelope.data["schedule_id"]).command_type == "core.agent_turn"

    unknown = _schedule("not_a_command", {})
    assert unknown.status != "success" and "Unknown core command: core.not_a_command" in str(unknown.error)


# --- the bundle policy judges the target ---


def _manifest(**permissions: Any) -> Any:
    from dataclasses import replace

    from motet_sdk.bundle_types import namespace_of

    depends_on = permissions.pop("depends_on", [])
    declared = parse_permissions({"namespace": BUNDLE, "permissions": {"schedules": "manage", **permissions},
                                  "depends_on": depends_on})[0]
    # The installed catalog: each namespace's commands are served by a bundle named like it.
    return replace(declared, resolve=lambda name: namespace_of(name) or None)


def _refusal(target: str, permissions: Any = None) -> Any:
    perms = permissions or _manifest()
    data = {"target_command_type": target, "target_command_data": {"agent_id": "core.default"}}
    return command_refusal(BUNDLE, "core.schedule", data, permissions=perms)


def test_a_bundle_schedules_its_own_commands_and_what_its_manifest_allows() -> None:
    assert _refusal(REFLECT) is None
    assert "is not in its manifest's depends_on" in _refusal("other-bundle.cmd")
    assert _refusal("other-bundle.cmd", _manifest(depends_on=["other-bundle"])) is None
    assert "does not declare agents 'core.default'" in _refusal("agent_turn")
    assert _refusal("agent_turn", _manifest(agents=["core.default"])) is None
    assert "does not declare schedules manage" in command_refusal(
        BUNDLE, "core.schedule", {"target_command_type": REFLECT}, permissions=EMPTY)
