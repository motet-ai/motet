"""
Motet - A bundle worker's proxies for the tenant's other bundles: tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-07

Description:
    Unit tests for ``motet.core.bundles.tenant_proxies`` and the command
    handle: a bundle worker registers proxies for the tenant's other bundles
    from the discovery catalog, drops those of a bundle that left it, learns
    of a new bundle on a lookup miss and on any registry notice, and
    ``motet.commands.get`` returns a handle that composition accepts.

Dependencies:
    - tests.fixtures.memory_redis.MemoryRedis: the catalog's store
    - motet.core.bundles.tenant_proxies / hosted_proxies
    - motet.core.commands.context: MotetContext, CommandHandle

Usage:
    pytest tests/unit/bundles/test_tenant_proxies.py -q

Notes:
    - The catalog is written the way the publisher writes it: a gzipped
      manifest whose entries name their source, and one intent per source.
"""

from __future__ import annotations

import base64
import gzip
import json
from typing import Any, Dict, Iterator, List, Optional

import pytest

from motet.core.bundles import tenant_proxies
from motet.core.bundles.hosted_proxies import is_hosted_proxy
from motet.core.commands.command_type_registry import command_type_registry
from motet.core.commands.context import CommandHandle, MotetContext
from motet.core.tools import registry as tool_registry
from motet.core.tools import catalog_blob
from motet.core.tools.catalog_publisher import source_intent_key
from motet.core.tools.tenant_catalog import tenant_manifest_key
from tests.fixtures.memory_redis import MemoryRedis

TENANT = "acme"
OWN = "plan-mode"
PROXIED = ("get-news", "roundtable", "late-bundle")


