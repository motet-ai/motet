"""
Motet - Scoped waking: only a tenant's own work wakes its sleeping Valkey (unit)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-28

Description:
    The deploy of 2026-11-06 on dev-ovh woke every sleeping tenant twice:
    a platform publish (the platform's own command, run as tenant work)
    reached every tenant through logins that wake, and the platform's health
    check later reconnected those cached waking connections after a gateway
    restart. These tests hold the rule that closes both: a login wakes a
    tenant only inside that tenant's work.

    - A command's scope is its envelope's tenant; the platform's own
      command adds the tenants its data names (ensure acme's seat), and one
      that names none wakes no one. A schedule's fire is its tenant's work.
    - A request is its principal's tenant's work, and a tenant route's.
    - A waking connection is never reached outside its tenant's work: the
      commands sent to every instance and the health check leave it alone,
      and a tenant Valkey answering ``ASLEEP`` is healthy.
    - The preview store and a device's connection wake only their tenant.
    - Passes over registries (installs, package bytes, the fleet entry, the
      shared install) leave a sleeping owner out, unless the pass names it
      required (its own projections), which reads ``ASLEEP``; a registry
      write for one projects nothing and is not an error.
    - ``held_awake`` holds, wakes (with its cause) and puts back.

Dependencies:
    - motet.core.distributed.tenant_valkey_sleep, plane_router, redis_manager
    - motet.core.workers.command_tasks, schedule_tasks; motet.interfaces.http
    - motet.core.previews.store, motet.core.devices.presence
    - motet.core.bundles.bundle_registry, registry_views, bundle_projection, bundle_registry_ops
    - tests.fixtures.memory_redis.MemoryRedis

Usage:
    pytest tests/unit/distributed/test_scoped_waking.py -q
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from motet.core.distributed import tenant_valkey_sleep as sleep
from motet.core.distributed import tenant_valkeys as tv
from tests.fixtures.memory_redis import MemoryRedis

pytestmark = pytest.mark.unit

ACME_WAKES = "redis://fleet%3Aacme:pw@10.99.0.1:6390/0"
GLOBEX_WAKES = "redis://fleet%3Aglobex:pw@10.99.0.1:6390/0"
ACME_NOWAKE = "redis://fleet-nowake%3Aacme:pw@10.99.0.1:6390/0"


@pytest.fixture
def platform(monkeypatch: pytest.MonkeyPatch) -> MemoryRedis:
    redis = MemoryRedis()
    monkeypatch.setattr(tv, "_platform", lambda: redis)
    monkeypatch.setenv("MOTET_TENANT_VALKEY_SLEEP", "1")
    sleep._ASLEEP["at"] = -1e9
    return redis


def _asleep(redis: MemoryRedis, *tenants: str) -> None:
    redis.sadd(sleep.ASLEEP_KEY, *tenants)
    sleep._ASLEEP["at"] = -1e9


# --- what a command, a fire and a request are the work of ---


def test_a_command_is_its_envelopes_tenants_work() -> None:
    from motet.core.workers.command_tasks import command_tenant

    assert command_tenant(json.dumps({"envelope": {"tenant_id": "acme"}})) == "acme"
    assert command_tenant(json.dumps({"envelope": {}})) == "" and command_tenant("not json") == ""


def test_the_platforms_command_is_the_work_of_the_tenants_its_data_names() -> None:
    ensure = SimpleNamespace(data=SimpleNamespace(tenant_id="Acme"))
    propagate = SimpleNamespace(data={"tenant_ids": ["globex", "acme"]})
    upload = SimpleNamespace(data=SimpleNamespace(targeting=SimpleNamespace(tenant_ids=["initech"]), tenant_id=None))
    shared = SimpleNamespace(data=SimpleNamespace(targeting=None))
    assert sleep.command_tenants(ensure) == ["acme"]
    assert sleep.command_tenants(propagate) == ["globex", "acme"]
    assert sleep.command_tenants(upload) == ["initech"]
    assert sleep.command_tenants(shared) == [] and sleep.command_tenants(SimpleNamespace()) == []


def test_a_publish_is_its_publishers_work_and_an_install_is_not() -> None:
    """A platform admin's publish into globex's registry for acme reads and writes both; an install from globex reads
    globex's package from the record. Built from the real commands, as a platform worker rebuilds them."""
    from motet.core.bundles import deploy
    from motet.core.bundles import deploy_models as models

    def acts_for(command: Any, data: Any) -> list:
        made = command(task_id="t", conversation_id="", tenant_id="platform", principal_id="p", project_id="default",
                       data=type(data).model_validate(data.model_dump()))
        return sleep.command_tenants(made)

    for_acme = models.BundleTargeting(tenant_ids=["acme"])
    assert acts_for(deploy.deploy_bundle_upload, models.DeployBundleUploadData(
        zip_b64="eA==", publisher="Globex", targeting=for_acme)) == ["globex", "acme"]
    # For every tenant, or a check that installs nothing: still the publisher's.
    assert acts_for(deploy.deploy_bundle_upload, models.DeployBundleUploadData(
        zip_b64="eA==", publisher="globex", targeting=models.BundleTargeting())) == ["globex"]
    assert acts_for(deploy.validate_bundle_upload, models.ValidateBundleUploadData(
        zip_b64="eA==", publisher="globex")) == ["globex"]
    assert acts_for(deploy.withdraw_bundle, models.WithdrawBundleData(
        bundle_id="sales", bundle_version="v1", publisher="globex")) == ["globex"]
    # The step both share: a new version is the publisher's work, one it already holds is only installed.
    step = dict(bundle_id="sales", bundle_version="v1", bundle_ref="", source_fingerprint="", artifact_b64="",
                publisher="globex", targeting=for_acme)
    assert acts_for(deploy.publish_bundle, models.PublishBundleData(**step)) == ["globex", "acme"]
    assert acts_for(deploy.publish_bundle, models.PublishBundleData(**step, already_published=True)) == ["acme"]
    # The platform's own registry is always on; an install only names where the version comes from.
    assert acts_for(deploy.deploy_bundle_upload, models.DeployBundleUploadData(zip_b64="eA==")) == []
    assert acts_for(deploy.install_bundle, models.InstallBundleData(
        bundle_id="sales", tenant_ids=["acme"], publisher="globex")) == ["acme"]


