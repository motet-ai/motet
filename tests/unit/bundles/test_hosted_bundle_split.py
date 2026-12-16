"""
Motet - Hosted Bundle Split Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-08

Description:
    A bundle's code runs in its process on the bundle's own seat; every
    other worker loads the rest and registers its commands and tools as
    proxies from the descriptors publish stored in the catalog. Covers the
    two load modes (``seat`` on the bundle's seat, ``declarative``
    everywhere else) on the calculator bundle, the command and tool
    proxies (dispatch shape, turn hook payloads, tool calls through
    ``tool_execution``), and publish's seat bring-up and bundle-worker
    scoping.

Dependencies:
    - pytest: test runner
    - tests/unit/test_bundle_loading: registry isolation and temp bundle helpers
    - tests/fixtures/memory_redis.MemoryRedis: in-memory Valkey for the catalog

Usage:
    pytest tests/unit/bundles/test_hosted_bundle_split.py -q

Notes:
    - The registries are snapshotted and restored around every test.
"""

from __future__ import annotations

import shutil
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from motet.core.bundles import hosting
from motet.core.bundles.hosted_proxies import HostedProxyError, is_hosted_proxy
from tests.fixtures.bundle_installs import install_bundle
from tests.fixtures.memory_redis import MemoryRedis
from tests.unit.test_bundle_loading import (  # noqa: F401 - isolate_registries is an autouse fixture
    CALCULATOR_TOOLS_DIR,
    _cleanup_sys_modules,
    _make_temp_bundle_dir,
    isolate_registries,
)

BUNDLE = "calculator-tools"
VERSION = "1.0.0"


@pytest.fixture
def redis(monkeypatch: pytest.MonkeyPatch) -> MemoryRedis:
    client = MemoryRedis()
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", lambda *a, **k: client)
    return client


@pytest.fixture
def bundle_dir():
    path = _make_temp_bundle_dir(BUNDLE, CALCULATOR_TOOLS_DIR)
    yield path
    _cleanup_sys_modules(BUNDLE)
    shutil.rmtree(path.parent, ignore_errors=True)


def _seat_load(bundle_dir) -> Dict[str, Any]:
    from motet.core.bundles.bundle_reload import _load_bundle

    return _load_bundle(BUNDLE, bundle_dir, None, VERSION, mode=hosting.LOAD_SEAT)


def _seat_descriptors() -> List[Dict[str, Any]]:
    """What the seat's bundle process describes, as publish stores it in the catalog."""
    from motet.core.bundles.process.manager import process_for
    from motet.core.bundles.process.registration import descriptors_from_describe

    return descriptors_from_describe(BUNDLE, process_for(BUNDLE).describe())


def _drop_code_registrations() -> None:
    from motet.core.bundles.bundle_reload import _unregister_bundle_commands, _unregister_bundle_tools

    _unregister_bundle_commands(BUNDLE)
    _unregister_bundle_tools(BUNDLE)


def _store_descriptors(redis: MemoryRedis, descriptors: List[Dict[str, Any]], version: str = VERSION) -> None:
    install_bundle(redis, BUNDLE, version, catalog={hosting.HOSTED_DESCRIPTORS_KEY: descriptors,
                                                   "namespace": "calculator"}, hosted=True)


def _declarative_load(bundle_dir) -> Dict[str, Any]:
    from motet.core.bundles.bundle_reload import _load_bundle

    return _load_bundle(BUNDLE, bundle_dir, None, VERSION, mode=hosting.LOAD_DECLARATIVE)


# --- load modes ---------------------------------------------------------------


def test_bundle_worker_loads_code_and_reports_its_descriptors(bundle_dir) -> None:
    loaded = _seat_load(bundle_dir)
    assert "calculator.calculate" in loaded["commands"]
    assert "calculator.math_tool" in loaded["tools"]
    assert loaded["workflows"] == []  # workflows load on standard workers
    by_name = {d["name"]: d for d in _seat_descriptors()}
    tool = by_name["calculator.math_tool"]
    assert tool["kind"] == "tool" and tool["schema"].get("properties"), tool
    command = by_name["calculator.calculate"]
    assert command["schema"].get("properties") and command["timeout_seconds"], command