@pytest.fixture(autouse=True)
def _no_held_blob(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each test starts with no blob copy held by the process."""
    monkeypatch.setattr(tenant_proxies, "_BLOB_CACHE", {})


def _command(name: str, **extra: Any) -> Dict[str, Any]:
    return {
        "kind": "command",
        "name": name,
        "description": f"{name} description",
        "schema": {"type": "object", "properties": {"topic": {"type": "string"}}},
        "timeout_seconds": 45,
        "priority": None,
        **extra,
    }


def _tool(name: str) -> Dict[str, Any]:
    return {"kind": "tool", "name": name, "description": f"{name} tool", "schema": {"type": "object"}}


def _publish(redis: MemoryRedis, bundles: Dict[str, Optional[List[Dict[str, Any]]]], *, platform: tuple = ()) -> None:
    """Write the catalog: ``bundles`` maps a bundle to its descriptors (None = a tombstone).

    Writes the tenant's name index too, as the platform's publish does: each descriptor's name served by its
    bundle, a tombstoned bundle's names gone.
    """
    from motet.core.bundles.bundle_names import invalidate, names_key

    entries: Dict[str, Dict[str, Any]] = {"core-doc": {"origin": "platform", "source_id": "platform:core"}}
    platform_entries: Dict[str, Dict[str, Any]] = {}
    platform_sources: Dict[str, List[Dict[str, Any]]] = {}
    index = names_key(TENANT)
    for bundle_id, descriptors in bundles.items():
        for name, served_by in list((redis.hgetall(index) or {}).items()):
            if (served_by.decode() if isinstance(served_by, bytes) else served_by) == bundle_id:
                redis.hdel(index, name)
        for desc in descriptors or []:
            redis.hset(index, desc["name"], bundle_id)
        if bundle_id in platform:
            # A platform-catalog bundle reaches the tenant through its copy of the platform blob.
            platform_sources[f"bundle:{bundle_id}"] = [d for d in descriptors or [] if d["kind"] in ("command", "tool")]
            for desc in descriptors or []:
                platform_entries[f"{desc['kind']}:{desc['name']}"] = {"origin": "platform",
                                                                     "source_id": f"bundle:{bundle_id}"}
            continue
        redis.set(
            source_intent_key(TENANT, f"bundle:{bundle_id}"),
            json.dumps({
                "source_id": f"bundle:{bundle_id}",
                "tombstone": descriptors is None,
                "descriptors": descriptors or [],
            }),
        )
        for desc in descriptors or []:
            entries[f"{desc['kind']}:{desc['name']}"] = {"origin": "tenant", "source_id": f"bundle:{bundle_id}"}
        if descriptors is None:
            entries[f"gone:{bundle_id}"] = {"origin": "tenant", "source_id": f"bundle:{bundle_id}"}
    blob = base64.b64encode(gzip.compress(json.dumps({"id_to_entry": entries}).encode("utf-8"))).decode("ascii")
    redis.set(tenant_manifest_key(TENANT), blob)
    if platform:
        copy = catalog_blob.CatalogBlob(version=f"v{len(platform_sources)}", embedding_model="m", dim=0, ids=[],
                                        entries=platform_entries, vectors=b"", sources=platform_sources)
        redis.set(catalog_blob.tenant_blob_key(TENANT), catalog_blob.encode_blob(copy))
        redis.set(catalog_blob.tenant_blob_version_key(TENANT), copy.version)
    invalidate()


def _drop_test_registrations() -> None:
    for bundle_id in PROXIED:
        command_type_registry.unregister_namespace(bundle_id)
        for name in list((tool_registry.list_items() or {}).keys()):
            if name.startswith(f"{bundle_id}."):
                tool_registry.unregister(name)


@pytest.fixture
def seat(monkeypatch: pytest.MonkeyPatch) -> Iterator[MemoryRedis]:
    """This process is ``plan-mode``'s bundle worker for ``acme``; its manifest's namespace is ``plan-mode``."""
    from dataclasses import replace

    from motet.core.bundles import hosting, permissions
    from motet.core.workers import worker_assignment

    monkeypatch.setattr(permissions, "declared",
                        lambda bundle_id: replace(permissions.EMPTY, namespace=OWN) if bundle_id == OWN
                        else permissions.EMPTY)
    monkeypatch.setenv(hosting.ENV_WORKER_BUNDLE, OWN)
    monkeypatch.setenv("MOTET_WORKER_ASSIGNED_TENANT_ID", TENANT)
    monkeypatch.setattr(worker_assignment, "assigned_product_tenant_id", lambda: TENANT)
    tenant_proxies.reset_for_tests()
    _drop_test_registrations()
    store = MemoryRedis()
    # The name index and the blob copy are read with the process's own clients: the seat's store.
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", lambda *a, **k: store)
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_portal_redis_client", lambda *a, **k: store)
    yield store
    _drop_test_registrations()
    tenant_proxies.reset_for_tests()


def test_it_reads_the_bundles_and_descriptors_of_the_tenants_catalog(seat: MemoryRedis) -> None:
    _publish(seat, {
        "get-news": [_command("get-news.fetch_articles"), _tool("get-news.search")],
        "roundtable": [_tool("roundtable.invite"), {"kind": "workflow", "name": "roundtable.discuss"}],
        OWN: [_command("plan-mode.write_plan")],
    })

    assert tenant_proxies.catalog_bundle_ids(TENANT, seat) == ["get-news", OWN, "roundtable"]
    names = [d["name"] for d in tenant_proxies.bundle_descriptors(TENANT, "roundtable", seat)]
    assert names == ["roundtable.invite"]  # commands and tools only
    assert tenant_proxies.bundle_descriptors(TENANT, "missing", seat) == []


def test_a_bundle_worker_registers_proxies_for_the_other_bundles(seat: MemoryRedis) -> None:
    _publish(seat, {
        "get-news": [_command("get-news.fetch_articles"), _tool("get-news.search")],
        "roundtable": [_tool("roundtable.invite")],
        OWN: [_command("plan-mode.write_plan")],
    })

    summary = tenant_proxies.refresh_tenant_proxies(seat)

    assert summary["bundles"] == ["get-news", "roundtable"]
    assert summary["commands"] == ["get-news.fetch_articles"]
    assert summary["tools"] == ["get-news.search", "roundtable.invite"]
    registration = command_type_registry.get("get-news.fetch_articles")
    assert registration is not None and is_hosted_proxy(registration.implementation)
    assert registration.bundle_id == "get-news"
    assert "get-news.search" in tool_registry.list_items()
    # Its own bundle is loaded from its code, never proxied.
    assert command_type_registry.get("plan-mode.write_plan") is None


def test_a_proxy_routes_by_its_bundles_component(seat: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    """The router sends a bundle's command to its seat by the command's component; a routing field a stored descriptor still names is not read."""
    from motet.core.workers.components import component_of
    from tests.fixtures.bundle_names import serve_names

    serve_names(monkeypatch, {"get-news.fetch_articles": "get-news"})

    _publish(seat, {"get-news": [_command("get-news.fetch_articles", required_capabilities=["some_capability"])]})
    tenant_proxies.refresh_tenant_proxies(seat)

    implementation = command_type_registry.get("get-news.fetch_articles").implementation
    command = implementation(
        data={"topic": "ai"}, task_id="t1", tenant_id=TENANT, principal_id="user-1", project_id="sales",
    )

    assert command.get_command_type() == "get-news.fetch_articles"
    assert not hasattr(command.distributed_context, "required_capabilities")
    assert component_of(command.get_command_type(), command.data) == "bundle:get-news"
    assert command.distributed_context.timeout_seconds == 45


def test_a_bundle_in_the_platform_catalog_is_read_from_the_tenants_blob_copy(seat: MemoryRedis) -> None:
    _publish(seat, {"get-news": [_command("get-news.fetch_articles")]}, platform=("get-news",))

    summary = tenant_proxies.refresh_tenant_proxies(seat)

    assert summary["commands"] == ["get-news.fetch_articles"]


def test_a_bundle_seats_descriptor_reads_are_all_its_tenants_keys(seat: MemoryRedis,
                                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.fixtures.plane_guard import PlaneGuard

    _publish(seat, {"get-news": [_command("get-news.fetch_articles")], "roundtable": [_tool("roundtable.invite")]},
             platform=("get-news",))
    guard = PlaneGuard(seat)
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", lambda *a, **k: guard)
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_portal_redis_client", lambda *a, **k: guard)

    summary = tenant_proxies.refresh_tenant_proxies(guard)

    assert summary["commands"] == ["get-news.fetch_articles"] and summary["tools"] == ["roundtable.invite"]
    assert guard.violations == []
    assert guard.planes_seen() == {f"tenant:{TENANT}"}


def test_a_bundle_that_left_the_catalog_loses_its_proxies(seat: MemoryRedis) -> None:
    _publish(seat, {
        "get-news": [_command("get-news.fetch_articles"), _tool("get-news.search")],
        "roundtable": [_tool("roundtable.invite")],
    })
    tenant_proxies.refresh_tenant_proxies(seat)

    _publish(seat, {"get-news": None, "roundtable": [_tool("roundtable.invite")]})
    summary = tenant_proxies.refresh_tenant_proxies(seat)

    assert summary["removed"] == ["get-news"]
    assert command_type_registry.get("get-news.fetch_articles") is None
    assert "get-news.search" not in tool_registry.list_items()
    assert "roundtable.invite" in tool_registry.list_items()


def test_a_command_the_bundle_dropped_loses_its_proxy(seat: MemoryRedis) -> None:
    _publish(seat, {"get-news": [_command("get-news.fetch_articles"), _command("get-news.old")]})
    tenant_proxies.refresh_tenant_proxies(seat)

    _publish(seat, {"get-news": [_command("get-news.fetch_articles")]})
    tenant_proxies.refresh_tenant_proxies(seat)

    assert command_type_registry.get("get-news.old") is None
    assert command_type_registry.get("get-news.fetch_articles") is not None


def test_a_worker_that_is_not_a_bundle_worker_registers_nothing(
    seat: MemoryRedis, monkeypatch: pytest.MonkeyPatch
) -> None:
    from motet.core.bundles import hosting

    _publish(seat, {"get-news": [_command("get-news.fetch_articles")]})
    monkeypatch.delenv(hosting.ENV_WORKER_BUNDLE)

    assert tenant_proxies.refresh_tenant_proxies(seat) == {"skipped": "not a bundle worker"}
    assert tenant_proxies.refresh_for_missing("get-news.fetch_articles", seat) is False
    assert command_type_registry.get("get-news.fetch_articles") is None


def test_a_miss_refreshes_once_for_a_name_under_another_bundle(seat: MemoryRedis) -> None:
    _publish(seat, {"get-news": [_command("get-news.fetch_articles")]})

    assert tenant_proxies.refresh_for_missing("plan-mode.unknown", seat) is False   # its own bundle
    assert tenant_proxies.refresh_for_missing("core.unknown", seat) is False
    assert tenant_proxies.refresh_for_missing("mcp.github.list_issues", seat) is False
    assert tenant_proxies.refresh_for_missing("bare", seat) is False
    assert tenant_proxies.refresh_for_missing("motet_admin.get_worker_summary", seat) is False
    assert tenant_proxies.refresh_for_missing("workflow.research", seat) is False
    assert tenant_proxies.refresh_for_missing("get-news.brief.run", seat) is False  # three parts: no proxy has that shape
    assert tenant_proxies.refresh_for_missing("late-bundle.run", seat) is True
    assert command_type_registry.get("get-news.fetch_articles") is not None
    # A second miss inside the window reads nothing.
    _publish(seat, {"late-bundle": [_command("late-bundle.run")]})
    assert tenant_proxies.refresh_for_missing("late-bundle.run", seat) is False
    assert command_type_registry.get("late-bundle.run") is None


def _context(monkeypatch: pytest.MonkeyPatch) -> tuple:
    motet = MotetContext(
        task_id="t1", command_id="c1", tenant_id=TENANT, project_id="sales",
        principal_id="user-1", conversation_id="conv-1", bundle_id=OWN,
    )
    built: List[Any] = []

    def _call(command: Any, data: Any = None, **kwargs: Any) -> Dict[str, Any]:
        built.append(motet._build_child_command(command, data, **kwargs))
        return {"status": "success", "data": {"ok": True}}

    monkeypatch.setattr(motet, "do", _call, raising=False)
    return motet, built


def test_commands_get_returns_a_handle(seat: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    _publish(seat, {"get-news": [_command("get-news.fetch_articles")]})
    tenant_proxies.refresh_tenant_proxies(seat)
    motet, _ = _context(monkeypatch)

    handle = motet.commands.get("get-news.fetch_articles")

    assert isinstance(handle, CommandHandle)
    assert handle.name == "get-news.fetch_articles"
    assert handle.bundle_id == "get-news"
    assert handle.description == "get-news.fetch_articles description"
    assert handle.schema["properties"] == {"topic": {"type": "string"}}
    assert handle.timeout_seconds == 45
    assert json.loads(json.dumps(handle.to_dict()))["name"] == "get-news.fetch_articles"
    assert "get-news.fetch_articles" in motet.commands.list()
    assert motet.commands.list(bundle_id="get-news") == ["get-news.fetch_articles"]


def test_a_handle_composes_like_a_function(seat: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    _publish(seat, {"get-news": [_command("get-news.fetch_articles")]})
    tenant_proxies.refresh_tenant_proxies(seat)
    motet, built = _context(monkeypatch)

    motet.commands.run("get-news.fetch_articles", {"topic": "ai"})
    motet.do(motet.commands.get("get-news.fetch_articles"), data={"topic": "space"})

    assert [c.get_command_type() for c in built] == ["get-news.fetch_articles"] * 2
    assert [c.data.model_dump()["topic"] for c in built] == ["ai", "space"]
    context = built[0].distributed_context
    assert (context.tenant_id, context.principal_id, context.project_id) == (TENANT, "user-1", "sales")
    assert context.parent_command_id == "c1"


def test_a_lookup_miss_finds_a_bundle_published_since(
    seat: MemoryRedis, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "motet.core.distributed.redis_manager.get_sync_redis_client", lambda *_a, **_k: seat
    )
    motet, built = _context(monkeypatch)
    assert motet.commands.get("late-bundle.run") is None   # nothing published yet; this miss refreshed

    tenant_proxies.reset_for_tests()
    _publish(seat, {"late-bundle": [_command("late-bundle.run")]})

    assert motet.commands.get("late-bundle.run").name == "late-bundle.run"
    with pytest.raises(ValueError, match="Unknown command type"):
        motet.commands.run("late-bundle.absent", {})


def test_core_commands_resolve_by_bare_and_qualified_name(monkeypatch: pytest.MonkeyPatch) -> None:
    motet, _ = _context(monkeypatch)

    qualified = motet.commands.get("core.tool_execution")
    bare = motet.commands.get("tool_execution")

    assert qualified is not None and qualified.name == "core.tool_execution"
    assert bare is not None and bare.name == "core.tool_execution"
    assert motet.commands.get("nonexistent_command_xyz") is None


def test_the_gateway_lets_a_bundle_seat_read_the_catalog() -> None:
    """The keys a refresh reads are ones the gateway gives the ``bundle`` role."""

    from motet.core.valkey_gateway.commands import CommandTable
    from motet.core.valkey_gateway.rules import Identity, RuleEngine

    table = CommandTable.recorded()
    engine = RuleEngine()
    seat = Identity(seat_id="bundle_seat_1", tenant_id=TENANT, role="bundle", bundle_id=OWN)

    def allowed(*args: str) -> bool:
        encoded = [a.encode("utf-8") for a in args]
        return engine.decide(seat, encoded, table.lookup(encoded)).allowed

    assert allowed("GET", tenant_manifest_key(TENANT))
    assert allowed("GET", source_intent_key(TENANT, "bundle:get-news"))
    assert allowed("GET", catalog_blob.tenant_blob_key(TENANT))
    # The platform catalog's intents are not a seat's: its bundle sources come in the blob copy.
    assert not allowed("GET", source_intent_key(None, "bundle:get-news"))
    # Another tenant's catalog, and another bundle's artifact, stay closed.
    assert not allowed("GET", tenant_manifest_key("globex"))
    assert not allowed("GET", source_intent_key("globex", "bundle:get-news"))
    assert not allowed("GET", "bundle:get-news:artifact:v1")


# --- the push: deploy tells the tenant's other bundle workers ---


def test_a_named_bundle_is_read_before_the_manifest_lists_it(seat: MemoryRedis) -> None:
    _publish(seat, {"get-news": [_command("get-news.fetch_articles")]})
    # Published (its names in the index, its intent written), the manifest not yet rebuilt.
    from motet.core.bundles.bundle_names import invalidate, names_key

    seat.hset(names_key(TENANT), "late-bundle.run", "late-bundle")
    invalidate()
    seat.set(
        source_intent_key(TENANT, "bundle:late-bundle"),
        json.dumps({"tombstone": False, "descriptors": [_command("late-bundle.run")]}),
    )

    assert tenant_proxies.refresh_tenant_proxies(seat)["bundles"] == ["get-news"]
    summary = tenant_proxies.refresh_tenant_proxies(seat, named=["late-bundle"])

    assert summary["bundles"] == ["get-news", "late-bundle"]
    assert command_type_registry.get("late-bundle.run") is not None


def test_a_source_an_older_version_left_never_shadows_the_bundle_serving_the_name(seat: MemoryRedis) -> None:
    """A split moved plan-mode.write_plan to this worker's own bundle; the app bundle's old source still lists it."""
    from motet.core.bundles.bundle_names import invalidate, names_key

    _publish(seat, {"get-news": [_command("get-news.fetch_articles")]})
    seat.hset(names_key(TENANT), "plan-mode.write_plan", OWN)
    invalidate()
    seat.set(source_intent_key(TENANT, "bundle:plan-mode-app"),
             json.dumps({"tombstone": False, "descriptors": [_command("plan-mode.write_plan")]}))

    summary = tenant_proxies.refresh_tenant_proxies(seat, named=["plan-mode-app"])

    assert summary["bundles"] == ["get-news"] and "plan-mode.write_plan" not in summary["commands"]
    assert command_type_registry.get("plan-mode.write_plan") is None  # no proxy over the worker's own command


def test_a_named_bundle_that_was_withdrawn_loses_its_proxies(seat: MemoryRedis) -> None:
    _publish(seat, {"get-news": [_command("get-news.fetch_articles")]})
    tenant_proxies.refresh_tenant_proxies(seat)
    # A resumed worker: the proxies are in its registries, what it registered is forgotten.
    tenant_proxies.reset_for_tests()

    _publish(seat, {"get-news": None})
    summary = tenant_proxies.refresh_tenant_proxies(seat, named=["get-news"])

    assert summary["removed"] == ["get-news"]
    assert command_type_registry.get("get-news.fetch_articles") is None


def test_naming_the_workers_own_bundle_changes_nothing(seat: MemoryRedis) -> None:
    _publish(seat, {OWN: [_command("plan-mode.write_plan")]})

    summary = tenant_proxies.refresh_tenant_proxies(seat, named=[OWN])

    assert summary["bundles"] == [] and summary["removed"] == []
    assert command_type_registry.get("plan-mode.write_plan") is None


def test_a_sync_refreshes_a_bundle_workers_proxies(seat: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    """Any registry notice may mean another bundle changed: the sync reads the catalog again."""
    from motet.core.bundles import bundle_reload

    monkeypatch.setattr(
        "motet.core.distributed.redis_manager.get_sync_redis_client", lambda *_a, **_k: seat
    )
    monkeypatch.setattr("motet.core.workers.worker_utils.get_worker_id", lambda: "bundle_plan")
    monkeypatch.setattr("motet.core.workers.worker_assignment.get_worker_assignment", lambda: TENANT)
    monkeypatch.setattr(bundle_reload, "_registry_entries", lambda _client: [])
    monkeypatch.setattr(bundle_reload, "_sync_owners", lambda _client: [TENANT])
    bundle_reload.reset_for_tests()
    _publish(seat, {"get-news": [_command("get-news.fetch_articles"), _tool("get-news.search")]})

    outcome = bundle_reload.sync_installs("notice")

    assert outcome["loaded"] == [] and "error" not in outcome
    assert command_type_registry.get("get-news.fetch_articles") is not None
    assert tenant_proxies.proxied_bundles() == ["get-news"]
    # The report names the proxies beside what the worker holds.
    from motet.core.bundles import bundle_registry as registry

    report = registry.get_report(seat, TENANT, "bundle_plan")
    assert report["proxies"] == ["get-news"] and report["bundles"] == {}
    bundle_reload.reset_for_tests()


def test_a_notice_about_another_registry_schedules_nothing(seat: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.bundles import bundle_reload
    from motet.core.workers import worker_assignment
    from motet.core.workers.observers import Event

    monkeypatch.setattr(worker_assignment, "get_worker_assignment", lambda: TENANT)
    scheduled: List[str] = []
    monkeypatch.setattr(bundle_reload, "schedule_sync", lambda reason: scheduled.append(reason))
    observer = bundle_reload.BundleRegistryObserver()

    def notice(owner: str) -> Event:
        return Event.from_dict({"kind": bundle_reload.REGISTRY_CHANGED_EVENT, "source": "bundle_deploy",
                                "data": {"owner": owner, "bundle_id": "get-news", "generation": "3"}})

    assert observer.get_event_filter().matches(notice(TENANT))
    assert not observer.get_event_filter().matches(Event.from_dict({"kind": "command_executed", "source": "x"}))
    observer.on_event(notice("globex"))
    assert scheduled == []
    observer.on_event(notice(TENANT))
    observer.on_event(notice(""))
    assert scheduled == ["notice", "notice"]
    # A worker that serves every tenant hears every registry.
    monkeypatch.setattr(worker_assignment, "get_worker_assignment", lambda: None)
    observer.on_event(notice("globex"))
    assert scheduled == ["notice", "notice", "notice"]


def test_a_bundle_worker_keeps_the_coordinators_composition_pins_to_it() -> None:
    """join and apply run core.gather and core.map (the ``runtime`` component) pinned to the calling worker."""
    from types import SimpleNamespace

    from motet.core.workers.components import component_of
    from motet.core.workers.routing.filters.component import ComponentFilter

    workers = [
        {"worker_id": "seat-plan", "serves": ['bundle:plan-mode'], "implements": ['runtime', 'bundle:plan-mode']},
        {"worker_id": "seat-news", "serves": ['bundle:get-news'], "implements": ['runtime', 'bundle:get-news']},
        {"worker_id": "worker-1", "serves": ['core', 'mcp'], "implements": ['core', 'mcp', 'runtime']},
    ]

    def kept(command_type: str, target: Any) -> List[str]:
        context = SimpleNamespace(component=component_of(command_type), command_type=command_type,
                                  require_specific_worker=bool(target), target_worker_id=target)
        return [w["worker_id"] for w in ComponentFilter().filter_workers(workers, context)]

    for coordinator in ("core.gather", "core.map"):
        # Pinned: every image implements the runtime, a bundle seat's included (the pin picks the one).
        assert "seat-plan" in kept(coordinator, "seat-plan")
        # Not pinned: no worker serves the runtime component.
        assert kept(coordinator, None) == []
    # Core work pinned at a bundle seat finds only a worker whose image implements core.
    assert kept("core.agent_turn", "seat-plan") == ["worker-1"]
    assert kept("core.agent_turn", None) == ["worker-1"]


# --- undeploy retires a hosted bundle's seats ---


def test_undeploy_retires_each_targeted_tenants_seat(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.bundles import deploy
    from motet.core.bundles import deploy_models

    retired: List[Dict[str, Any]] = []

    def _retire(**kwargs: Any) -> Dict[str, Any]:
        if kwargs["tenant_id"] == "globex":
            raise RuntimeError("docker rm failed")
        retired.append(kwargs)
        return {"worker_id": "seat"}

    monkeypatch.setattr("motet.core.distributed.seats.tenant.discard_bundle_seat", _retire)

    outcome = deploy._retire_hosted_bundle_seats(
        "get-news", deploy_models.BundleTargeting(tenant_ids=["Acme", "globex"])
    )

    assert outcome == {"retired": ["acme"], "errors": {"globex": "docker rm failed"}}
    assert retired == [{"tenant_id": "acme", "bundle_id": "get-news", "requested_by": "undeploy"}]
    assert deploy._retire_hosted_bundle_seats("get-news", None) == {"retired": [], "errors": {}}