def test_every_command_that_publishes_into_a_registry_says_so() -> None:
    """A new deploy command with a ``publisher`` is one or the other on purpose."""
    from pydantic import BaseModel

    from motet.core.bundles import deploy_models as models

    named = {n: c for n, c in vars(models).items()
             if isinstance(c, type) and issubclass(c, BaseModel) and "publisher" in c.model_fields}
    assert {n for n, c in named.items() if not hasattr(c, "works_in_publisher")} == {
        "InstallBundleData", "RollbackBundleData", "UndeployBundleData"}


def test_a_schedules_fire_is_its_tenants_work() -> None:
    from motet.core.workers.schedule_tasks import _schedule_tenant

    assert _schedule_tenant(json.dumps({"tenant_id": "acme", "schedule_id": "s1"})) == "acme"
    assert _schedule_tenant("{}") == "" and _schedule_tenant("[") == ""


def test_a_tenant_route_is_also_the_work_of_the_tenant_in_its_path() -> None:
    from motet.interfaces.http import request_path_tenant

    assert request_path_tenant("/api/v1/tenants/acme/domain") == "acme"
    assert request_path_tenant("/api/v1/tenants/Globex") == "globex"
    assert request_path_tenant("/api/v1/tenants/domains") == "" and request_path_tenant("/api/v1/tenants") == ""
    assert request_path_tenant("/api/v1/seats") == ""