def test_standard_worker_registers_proxies_from_the_catalog(bundle_dir, redis: MemoryRedis) -> None:
    from motet.core.commands.command_type_registry import command_type_registry
    from motet.core.tools import registry as tool_registry

    _seat_load(bundle_dir)
    seat_descriptors = _seat_descriptors()
    _drop_code_registrations()
    _store_descriptors(redis, seat_descriptors)

    loaded = _declarative_load(bundle_dir)
    assert "calculator.calculate" in loaded["commands"]
    assert "calculator.math_tool" in loaded["tools"]
    registration = command_type_registry.get("calculator.calculate")
    assert is_hosted_proxy(registration.implementation)
    seat_schema = {d["name"]: d for d in seat_descriptors}["calculator.calculate"]["schema"]
    assert registration.data_class.model_json_schema() == seat_schema
    described = {t["name"]: t for t in tool_registry.describe()}
    assert described["calculator.math_tool"]["schema"].get("properties")


def test_standard_worker_refuses_without_descriptors_for_the_version(bundle_dir, redis: MemoryRedis) -> None:
    with pytest.raises(RuntimeError, match="no descriptors"):
        _declarative_load(bundle_dir)
    _store_descriptors(redis, [], version="0.9.0")
    with pytest.raises(RuntimeError, match="catalog version '0.9.0'"):
        _declarative_load(bundle_dir)


