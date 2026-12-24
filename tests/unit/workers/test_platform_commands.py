"""
Motet - A platform worker that lost its platform commands (unit)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-21

Description:
    A worker whose code changed on disk after it booted can hold a module
    older than the code its first command imports: the newer module fails
    with "cannot import name ..." in that process for good. These tests hold
    what keeps that from silently costing the platform its commands:

    - one failing command module costs only its own commands (the platform
      commands in the modules after it still register), and the failure is
      recorded with the stale-module suspicion;
    - the platform command set (the ``platform`` component's name table) is
      every seat lifecycle, provisioning, schedule and deployment command;
    - the platform command check logs missing commands at error (again on a
      change and once a minute) and their return;
    - a platform worker asked for a command it does not know answers at
      once with ``UnknownCommandTypeError`` (registry size, boot id) and
      logs ``platform_command_unknown``;
    - the waiting caller reads that error, not a timeout.

Dependencies:
    - motet.core.commands.command_modules, motet.core.workers.platform_commands
    - motet.core.workers.command_tasks: the deserialize-failure answer
    - motet.core.workers.routing.worker_communicator: the real wait path
    - tests.fixtures.memory_redis: waiters and wake lists

Usage:
    pytest tests/unit/workers/test_platform_commands.py -q

Notes:
    - The stale-module case runs in a subprocess: it deletes a class from a
      loaded module, which must not leak into the rest of the session.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List

import pytest
import structlog
from structlog.testing import capture_logs

from motet.core.commands.command_type_registry import command_type_registry
from motet.core.commands.distributed import DistributedCommand
from motet.core.distributed import task_control as tc
from motet.core.workers import platform_commands as pc
from motet.core.workers.concurrency_primitives import WorkerExecutor, worker_sleep
from tests.fixtures.memory_redis import MemoryRedis, pin_redis_manager

pytestmark = pytest.mark.unit

REPO = Path(__file__).resolve().parents[3]
TENANT = "acme"

_STALE_SCRIPT = r"""
import json, sys
import motet.core.commands.command_modules as cm
import motet.core.commands.command_data_classes as cdc
# Booted before the code changed: the loaded module lacks a class the newer
# command module imports from it.
del cdc.ProviderKeyCheckData
cm.process_started_at = lambda: 0.0
assert "motet.core.commands.builtin.model" not in sys.modules
from motet.core.commands.distributed import DistributedCommand
from motet.core.commands.command_type_registry import command_type_registry
from motet.core.workers.platform_commands import missing_platform_commands
DistributedCommand._ensure_commands_registered()
DistributedCommand._ensure_commands_registered()
print(json.dumps({
    "types": command_type_registry.get_command_types(),
    "missing": missing_platform_commands(),
    "failures": cm.import_failures(),
}))
"""


def test_a_module_older_than_its_importer_costs_only_its_own_commands() -> None:
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join([str(REPO), str(REPO / "motet-sdk" / "src"), env.get("PYTHONPATH", "")])
    proc = subprocess.run(
        [sys.executable, "-c", _STALE_SCRIPT], cwd=str(REPO), env=env, capture_output=True, text=True, timeout=180,
    )
    assert proc.returncode == 0, proc.stderr[-3000:]
    out = json.loads(proc.stdout.strip().splitlines()[-1])

    # The modules after the failing one still registered: no platform command is lost.
    assert out["missing"] == []
    assert "core.ensure_tenant_seat" in out["types"]
    assert "core.deploy_bundle_upload" in out["types"]
    # The failing module's own commands are the cost, and the failure is on record.
    assert "core.provider_key_check" not in out["types"]
    failure = out["failures"]["motet.core.commands.builtin.model"]
    assert "cannot import name 'ProviderKeyCheckData'" in failure["error"]
    assert failure["stale_module"]["module"] == "motet.core.commands.command_data_classes"


# The names of seat lifecycle, provisioning, schedule, admin read, bundle deployment and shelved-conversation
# commands (a package's declared schedules are set through deployment; a shelved conversation is in Postgres).
_PLATFORM_WORK = re.compile(
    r"^core\.((ensure|discard)_\w+_seat|release_\w+|provision_\w+|\w*deploy\w*"
    r"|(publish|install|withdraw|rollback|validate|propagate)_bundle\w*|import_skills_bundle"
    r"|schedule\w*|set_declared_schedules|set_bundle_seats|move_tenant_seats|delete_tenant|delete_project|rotate_tenant_key|announce_mcp_tools_changed|discard_conversation_workspaces|worker_lifecycle|admin_read|conversation_unshelve|conversation_shelf_\w+|conversation_older_search|conversation_turn_start)$"
)


def test_the_platform_set_is_every_seat_lifecycle_and_deployment_command() -> None:
    from motet.core.workers import components

    DistributedCommand._ensure_commands_registered()
    registered = set(command_type_registry.get_command_types())
    # The check reads the platform component's own table, and every name in it is a real command.
    assert pc.PLATFORM_COMMANDS is components.PLATFORM_COMMANDS
    assert set(pc.PLATFORM_COMMANDS) <= registered
    # Every seat lifecycle, provisioning, schedule and deployment command is platform work, and nothing else is.
    assert {t for t in registered if _PLATFORM_WORK.match(t)} == set(pc.PLATFORM_COMMANDS)
    assert {t for t in registered if components.component_of(t) == components.PLATFORM} == set(pc.PLATFORM_COMMANDS)
    assert pc.missing_platform_commands() == []


@pytest.fixture
def hidden(monkeypatch: pytest.MonkeyPatch) -> set:
    """Command types the registry pretends not to hold while the set is not empty."""
    hidden_types: set = {"core.ensure_tenant_seat"}
    real = command_type_registry.get_command_types
    monkeypatch.setattr(
        command_type_registry, "get_command_types",
        lambda *a, **k: [t for t in real(*a, **k) if t not in hidden_types],
    )
    monkeypatch.setattr(pc, "_STATE", {"missing": (), "logged_at": 0.0})
    return hidden_types


def test_the_check_logs_missing_commands_loudly_and_their_return(hidden: set) -> None:
    with capture_logs() as logs:
        first = pc.check_platform_commands(worker_id="platform", now=1000.0)
        pc.check_platform_commands(worker_id="platform", now=1030.0)
        pc.check_platform_commands(worker_id="platform", now=1061.0)
    assert first["commands_ok"] is False
    assert first["missing_commands"] == ["core.ensure_tenant_seat"]
    assert first["boot_id"] == pc.boot_id()
    assert first["registry_size"] > 0
    errors = [line for line in logs if line["event"] == "platform_commands_missing"]
    # On going missing and once a minute after, not every 2 s.
    assert len(errors) == 2
    assert errors[0]["log_level"] == "error"
    assert errors[0]["missing_commands"] == ["core.ensure_tenant_seat"]
    assert errors[0]["boot_id"] == pc.boot_id()

    hidden.clear()
    with capture_logs() as logs:
        back = pc.check_platform_commands(worker_id="platform", now=1070.0)
    assert back["commands_ok"] is True
    assert [line["event"] for line in logs if line["event"].startswith("platform_commands")] == ["platform_commands_restored"]


# --- An unknown platform command is answered at once -------------------------


class _Outcomes:
    def __init__(self) -> None:
        self.stored: Dict[str, Dict[str, Any]] = {}

    def store_command_wait_outcome(self, *, command_id: str, envelope: Dict[str, Any], **_: Any) -> str:
        self.stored[command_id] = envelope
        return f"{TENANT}:cmd:outcome:{command_id}"

    def retrieve_command_wait_outcome(self, command_id: str, **_: Any) -> Dict[str, Any]:
        return self.stored[command_id]

    def has_command_wait_outcome(self, command_id: str, **_: Any) -> bool:
        return command_id in self.stored


@pytest.fixture
def platform_world(monkeypatch: pytest.MonkeyPatch) -> Dict[str, Any]:
    redis = MemoryRedis()
    pin_redis_manager(monkeypatch, redis)
    outcomes = _Outcomes()
    monkeypatch.setattr(
        "motet.core.distributed.redis_command_data_manager.get_redis_command_data_manager",
        lambda *_a, **_k: outcomes,
    )
    monkeypatch.setattr("motet.core.workers.worker_assignment.is_platform_worker", lambda: True)
    # A fresh proxy: the module's logger may already be bound with the
    # session's processors (cache_logger_on_first_use), which capture_logs
    # cannot reach.
    monkeypatch.setattr("motet.core.workers.command_tasks.logger",
                        structlog.get_logger("motet.core.workers.command_tasks"))
    real_get = command_type_registry.get
    monkeypatch.setattr(
        command_type_registry, "get",
        lambda command_type, *a, **k: None if command_type == "core.ensure_tenant_seat" else real_get(command_type, *a, **k),
    )
    return {"redis": redis, "outcomes": outcomes}


def _transport(command_id: str) -> str:
    return json.dumps({
        "envelope": {"command_id": command_id, "command_type": "core.ensure_tenant_seat", "tenant_id": TENANT,
                     "project_id": "default", "timeout_seconds": 960},
        "payload": {"tenant_id": TENANT},
    })


def _run_on_platform(monkeypatch: pytest.MonkeyPatch, command_id: str, waiter_id: str) -> Dict[str, Any]:
    from motet.core.workers import command_tasks

    monkeypatch.setattr(command_tasks, "current_transport_task_id", lambda: waiter_id)
    return command_tasks._process_distributed_command_body(_transport(command_id), worker_id="platform-1")


def test_an_unknown_platform_command_is_answered_at_once_and_logged(
    monkeypatch: pytest.MonkeyPatch, platform_world: Dict[str, Any]
) -> None:
    redis = platform_world["redis"]
    with capture_logs() as logs:
        answer = _run_on_platform(monkeypatch, "cmd-1", "waiter-1")

    assert answer["error_type"] == "UnknownCommandTypeError"
    assert answer["error"].startswith("Unknown command type: core.ensure_tenant_seat.")
    assert f"boot {pc.boot_id()}" in answer["error"]
    stored = platform_world["outcomes"].stored["cmd-1"]
    assert stored["error_type"] == "UnknownCommandTypeError"
    assert stored["tenant_id"] == TENANT
    assert redis.lrange(tc.result_wake_key("waiter-1", TENANT), 0, -1), "the waiter was not woken"
    line = next(line for line in logs if line["event"] == "platform_command_unknown")
    assert line["log_level"] == "error"
    assert line["command_type"] == "core.ensure_tenant_seat"
    assert line["boot_id"] == pc.boot_id()
    assert line["registry_size"] > 0


def test_the_caller_of_ensure_tenant_seat_reads_the_error_not_a_timeout(
    monkeypatch: pytest.MonkeyPatch, platform_world: Dict[str, Any]
) -> None:
    from motet.core.commands.builtin.tenancy import ensure_tenant_seat
    from motet.core.commands.command_data_classes import EnsureTenantSeatData
    from motet.core.workers.routing import worker_communicator as wc

    redis = platform_world["redis"]
    command = ensure_tenant_seat(
        task_id="task-wake-1", conversation_id="tenant-wake-1", tenant_id=TENANT,
        data=EnsureTenantSeatData(tenant_id=TENANT, timeout_seconds=930, requested_by="wake_on_demand"),
        target_worker_id="platform", timeout_seconds=960,
    )
    monkeypatch.setattr(command, "serialize_for_transport", lambda **_k: "{}")
    monkeypatch.setattr(wc, "reclaim_if_unroutable", lambda *_a: None)
    runs: List[Any] = []

    def _platform_worker() -> None:
        key = tc.waiter_registry_key(command.command_id, tenant_id=TENANT)
        for _ in range(400):
            if "transport-wake" in redis.smembers(key):
                break
            worker_sleep(0.005)
        _run_on_platform(monkeypatch, command.command_id, "transport-wake")

    with WorkerExecutor(max_workers=1) as pool:

        def _enqueue(_command_data: str, *, queue_name: str) -> str:
            runs.append(pool.submit(_platform_worker))
            return "transport-wake"

        monkeypatch.setattr("motet.core.workers.taskiq_app.enqueue_process_command", _enqueue)
        started = time.monotonic()
        result = wc.WorkerCommunicator().send_command({"worker_id": "platform"}, command)
        runs[0].result(timeout=5)

    assert time.monotonic() - started < 5
    assert result["status"] == "error", result
    assert result["error_code"] == "command_failed"
    assert result["error_type"] == "UnknownCommandTypeError"
    assert "Unknown command type: core.ensure_tenant_seat" in result["error"]
    assert "timed out" not in result["error"]


def test_a_failed_wake_reaches_the_caller_as_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.commands.public_errors import CommandDispatchError, PublicErrorCode, public_error_for
    from motet.core.workers import command_invoker as ci

    wake_error = CommandDispatchError(
        "UnknownCommandTypeError: Unknown command type: core.ensure_tenant_seat. This worker has 16 command types",
        code="command_failed", error_type="UnknownCommandTypeError", command_type="core.ensure_tenant_seat",
    )

    def _failing_wake(*_a: Any, **_k: Any) -> None:
        raise wake_error

    monkeypatch.setattr("motet.core.workers.tenant_wake.should_wake_for", lambda **_k: True)
    monkeypatch.setattr("motet.core.workers.tenant_wake.wake_tenant", _failing_wake)
    node = ci.DistributedInvokerNode.__new__(ci.DistributedInvokerNode)
    command = type("C", (), {
        "distributed_context": type("Ctx", (), {"tenant_id": TENANT})(),
        "get_command_type": lambda self: "core.agent_turn",
    })()

    with pytest.raises(CommandDispatchError) as info:
        node._wake_tenant_for(command, None, "No workers passed filtering (killer: TenantDomainFilter)")

    assert info.value.code == "tenant_wake_failed"
    assert "Unknown command type: core.ensure_tenant_seat" in str(info.value)
    assert public_error_for(info.value).code is PublicErrorCode.UNAVAILABLE
    # A platform command the platform does not know is the platform's fault too.
    assert public_error_for(wake_error).code is PublicErrorCode.UNAVAILABLE