def test_a_platform_admins_change_is_also_the_work_of_the_tenant_it_names() -> None:
    """One rule for every route: staff changing another tenant wake it, by its path or its ``tenant_id`` query."""
    from motet.interfaces.http import request_named_tenant

    staff = SimpleNamespace(roles=["motet-admin"], tenant_id="operator")
    admin = SimpleNamespace(roles=["tenant-admin"], tenant_id="acme")
    assert request_named_tenant("PUT", "/api/v1/people/u1/roles/approver", "Acme", staff) == "acme"
    assert request_named_tenant("PATCH", "/api/v1/tenants/globex/plan", None, staff) == "globex"
    assert request_named_tenant("DELETE", "/api/v1/tenants/globex/domain", "acme", staff) == "globex"  # the path wins
    # A read wakes no one; nor does a change that names no tenant, every tenant, or the platform's own.
    assert request_named_tenant("GET", "/api/v1/people", "acme", staff) == ""
    assert request_named_tenant("POST", "/api/v1/tenants", None, staff) == ""
    assert request_named_tenant("POST", "/api/v1/vault", "__all__", staff) == ""
    assert request_named_tenant("POST", "/api/v1/vault", "platform", staff) == ""
    # Nobody else acts in another tenant, so nobody else's request widens what wakes.
    assert request_named_tenant("PUT", "/api/v1/people/u1/roles/approver", "globex", admin) == ""
    assert request_named_tenant("PUT", "/api/v1/people/u1/roles/approver", "acme", None) == ""


def test_scopes_are_entered_and_left_in_order() -> None:
    token = sleep.enter_waking("platform", "acme")
    try:
        assert sleep.wakes_for("acme") and not sleep.wakes_for("globex")
    finally:
        sleep.exit_waking(token)
    assert sleep.waking_scope() == frozenset()


# --- a waking connection stays inside its tenant's work ---