def test_load_mode_is_declarative_off_the_bundles_own_seat(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(hosting.ENV_WORKER_BUNDLE, raising=False)
    assert hosting.bundle_load_mode("sales") == hosting.LOAD_DECLARATIVE
    monkeypatch.setenv(hosting.ENV_WORKER_BUNDLE, "crm")
    assert hosting.bundle_load_mode("sales") == hosting.LOAD_DECLARATIVE
    monkeypatch.setenv(hosting.ENV_WORKER_BUNDLE, "sales")
    assert hosting.bundle_load_mode("sales") == hosting.LOAD_SEAT


# --- proxies --------------------------------------------------------------------


@pytest.fixture
def proxies(bundle_dir, redis: MemoryRedis) -> Dict[str, Any]:
    _seat_load(bundle_dir)
    seat_descriptors = _seat_descriptors()
    _drop_code_registrations()
    _store_descriptors(redis, seat_descriptors)
    return _declarative_load(bundle_dir)


def test_command_proxy_carries_the_payload_to_the_bundle_worker(proxies) -> None:
    from motet.core.commands.command_type_registry import command_type_registry

    impl = command_type_registry.get("calculator.calculate").implementation
    data = impl._get_data_class().model_validate({"operation": "add", "a": 2, "b": 3})
    command = impl(data=data, task_id="t1", conversation_id="c1")
    assert command.get_command_type() == "calculator.calculate"
    assert command.data.model_dump()["a"] == 2  # extra fields survive for the real class
    with pytest.raises(HostedProxyError, match="this worker has its descriptor only"):
        command._do_execute({})


def test_a_command_proxy_keeps_its_payload_when_the_data_is_stored(proxies) -> None:
    """A command that carries a grant stores its data; the proxy's class declares none of its fields."""
    from motet.core.commands.command_type_registry import command_type_registry

    impl = command_type_registry.get("calculator.calculate").implementation
    data = impl._get_data_class().model_validate({"operation": "add", "a": 2, "b": 3})
    command = impl(data=data, task_id="t1", conversation_id="c1", tenant_id="acme")

    stored = command._create_command_data_instance(command._get_command_specific_data())

    dumped = stored.model_dump(mode="json")
    assert (dumped["operation"], dumped["a"], dumped["b"]) == ("add", 2, 3)


def test_a_declared_data_class_still_drops_fields_it_does_not_declare() -> None:
    from motet.core.commands.builtin.tool import tool_execution
    from motet.core.commands.command_data_classes import ToolExecutionData

    command = tool_execution(
        data=ToolExecutionData(tool_name="core.web_search", parameters={"query": "x"}),
        task_id="t1", conversation_id="c1", tenant_id="acme",
    )

    stored = command._create_command_data_instance(
        {**command._get_command_specific_data(), "not_a_field": 1}
    )

    assert "not_a_field" not in stored.model_dump()
    assert stored.tool_name == "core.web_search"


def test_a_command_proxy_routes_at_a_routing_priority(proxies) -> None:
    """The decorated command's own default (60) is refused by the router (dev, 2026-09-28)."""
    from motet.core.commands.command_type_registry import command_type_registry
    from motet.core.workers.routing.strategies.base import RoutingPriority

    impl = command_type_registry.get("calculator.calculate").implementation
    command = impl(data=impl._get_data_class().model_validate({}), task_id="t1", conversation_id="c1")
    assert RoutingPriority(command.distributed_context.priority) is RoutingPriority.NORMAL


def test_turn_hook_payload_passes_through_a_proxy(proxies) -> None:
    from motet.core.orchestration.turn.hook_models import TurnContextHookData
    from motet.core.orchestration.turn.hook_resolve import instantiate_hook_data, resolve_hook_implementation

    assert resolve_hook_implementation("calculator.calculate", slot="context_inject") is not None
    data = instantiate_hook_data("calculator.calculate", TurnContextHookData(messages=[], context={"k": "v"}))
    assert data.model_dump()["context"] == {"k": "v"}


def test_tool_proxy_dispatches_tool_execution(proxies, monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.tools import registry as tool_registry

    func = tool_registry.list_items()["calculator.math_tool"].func
    with pytest.raises(HostedProxyError, match="command context"):
        func(expression="1+1")

    sent: List[Any] = []
    response = {"tool_name": "calculator.math_tool", "result": {"value": 2}, "executed": True,
                "duration_ms": 3, "tool_outcome": {"status": "success"}}
    fake = SimpleNamespace(do=lambda cmd, data: sent.append(data) or response)
    monkeypatch.setattr("motet.core.commands.decorator.get_motet_context", lambda: fake)
    # The tool's own output, as a local tool returns it, not the command response.
    assert func(expression="1+1") == {"value": 2}
    assert sent[0].tool_name == "calculator.math_tool" and sent[0].parameters == {"expression": "1+1"}


# --- publish ------------------------------------------------------------------


def test_a_hosted_publish_brings_the_named_tenants_seats_or_a_shared_installs_running_ones(monkeypatch) -> None:
    """A shared install starts no seat; only a follower with a seat running now (any of its seats) is brought to the new pin."""
    from types import SimpleNamespace

    from motet.core.bundles import deploy
    from motet.core.bundles.deploy_models import BundleTargeting
    from motet.core.distributed.seats import registry as seat_registry
    from motet.core.distributed.seats import tenant as seat_tenant

    def _seat(tenant: str, index: int, state: str) -> SimpleNamespace:
        return SimpleNamespace(seat_id=seat_tenant.bundle_seat_ids(tenant, "sales", index + 1)[index], tenant_id=tenant,
                               role=seat_registry.BUNDLE_SEAT_ROLE, state=state, fields={"bundle_id": "sales"})

    # acme runs its first seat; hooli only its second (its first is released); globex has parked seats.
    records = [_seat("acme", 0, seat_registry.STATE_RUNNING), _seat("hooli", 0, "hibernated"),
               _seat("hooli", 1, seat_registry.STATE_RUNNING), _seat("globex", 0, "hibernated")]

    class _Registry:
        def list(self, *, tenant_id=None, role=None, state=None, host_id=None):
            return [r for r in records if r.tenant_id == tenant_id and (role is None or r.role == role)
                    and (state is None or r.state == state)]

    ensured: list = []
    monkeypatch.setattr(seat_registry, "get_seat_registry", lambda: _Registry())
    monkeypatch.setattr(seat_tenant, "ensure_bundle_seat", lambda **kw: ensured.append(kw["tenant_id"]))
    owners = ["platform", "acme", "globex", "hooli", "initech"]
    assert deploy._ensure_hosted_bundle_seats("sales", None, owners) == {} and ensured == ["acme", "hooli"]
    ensured.clear()
    deploy._ensure_hosted_bundle_seats("sales", BundleTargeting(tenant_ids=["globex", "initech"]), owners)
    assert ensured == ["globex", "initech"]


class _Readiness:
    WORKERS = {
        "std-1": ["core", "mcp"],
        "sales-1": ["bundle:sales"],
        "crm-1": ["bundle:crm"],
        "deployer": ["platform"],
    }

    def get_ready_workers(self) -> List[str]:
        return list(self.WORKERS)

    def get_worker_info(self, worker_id: str) -> Any:
        return SimpleNamespace(serves=self.WORKERS[worker_id], assigned_tenant_id="acme")


def test_a_bundle_worker_is_a_candidate_only_for_its_bundle(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.bundles import deploy
    from motet.core.bundles import bundle_converge
    from motet.core.bundles import deploy_models

    monkeypatch.setattr("motet.core.distributed.worker_readiness.WorkerReadinessService", _Readiness)
    monkeypatch.setattr("motet.core.distributed.worker_readiness.get_readiness_service", _Readiness)
    monkeypatch.setattr("motet.core.distributed.worker_tenancy.routing_tenants", lambda roster, **k: dict(roster))
    targeting = deploy_models.BundleTargeting(tenant_ids=["acme"])
    live = bundle_converge._resolve_live_targeted_workers(None, targeting, bundle_id="sales")
    assert live == ["std-1", "sales-1"]
    assert bundle_converge._resolve_live_targeted_workers(None, None) == ["std-1"]
    assert deploy._bundle_workers("sales", live) == ["sales-1"]


def test_no_bundle_can_ship_routing_modules() -> None:
    from motet.core.bundles import bundle_lint

    routing = {"routing/strategy.py": b"x = 1\n", "routing/_shared.py": b"y = 2\n"}
    hosted = {
        "config/exec.yaml": b"worker_requirements_path: worker/requirements.txt\n",
        "worker/requirements.txt": b"tabulate==0.9.0\n",
    }
    for files in (routing, {**hosted, **routing}):
        passed, errors = bundle_lint._lint_bundle(files)
        assert not passed
        assert [e.file for e in errors if "routing/" in e.message] == ["routing/strategy.py"]


def test_a_bundle_workers_sync_reads_only_its_own_registry_entry(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.bundles.bundle_reload import _registry_entries, _sync_owners

    from motet.core.workers import worker_assignment

    client = MemoryRedis()
    install_bundle(client, "sales", "1", tenants=["acme"], hosted=True)
    install_bundle(client, "crm", "1", tenants=["acme"])
    reads: List[str] = []
    original = client.smembers
    client.smembers = lambda key: reads.append(key) or original(key)  # type: ignore[method-assign]

    # The gateway gives a bundle seat its own bundle's rows and no list of installs: it reads by name.
    monkeypatch.setattr(worker_assignment, "get_worker_assignment", lambda: "acme")
    monkeypatch.setenv(hosting.ENV_WORKER_BUNDLE, "sales")
    (entry,) = _registry_entries(client)
    assert (entry["bundle_id"], entry["bundle_version"], entry["owner"]) == ("sales", "1", "acme")
    assert entry["targeting"]["tenant_ids"] == ["acme"]
    assert reads == [] and _sync_owners(client) == ["acme"]
    monkeypatch.delenv(hosting.ENV_WORKER_BUNDLE)
    assert [e["bundle_id"] for e in _registry_entries(client)] == ["crm", "sales"]
    assert "acme:bundle_registry:installs" in reads
    # A blank seat reads nothing until it is claimed.
    monkeypatch.setattr(worker_assignment, "get_worker_assignment", lambda: worker_assignment.ASSIGNMENT_UNASSIGNED)
    assert _registry_entries(client) == [] and _sync_owners(client) == []