def test_commands_sent_to_every_instance_never_reach_another_tenants_waking_connection(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """dev-ovh 20:27:32: SCRIPT LOAD / FT._LIST over every cached client would reconnect a waking one."""
    from motet.core.distributed.plane_router import PlaneRouter

    monkeypatch.delenv("MOTET_TENANT_VALKEY_TEST_INSTANCE", raising=False)

    router = PlaneRouter(object(), lambda url: url, is_async=False, platform_url="redis://platform/0")
    for url in (ACME_WAKES, GLOBEX_WAKES, ACME_NOWAKE):
        router.client_for_url(url)
    assert router.every_url() == sorted({"redis://platform/0", ACME_NOWAKE})
    with sleep.waking("acme"):
        assert router.every_url() == sorted({"redis://platform/0", ACME_NOWAKE, ACME_WAKES})
    assert sleep.waking_login_tenant(GLOBEX_WAKES) == "globex" and sleep.waking_login_tenant(ACME_NOWAKE) == ""


def test_a_sleeping_valkeys_answer_is_a_healthy_one(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.distributed.redis_manager import UnifiedRedisManager

    def _asleep_ping() -> None:
        raise ConnectionError("ASLEEP tenant 'acme''s Valkey is asleep")

    manager = UnifiedRedisManager.__new__(UnifiedRedisManager)
    monkeypatch.setattr(manager, "get_sync_client", lambda client_id: SimpleNamespace(ping=_asleep_ping))
    assert manager.health_check_sync("worker_readiness") is True  # its gateway answered: up


# --- tenant work that names its tenant ---


def test_the_preview_store_wakes_only_the_previews_tenant(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.previews.store import PreviewStore, new_id

    seen: List[frozenset] = []
    preview_id = new_id()

    class _Recording(MemoryRedis):
        def get(self, key: str) -> Any:
            seen.append(sleep.waking_scope())
            return super().get(key)

    store = PreviewStore(_Recording())
    store.get("acme", preview_id)
    store.end("globex", preview_id, "closed")
    store.spend_ticket("not-a-token")
    assert seen == [frozenset({"acme"}), frozenset({"globex"})] and sleep.waking_scope() == frozenset()


def test_a_devices_connection_wakes_only_its_tenants(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.devices import presence

    scopes: List[frozenset] = []

    class _Pipe:
        def zadd(self, *a: Any, **k: Any) -> None:
            scopes.append(sleep.waking_scope())

        def zremrangebyscore(self, *a: Any) -> None:
            pass

        def execute(self) -> None:
            scopes.append(sleep.waking_scope())

    monkeypatch.setattr(presence, "_client", lambda: SimpleNamespace(pipeline=lambda transaction=False: _Pipe()))
    devices = [SimpleNamespace(device_id="d1", tenant_id="acme", principal_id="u1"),
               SimpleNamespace(device_id="d2", tenant_id="globex", principal_id="u2")]
    presence.mark_online(devices, True, now=1000.0)
    assert set(scopes) == {frozenset({"acme", "globex"})} and sleep.waking_scope() == frozenset()


# --- passes over registries leave a sleeping owner out ---


def test_registry_reads_across_owners_leave_a_sleeping_owner_out(platform: MemoryRedis,
                                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.bundles import bundle_registry as registry
    from motet.core.bundles import registry_views as views

    _asleep(platform, "examples")
    read: List[str] = []

    def _list_installs(redis: Any, owner: str) -> list:
        read.append(owner)
        if owner == "byok-test":  # asleep since the set was read
            raise ConnectionError("ASLEEP tenant 'byok-test''s Valkey is asleep")
        return [SimpleNamespace(name=f"b-{owner}", bundle_version="v1", publisher=owner)]

    monkeypatch.setattr(registry, "list_installs", _list_installs)
    found = registry.installs_for(None, ["acme", "examples", "byok-test"])
    assert [owner for owner, _ in found] == ["acme"] and read == ["acme", "byok-test"]
    with sleep.waking("examples"):  # its own work reads it
        assert [owner for owner, _ in registry.installs_for(None, ["examples"])] == ["examples"]
    # A writer of the owner's own projections names it required: an ASLEEP answer, never a read without it.
    for owner in ("examples", "byok-test"):
        with pytest.raises(ConnectionError) as raised:
            registry.installs_for(None, ["acme", owner], required=[owner])
        assert sleep.is_asleep_error(raised.value)

    monkeypatch.setattr(views, "read_owners", lambda redis, tenant_id=None: ["examples", "byok-test", "platform"])

    def _bytes(redis: Any, owner: str, name: str, version: str) -> Any:
        if owner == "byok-test":
            raise ConnectionError("ASLEEP tenant 'byok-test''s Valkey is asleep")
        return b"zip" if owner == "platform" else None

    monkeypatch.setattr(registry, "fetch_package_bytes", _bytes)
    assert views.fetch_bytes(None, "weather", "v1") == b"zip"
    monkeypatch.setattr(registry, "fetch_package_bytes", lambda *a: (_ for _ in ()).throw(RuntimeError("NOPERM")))
    with pytest.raises(RuntimeError):
        views.fetch_bytes(None, "weather", "v1")


def test_a_registry_write_for_a_sleeping_owner_skips_its_projection_without_an_error(
        monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.bundles import bundle_projection

    errors: List[str] = []
    monkeypatch.setattr(bundle_projection, "_existing_keys", lambda redis, owner: (_ for _ in ()).throw(
        ConnectionError("ASLEEP tenant 'acme''s Valkey is asleep")))
    monkeypatch.setattr(bundle_projection.logger, "error", lambda event, **kw: errors.append(event))
    assert bundle_projection.project_owner(None, "acme", 3, SimpleNamespace()) is False and errors == []
    monkeypatch.setattr(bundle_projection, "_existing_keys", lambda redis, owner: (_ for _ in ()).throw(
        ConnectionError("connection refused")))
    assert bundle_projection.project_owner(None, "acme", 3, SimpleNamespace()) is False
    assert errors == ["bundle_projection_failed"]


def test_a_shared_publish_skips_sleeping_tenants_for_their_seat_starts_to_install(
        platform: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.bundles import bundle_registry as registry
    from motet.core.bundles import bundle_registry_ops as ops
    from motet.core.bundles import registry_views as views

    _asleep(platform, "examples")
    installed: List[str] = []
    monkeypatch.setattr(views, "known_tenants", lambda redis, also=(): ["acme", "byok-test", "examples"])
    monkeypatch.setattr(registry, "declined", lambda redis, tenant: (_ for _ in ()).throw(
        ConnectionError("ASLEEP tenant 'byok-test''s Valkey is asleep")) if tenant == "byok-test" else set())
    monkeypatch.setattr(registry, "get_install", lambda redis, tenant, name: None)
    monkeypatch.setattr(registry, "get_package", lambda *a: SimpleNamespace(catalog={}))
    monkeypatch.setattr("motet.core.bundles.namespaces.namespace_install_conflict", lambda *a, **k: "")
    monkeypatch.setattr(registry, "install_package", lambda redis, **kw: installed.append(kw["tenant_id"]))
    monkeypatch.setattr(registry, "bump_shared_generation", lambda redis: None)
    out = ops._install_published(None, SimpleNamespace(command_id="c1", principal_id=""), bundle_id="weather",
                                 bundle_version="v1", targeting=None, publisher="platform")
    assert installed == ["platform", "acme"] and out["owners"] == ["platform", "acme"]


# --- the deliberate wake ---


def test_held_awake_holds_wakes_with_its_cause_and_puts_back(platform: MemoryRedis,
                                                             monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.distributed.seats.registry import MemorySeatStore, SeatRegistry

    registry = SeatRegistry(MemorySeatStore())
    _asleep(platform, "acme")
    log: List[Any] = []

    def _wake_asleep(tenants: Any) -> List[str]:
        log.append(("wake", sorted(tenants), sleep.current_wake_cause(), registry.holds("acme")))
        return sorted(tenants)

    monkeypatch.setattr(sleep, "wake_asleep", _wake_asleep)
    monkeypatch.setattr(sleep, "sleep_now", lambda tenant, registry=None: log.append(("park", tenant)) or "asleep")
    with sleep.held_awake(["acme", "globex"], holder="operator-mcp-publish", cause="operator_mcp",
                          registry=registry) as woken:
        assert woken == ["acme"]
    assert log == [("wake", ["acme"], "operator_mcp", ["operator-mcp-publish"]), ("park", "acme")]
    assert registry.holds("acme") == [] and "operator_mcp" in sleep.DEPLOY_WAKE_CAUSES
    monkeypatch.setenv("MOTET_TENANT_VALKEY_SLEEP", "0")
    with sleep.held_awake(["acme"], holder="h", cause="c", registry=registry) as woken:
        assert woken == []


def test_held_awake_holds_the_awake_tenants_too_and_wakes_one_that_fell_asleep_around_its_hold(
        platform: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.distributed.seats.registry import MemorySeatStore, SeatRegistry

    registry = SeatRegistry(MemorySeatStore())
    wakes: List[List[str]] = []
    parked: List[str] = []

    def _wake_asleep(tenants: Any) -> List[str]:
        wakes.append(sorted(tenants))
        if len(wakes) == 1:
            _asleep(platform, "initech")  # a sleep that had passed its hold check lands now
        return sorted(tenants)

    monkeypatch.setattr(sleep, "wake_asleep", _wake_asleep)
    monkeypatch.setattr(sleep, "sleep_now", lambda tenant, registry=None: parked.append(tenant) or "asleep")
    _asleep(platform, "acme")
    with sleep.held_awake(["acme", "globex", "initech"], holder="bundle-base-check", cause="base_check",
                          registry=registry) as woken:
        # Every tenant is held for the block, so the idle sweep sleeps none of them under the check.
        assert all(registry.holds(t) == ["bundle-base-check"] for t in ("acme", "globex", "initech"))
        assert woken == ["acme", "initech"]
    assert wakes == [["acme"], ["initech"]]
    assert parked == ["acme", "initech"]  # only what it woke goes back to sleep
    assert all(registry.holds(t) == [] for t in ("acme", "globex", "initech"))


def test_the_operator_publish_holds_its_test_tenants_and_no_other(monkeypatch: pytest.MonkeyPatch) -> None:
    from contextlib import contextmanager

    from motet.core.bundles import operator_mcp

    held: Dict[str, Any] = {}

    @contextmanager
    def _held(tenants: Any, *, holder: str, cause: str, **_: Any) -> Any:
        held.update(tenants=list(tenants), holder=holder, cause=cause)
        yield []

    restarted: List[List[str]] = []
    monkeypatch.setattr(sleep, "held_awake", _held)
    monkeypatch.setattr("motet.core.distributed.tenant_valkeys.restart_lost_here",
                        lambda tenant_ids=None: restarted.append(list(tenant_ids)) or {"restarted": [], "errors": {}})
    monkeypatch.setattr(operator_mcp, "_publish", lambda plan: {sid: {"status": "ok"} for sid, *_ in plan})
    monkeypatch.setenv(operator_mcp.ENV_TEST_TENANTS, "acme")
    catalog = {"services": [{"service_id": "weather"}, {"service_id": "github"}]}
    assert operator_mcp.publish_operator_mcp_servers(catalog) == {"weather": {"status": "ok"}, "github": {"status": "ok"}}
    assert held == {"tenants": ["acme"], "holder": operator_mcp.HOLDER, "cause": "operator_mcp"}
    # Lost Valkeys of the tenants it publishes into start first (a stack just brought up again).
    assert restarted == [["operator", "acme"]]


def _scope_in_body(monkeypatch: pytest.MonkeyPatch, command: Any) -> List[frozenset]:
    """Run the command body over ``command``; the waking scope inside it (read where the body checks a seat)."""
    from motet.core.commands.distributed import DistributedCommand
    from motet.core.workers import command_tasks
    from tests.fixtures.memory_redis import pin_redis_manager

    pin_redis_manager(monkeypatch, MemoryRedis())
    seen: List[frozenset] = []
    monkeypatch.setattr(DistributedCommand, "deserialize_from_transport", staticmethod(lambda _data: command))
    monkeypatch.setattr("motet.core.security.user_grant_dispatch.remint_for_resume", lambda _c: None)
    monkeypatch.setattr("motet.core.security.user_grant_check.check_command_grant", lambda _c: None)
    monkeypatch.setattr(command_tasks, "_maybe_resume_continuation_parent", lambda _c: None)
    monkeypatch.setattr(command_tasks, "persist_command_wait_outcome", lambda *a, **k: None)
    monkeypatch.setattr(command_tasks, "_seat_request_refusal",
                        lambda _c: seen.append(sleep.waking_scope()) or "stop here")
    command_tasks._process_distributed_command_body("{}", worker_id="platform_a")
    assert sleep.waking_scope() == frozenset()  # reset when the body ends
    return seen


def test_the_platforms_command_body_runs_as_the_work_of_the_tenant_it_names(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.commands.builtin.tenancy import ensure_tenant_seat
    from motet.core.commands.command_data_classes import EnsureTenantSeatData
    from motet.core.commands.builtin.tool import tool_execution
    from motet.core.commands.command_data_classes import ToolExecutionData

    ensure = ensure_tenant_seat(task_id="t1", conversation_id="seat-roll-acme", tenant_id="platform",
                                data=EnsureTenantSeatData(tenant_id="acme"))
    assert _scope_in_body(monkeypatch, ensure) == [frozenset({"platform", "acme"})]
    # A tenant's command wakes its own tenant only, whatever its data names.
    tool = tool_execution(task_id="t2", conversation_id="c2", tenant_id="globex", principal_id="u",
                          data=ToolExecutionData(tool_name="x.y", parameters={"tenant_id": "acme"}))
    assert _scope_in_body(monkeypatch, tool) == [frozenset()]  # the body adds nothing: the task's scope stands
