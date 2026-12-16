"""
Motet - Bundle Sync Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-04

Description:
    A worker converges on its registries' installs and reports what it
    holds; the deployer bumps a generation, sends a notice and waits for
    the reports. Covered here: a sync loads, re-registers, drops and reports;
    a failed load keeps the previous tree; a seat's sync loads from one
    prefetch of its packages; a standard worker takes tools, mcp and
    skills bundles from their catalogs (no package; a skill's files on
    first read) and fetches only app bundles, which load after the bundles
    whose commands their agents name; a hosted bundle waits for its
    descriptors on a standard worker; a resume reads one key when nothing
    moved; a notice for another registry is ignored and syncs coalesce;
    the deployer's converge reads the reports, times out, and finds a
    worker on the wrong version; the gateway lets a seat write its own
    report row alone.

Dependencies:
    - motet.core.bundles.bundle_reload: sync_installs, _bring_up, schedule_sync
    - motet.core.bundles.deploy: _converge, _notify, _wait_for_reports
    - motet.core.bundles.bundle_registry: generations and reports
    - tests.fixtures.memory_redis, tests.fixtures.bundle_installs

Usage:
    pytest tests/unit/bundles/test_bundle_sync.py -q

Notes:
    - Loads are recorded, not run: ``_load_bundle`` is replaced, and the
      package bytes are a small tar.gz the sync unpacks.
"""

from __future__ import annotations

import gzip
import io
import tarfile
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from motet.core.bundles import bundle_registry as registry
from motet.core.bundles import bundle_reload
from motet.core.bundles import bundle_converge
from motet.core.bundles import registry_views as views
from motet.core.valkey_gateway import rules
from tests.fixtures.bundle_installs import MemoryPackageStore, install_bundle
from tests.fixtures.memory_redis import MemoryRedis

pytestmark = pytest.mark.unit


def _package(name: str, marker: str) -> bytes:
    buffer = io.BytesIO()
    with gzip.GzipFile(fileobj=buffer, mode="wb", mtime=0) as gz, tarfile.open(fileobj=gz, mode="w") as tar:
        for path, text in (("manifest.yaml", f"format_version: '1'\ntype: tools\nnamespace: {name}\nname: {name}\nversion: '{marker}'\n"),
                           ("commands/lookup.py", f"# {marker}\n")):
            data = text.encode()
            info = tarfile.TarInfo(path)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


@pytest.fixture()
def worker(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Dict[str, Any]:
    """A worker of ``acme`` with an empty PLUGIN_ROOT, whose loads are recorded."""
    from motet.core.workers import worker_assignment

    redis = MemoryRedis()
    store = MemoryPackageStore()
    plugin = tmp_path / "plugin"
    plugin.mkdir()
    loads: List[Any] = []
    fail: set = set()

    def _load(bundle_id: str, path: Path, targeting: Any, bundle_version: Any = None, *, mode: str = "declarative",
              owner: Optional[str] = None) -> Dict[str, Any]:
        if bundle_id in fail:
            raise ImportError(f"{bundle_id} has a broken module")
        loads.append((bundle_id, bundle_version, mode, owner))
        return {"commands": [f"{bundle_id}.lookup"], "tools": [], "workflows": [], "agents": [], "skills": []}

    monkeypatch.setattr(bundle_reload, "PLUGIN_ROOT", plugin)
    monkeypatch.setattr(bundle_reload, "_load_bundle", _load)
    monkeypatch.setattr(bundle_reload, "_prune_stale_bundle_registrations", lambda *_a, **_k: None)
    for name in ("_unregister_bundle_commands", "_unregister_bundle_tools", "_unregister_bundle_workflows",
                 "_unregister_bundle_agents", "_unregister_bundle_skills", "_unregister_bundle_model_spec"):
        monkeypatch.setattr(bundle_reload, name, lambda *_a, **_k: None)
    monkeypatch.setattr(registry, "_artifact_store", lambda store_=None: store_ or store)
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", lambda *_a, **_k: redis)
    monkeypatch.setattr("motet.core.workers.worker_utils.get_worker_id", lambda: "core_acme_1")
    monkeypatch.setattr(worker_assignment, "get_worker_assignment", lambda: "acme")
    monkeypatch.delenv("MOTET_WORKER_BUNDLE_ID", raising=False)
    bundle_reload.reset_for_tests()
    yield {"redis": redis, "store": store, "plugin": plugin, "loads": loads, "fail": fail}
    bundle_reload.reset_for_tests()


def _install(worker: Dict[str, Any], name: str, version: str, **kwargs: Any) -> None:
    install_bundle(worker["redis"], name, version, tenants=["acme"], artifact_bytes=_package(name, version),
                   store=worker["store"], **kwargs)


def test_a_sync_loads_the_installs_and_reports_the_generation(worker: Dict[str, Any], monkeypatch) -> None:
    _install(worker, "sales", "v1")
    _install(worker, "crm", "v1")
    registry.bump_generation(worker["redis"], "acme")

    outcome = bundle_reload.sync_installs("startup")

    assert outcome["loaded"] == ["crm", "sales"] and outcome["failed"] == {} and outcome["generations"] == {"acme": "1"}
    # A standard worker loads each bundle declaratively: its code runs on the bundle's own seat.
    assert worker["loads"] == [("crm", "v1", "declarative", "acme"), ("sales", "v1", "declarative", "acme")]
    assert (worker["plugin"] / "sales" / "commands" / "lookup.py").read_text() == "# v1\n"
    assert (worker["plugin"] / "sales" / ".bundle_version").read_text() == "v1"
    report = registry.get_report(worker["redis"], "acme", "core_acme_1")
    assert report["generations"] == {"acme": "1"} and report["generation"] == "1" and report["reason"] == "startup"
    held = report["bundles"]["sales"]
    assert held["load_status"] == "loaded" and held["bundle_version"] == "v1" and held["source"] == "artifact"
    assert held["registered_commands"] == ["sales.lookup"]
    # The state views read the reports of the live workers.
    monkeypatch.setattr(views, "live_workers", lambda: ["core_acme_1", "core_acme_9"])
    state = views.worker_state(worker["redis"], "sales", "acme")
    assert list(state) == ["core_acme_1"] and state["core_acme_1"]["commands"] == ["sales.lookup"]
    assert state["core_acme_1"]["status"] == "loaded" and state["core_acme_1"]["generation"] == "1"
    assert views.fleet_worker_state(worker["redis"], "crm")["core_acme_1"]["bundle_version"] == "v1"

    # Nothing changed: nothing loads again, the report is written again.
    outcome = bundle_reload.sync_installs("notice")
    assert outcome["unchanged"] == ["crm", "sales"] and outcome["loaded"] == [] and len(worker["loads"]) == 2


def test_a_new_version_loads_and_an_uninstall_drops_the_bundle(worker: Dict[str, Any]) -> None:
    _install(worker, "sales", "v1")
    bundle_reload.sync_installs("startup")
    _install(worker, "sales", "v2")
    assert bundle_reload.sync_installs("notice")["loaded"] == ["sales"]
    assert (worker["plugin"] / "sales" / "commands" / "lookup.py").read_text() == "# v2\n"
    assert bundle_reload._held["sales"]["bundle_version"] == "v2"

    registry.remove_install(worker["redis"], "acme", "sales", store=worker["store"])
    outcome = bundle_reload.sync_installs("notice")
    assert outcome["unloaded"] == ["sales"] and bundle_reload._held == {}
    assert not (worker["plugin"] / "sales").exists()
    assert registry.get_report(worker["redis"], "acme", "core_acme_1")["bundles"] == {}
    # A tree a restart left behind for a bundle that is no longer installed goes too.
    (worker["plugin"] / "stale").mkdir()
    (worker["plugin"] / "stale" / ".bundle_version").write_text("v9")
    assert bundle_reload.sync_installs("startup")["unloaded"] == ["stale"]
    assert not (worker["plugin"] / "stale").exists()


def test_a_failed_load_keeps_the_previous_tree_and_is_reported(worker: Dict[str, Any]) -> None:
    _install(worker, "sales", "v1")
    bundle_reload.sync_installs("startup")
    _install(worker, "sales", "v2")
    worker["fail"].add("sales")

    outcome = bundle_reload.sync_installs("notice")

    assert outcome["failed"] == {"sales": "sales has a broken module"} and outcome["loaded"] == []
    assert (worker["plugin"] / "sales" / "commands" / "lookup.py").read_text() == "# v1\n"
    held = registry.get_report(worker["redis"], "acme", "core_acme_1")["bundles"]["sales"]
    assert held["load_status"] == "failed" and held["bundle_version"] == "v2" and "broken module" in held["error"]
    # Fixed: the next sync loads it.
    worker["fail"].clear()
    assert bundle_reload.sync_installs("notice")["loaded"] == ["sales"]
    assert (worker["plugin"] / "sales" / "commands" / "lookup.py").read_text() == "# v2\n"


def test_a_seats_sync_loads_from_one_prefetch_and_fetches_what_it_left_out(worker: Dict[str, Any], monkeypatch) -> None:
    for name in ("crm", "ops", "sales"):
        _install(worker, name, "v1")
    _install(worker, "sales", "v1")
    batches: List[Any] = []
    singles: List[str] = []

    def _prefetch(redis: Any, wanted: Any) -> Dict[Any, bytes]:
        batches.append(list(wanted))
        return {("crm", "v1"): _package("crm", "v1"), ("sales", "v1"): _package("sales", "v1")}

    real_fetch = views.fetch_bytes

    def _single(redis: Any, bundle_id: str, bundle_version: str, owner: Optional[str] = None) -> Optional[bytes]:
        singles.append(bundle_id)
        return real_fetch(redis, bundle_id, bundle_version, owner=owner)

    monkeypatch.setattr(registry, "prefetch_seat_packages", _prefetch)
    monkeypatch.setattr(views, "fetch_bytes", _single)

    assert bundle_reload.sync_installs("claim")["loaded"] == ["crm", "ops", "sales"]
    assert batches == [[("acme", "crm", "v1"), ("acme", "ops", "v1"), ("acme", "sales", "v1")]]
    # Only the package the prefetch left out is fetched on its own.
    assert singles == ["ops"]
    assert (worker["plugin"] / "crm" / "commands" / "lookup.py").read_text() == "# v1\n"

    # A restart with the trees on disk asks for nothing; a single new version is fetched on its own.
    bundle_reload._held.clear()
    assert bundle_reload.sync_installs("startup")["loaded"] == ["crm", "ops", "sales"] and len(batches) == 1
    _install(worker, "ops", "v2")
    assert bundle_reload.sync_installs("notice")["loaded"] == ["ops"]
    assert len(batches) == 1 and singles == ["ops", "ops"]


def _tar(files: Dict[str, str]) -> bytes:
    buffer = io.BytesIO()
    with gzip.GzipFile(fileobj=buffer, mode="wb", mtime=0) as gz, tarfile.open(fileobj=gz, mode="w") as tar:
        for path, text in sorted(files.items()):
            data = text.encode()
            info = tarfile.TarInfo(path)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def _skills_catalog(marker: str) -> Dict[str, Any]:
    return {"type": "skills", "namespace": "kit", "skills": [
        {"id": "kit.report", "name": "report", "description": f"Writes a report ({marker})", "path": "skills/report/",
         "dir": "report"},
        {"id": "kit.nested", "name": "nested", "description": "Not where the loader looks", "path": "skills/a/nested/",
         "dir": "nested"},
    ]}


def _skills_package(marker: str) -> bytes:
    return _tar({"manifest.yaml": f"type: skills\nnamespace: kit\nname: kit\nversion: '{marker}'\n",
                 "skills/report/SKILL.md": f"---\nname: report\ndescription: Writes a report ({marker})\n---\nBody {marker}\n",
                 "skills/report/scripts/run.py": f"# {marker}\n"})


def test_a_standard_worker_takes_tools_mcp_and_skills_bundles_from_their_catalogs(
        worker: Dict[str, Any], monkeypatch) -> None:
    """A claim fetches and loads only the app bundles' packages; the other types register from the catalog."""
    from motet.core.skills.registry import get_skill_registry

    for name in ("app-a", "app-b"):
        install_bundle(worker["redis"], name, "v1", tenants=["acme"], catalog={"type": "app", "namespace": name},
                       artifact_bytes=_package(name, "v1"), store=worker["store"])
    install_bundle(worker["redis"], "sales-tools", "v1", tenants=["acme"], hosted=True,
                   catalog={"namespace": "sales", "hosted_descriptors": [{"name": "sales.lookup", "kind": "command"}]},
                   artifact_bytes=_package("sales-tools", "v1"), store=worker["store"])
    install_bundle(worker["redis"], "weather", "v1", tenants=["acme"], catalog={"type": "mcp", "namespace": "weather"},
                   artifact_bytes=_tar({"manifest.yaml": "type: mcp\n", "server.yaml": "transport: stdio\n"}),
                   store=worker["store"])
    install_bundle(worker["redis"], "kit", "v1", tenants=["acme"], catalog=_skills_catalog("v1"),
                   artifact_bytes=_skills_package("v1"), store=worker["store"])
    batches: List[Any] = []
    singles: List[str] = []
    proxies: List[Any] = []
    real_fetch = views.fetch_bytes

    def _single(redis: Any, bundle_id: str, bundle_version: str, owner: Optional[str] = None) -> Optional[bytes]:
        singles.append(bundle_id)
        return real_fetch(redis, bundle_id, bundle_version, owner=owner)

    def _proxies(bundle_id: str, bundle_version: Any, targeting: Any, owner: Any = None, *, catalog: Any = None) -> Any:
        proxies.append((bundle_id, bundle_version, owner, [d["name"] for d in catalog["hosted_descriptors"]],
                        targeting.tenant_ids))
        return ["sales.lookup"], []

    monkeypatch.setattr(registry, "prefetch_seat_packages", lambda redis, wanted: batches.append(list(wanted)) or {})
    monkeypatch.setattr(views, "fetch_bytes", _single)
    monkeypatch.setattr(bundle_reload, "_register_hosted_proxies", _proxies)
    try:
        outcome = bundle_reload.sync_installs("claim")

        # Tools, mcp and skills bundles load before app bundles.
        assert outcome["loaded"] == ["sales-tools", "weather", "kit", "app-a", "app-b"] and outcome["failed"] == {}
        # Only the app bundles' packages are asked for, and only they load from a tree.
        assert batches == [[("acme", "app-a", "v1"), ("acme", "app-b", "v1")]] and singles == ["app-a", "app-b"]
        assert [load[0] for load in worker["loads"]] == ["app-a", "app-b"]
        assert sorted(p.name for p in worker["plugin"].iterdir()) == ["app-a", "app-b"]
        # A tools bundle's proxies come from the catalog read with the entry.
        assert proxies == [("sales-tools", "v1", "acme", ["sales.lookup"], ["acme"])]
        report = registry.get_report(worker["redis"], "acme", "core_acme_1")["bundles"]
        assert report["sales-tools"]["source"] == "catalog" and report["sales-tools"]["registered_commands"] == ["sales.lookup"]
        assert report["weather"]["load_status"] == "loaded" and report["weather"]["source"] == "catalog"
        assert report["weather"]["registered_commands"] == [] and report["kit"]["registered_skills"] == ["kit.report"]

        # A skill registers from the catalog; its files arrive the first time they are read, once.
        skill = get_skill_registry().get("kit.report")
        assert skill is not None and skill.description == "Writes a report (v1)" and skill.bundle_version == "v1"
        assert get_skill_registry().get("kit.nested") is None and not skill.skill_md_path.exists()
        assert skill.files_ready().read_text().endswith("Body v1\n")
        assert (worker["plugin"] / "kit" / "skills" / "report" / "scripts" / "run.py").read_text() == "# v1\n"
        assert (worker["plugin"] / "kit" / ".bundle_version").read_text() == "v1"
        skill.files_ready()
        assert singles == ["app-a", "app-b", "kit"]
        assert not [p for p in worker["plugin"].iterdir() if p.name.endswith(".fetch")]

        # A new version drops the old files; the new ones come on the next read.
        install_bundle(worker["redis"], "kit", "v2", tenants=["acme"], catalog=_skills_catalog("v2"),
                       artifact_bytes=_skills_package("v2"), store=worker["store"])
        assert bundle_reload.sync_installs("notice")["loaded"] == ["kit"]
        assert not (worker["plugin"] / "kit").exists()
        assert get_skill_registry().get("kit.report").files_ready().read_text().endswith("Body v2\n")
        assert bundle_reload.sync_installs("notice")["unchanged"] == ["app-a", "app-b", "kit", "sales-tools", "weather"]
    finally:
        get_skill_registry().unregister_bundle("kit")


def test_an_app_bundle_loads_after_the_tools_bundle_whose_commands_its_agents_name(
        worker: Dict[str, Any], monkeypatch) -> None:
    """The app bundle sorts first and names the tools bundle in depends_on, as the tools bundle names it back."""
    order: List[str] = []
    registered: set = set()

    def _proxies(bundle_id: str, bundle_version: Any, targeting: Any, owner: Any = None, *, catalog: Any = None) -> Any:
        order.append(bundle_id)
        registered.add("cms.inject_prompt")
        return ["cms.inject_prompt"], []

    def _load(bundle_id: str, path: Path, targeting: Any, bundle_version: Any = None, *, mode: str = "declarative",
              owner: Optional[str] = None) -> Dict[str, Any]:
        # An agent's turn hook naming a command no loaded bundle registered is refused at load.
        if "cms.inject_prompt" not in registered:
            raise ValueError("Unknown turn hook command(s): cms.inject_prompt")
        order.append(bundle_id)
        return {"commands": [], "tools": [], "workflows": [], "agents": ["cms.editor"], "skills": []}

    install_bundle(worker["redis"], "cms", "v1", tenants=["acme"],
                   catalog={"type": "app", "namespace": "cms", "depends_on": ["cms-tools"]},
                   artifact_bytes=_package("cms", "v1"), store=worker["store"])
    install_bundle(worker["redis"], "cms-tools", "v1", tenants=["acme"], hosted=True,
                   catalog={"namespace": "cms", "depends_on": ["cms"],
                            "hosted_descriptors": [{"name": "cms.inject_prompt", "kind": "command"}]},
                   artifact_bytes=_package("cms-tools", "v1"), store=worker["store"])
    monkeypatch.setattr(bundle_reload, "_register_hosted_proxies", _proxies)
    monkeypatch.setattr(bundle_reload, "_load_bundle", _load)

    outcome = bundle_reload.sync_installs("claim")

    assert outcome["failed"] == {} and outcome["loaded"] == ["cms-tools", "cms"] and order == ["cms-tools", "cms"]


def test_a_tools_bundle_without_descriptors_fails_its_catalog_load(worker: Dict[str, Any]) -> None:
    install_bundle(worker["redis"], "sales-tools", "v1", tenants=["acme"], hosted=True, catalog={"namespace": "sales"},
                   artifact_bytes=_package("sales-tools", "v1"), store=worker["store"])

    outcome = bundle_reload.sync_installs("claim")

    assert "no descriptors" in outcome["failed"]["sales-tools"] and worker["loads"] == []
    held = registry.get_report(worker["redis"], "acme", "core_acme_1")["bundles"]["sales-tools"]
    assert held["load_status"] == "failed"


def test_a_failed_load_is_tried_again_by_the_poll_and_a_resume_without_a_generation_move(
        worker: Dict[str, Any], monkeypatch) -> None:
    """A seat that woke while the API was restarting must not stay up with its bundle unloaded."""
    _install(worker, "sales", "v1")
    worker["fail"].add("sales")
    assert bundle_reload.sync_installs("startup")["failed"] == {"sales": "sales has a broken module"}
    worker["fail"].clear()

    # A resume with no generation move still runs the full sync while a load is failed.
    outcome = bundle_reload.sync_installs("resume", only_if_changed=True)
    assert outcome["loaded"] == ["sales"] and bundle_reload._held["sales"]["load_status"] == "loaded"

    # The poll schedules a sync for a failed load even when no generation moved.
    worker["fail"].add("sales")
    _install(worker, "sales", "v2")
    bundle_reload.sync_installs("notice")
    worker["fail"].clear()
    scheduled: List[str] = []
    monkeypatch.setattr(bundle_reload, "schedule_sync", lambda reason: scheduled.append(reason) or True)
    ticks = iter([None, StopIteration])

    def _sleep(_seconds: float) -> None:
        if next(ticks) is StopIteration:
            raise StopIteration

    monkeypatch.setattr(bundle_reload, "worker_sleep", _sleep)
    with pytest.raises((StopIteration, RuntimeError)):
        bundle_reload._poll_forever(0)
    assert scheduled == ["poll"]


def test_a_resume_reads_one_key_per_registry_when_nothing_moved(worker: Dict[str, Any], monkeypatch) -> None:
    _install(worker, "sales", "v1")
    bundle_reload.sync_installs("startup")
    woke: List[str] = []
    monkeypatch.setattr(bundle_reload, "_run_wake_hooks", lambda: woke.append("wake"))
    reads: List[str] = []
    original = worker["redis"].get
    worker["redis"].get = lambda key: reads.append(key) or original(key)  # type: ignore[method-assign]

    outcome = bundle_reload.sync_installs("resume", only_if_changed=True)

    assert outcome["unchanged"] == ["sales"] and reads == ["acme:bundle_registry:gen"] and woke == ["wake"]
    # The generation moved: the full sync runs.
    registry.bump_generation(worker["redis"], "acme")
    _install(worker, "sales", "v2")
    outcome = bundle_reload.sync_installs("resume", only_if_changed=True)
    assert outcome["loaded"] == ["sales"] and woke == ["wake", "wake"]
    worker["redis"].get = original  # type: ignore[method-assign]


def test_a_blank_seat_skips_its_sync_and_reads_no_registry(worker: Dict[str, Any], monkeypatch) -> None:
    """A blank golden's resume is on the wake's path; its claim syncs for the tenant it then serves."""
    from motet.core.workers import worker_assignment

    monkeypatch.setattr(worker_assignment, "get_worker_assignment", lambda: "unassigned")
    assert worker_assignment.is_blank_pool_worker()
    reads: List[str] = []
    original = worker["redis"].get
    worker["redis"].get = lambda key: reads.append(key) or original(key)  # type: ignore[method-assign]
    outcome = bundle_reload.sync_installs("resume", only_if_changed=True)
    assert outcome["skipped"] == "blank seat" and reads == [] and worker["loads"] == []
    # A tree a restart left behind is still dropped: that sync runs.
    tree = worker["plugin"] / "stale"
    tree.mkdir()
    (tree / ".bundle_version").write_text("v0")
    outcome = bundle_reload.sync_installs("resume", only_if_changed=True)
    assert "skipped" not in outcome and outcome["unloaded"] == ["stale"]
    worker["redis"].get = original  # type: ignore[method-assign]


def test_syncs_coalesce_and_a_notice_during_one_runs_another(monkeypatch) -> None:
    ran: List[str] = []
    started: List[bool] = []

    def _sync(reason: str) -> Dict[str, Any]:
        ran.append(reason)
        if len(ran) == 1:
            # A notice arrives while the first sync runs.
            started.append(bundle_reload.schedule_sync("notice"))
        return {}

    class _Now:
        """Runs the sync thread's target in place."""

        def __init__(self, target, args=(), kwargs=None, daemon=False) -> None:
            self.target, self.args = target, args

        def start(self) -> None:
            self.target(*self.args)

    monkeypatch.setattr(bundle_reload, "sync_installs", _sync)
    monkeypatch.setattr(bundle_reload, "WorkerThread", _Now)
    bundle_reload.reset_for_tests()
    assert bundle_reload.schedule_sync("startup") is True
    assert ran == ["startup", "notice"] and started == [False]
    # Settled: the next request starts a thread again.
    assert bundle_reload.schedule_sync("poll") is True and ran[-1] == "poll"
    bundle_reload.reset_for_tests()


def test_a_snapshot_quiesce_pauses_the_poll_until_the_wakes_sync(worker: Dict[str, Any], monkeypatch) -> None:
    from motet.core.distributed import snapshot_state

    reads: List[str] = []
    original = worker["redis"].get
    worker["redis"].get = lambda key: reads.append(key) or original(key)  # type: ignore[method-assign]
    ticks = iter([None, None, StopIteration])

    def _sleep(_seconds: float) -> None:
        tick = next(ticks)
        if tick is StopIteration:
            raise StopIteration

    monkeypatch.setattr(bundle_reload, "worker_sleep", _sleep)
    assert "bundle_sync_poll" in snapshot_state.registered()
    bundle_reload._pause_for_snapshot()
    with pytest.raises((StopIteration, RuntimeError)):
        bundle_reload._poll_forever(0)
    assert reads == []  # two ticks while paused: nothing read
    # The wake's sync clears the pause; the next tick reads the generation.
    bundle_reload.sync_installs("resume")
    reads.clear()
    ticks = iter([None, StopIteration])
    with pytest.raises((StopIteration, RuntimeError)):
        bundle_reload._poll_forever(0)
    assert reads == ["acme:bundle_registry:gen"]
    worker["redis"].get = original  # type: ignore[method-assign]


def _reporting(redis: MemoryRedis, worker_id: str, owner: str, generation: str, bundles: Dict[str, Any]) -> None:
    registry.write_report(redis, owner, worker_id, {"worker_id": worker_id, "owner": owner,
                                                    "generations": {owner: generation}, "bundles": bundles})


def test_converge_reads_the_reports_the_notice_brought(monkeypatch) -> None:
    from motet.core.distributed import worker_tenancy

    redis = MemoryRedis()
    monkeypatch.setattr(worker_tenancy, "product_tenants", lambda ids: {i: ("acme" if i.startswith("a") else None) for i in ids})
    monkeypatch.setattr("motet.core.workers.concurrency_primitives.worker_sleep", lambda s: None)
    published: List[Dict[str, Any]] = []
    monkeypatch.setattr("motet.core.workers.events.safe_publish", lambda event: published.append(event))
    # a1 reports the version, a2 an older one, a3 a failed load, p1 (a fleet worker) an older one, a4 never reports.
    _reporting(redis, "a1", "acme", "1", {"sales": {"bundle_version": "v2", "load_status": "loaded", "registered_commands": ["sales.lookup"]}})
    _reporting(redis, "a2", "acme", "1", {"sales": {"bundle_version": "v1", "load_status": "loaded"}})
    _reporting(redis, "a3", "acme", "1", {"sales": {"bundle_version": "v2", "load_status": "failed", "error": "boom"}})
    _reporting(redis, "p1", "platform", "1", {"sales": {"bundle_version": "v1", "load_status": "loaded"}})
    _reporting(redis, "a4", "acme", "0", {})

    outcome = bundle_converge._converge(redis, bundle_id="sales", owners=["acme", "platform"],
                                   expect={w: "v2" for w in ("a1", "a2", "a3", "p1", "a4")}, reason="publish",
                                   timeout=0.05)

    assert outcome["generations"] == {"acme": "1", "platform": "1"}
    assert (outcome["acked"], outcome["failed"], outcome["pending"]) == (["a1"], ["a2", "a3", "p1"], ["a4"])
    assert outcome["results"] == [{"bundle_version": "v2", "load_status": "loaded", "registered_commands": ["sales.lookup"], "worker_id": "a1"}]
    # One notice per owner, the platform's on the platform channel (no tenant).
    assert [(e["kind"], e["data"]["owner"], e["data"]["tenant_id"], e["data"]["generation"]) for e in published] == [
        ("bundle_registry_changed", "acme", "acme", "1"), ("bundle_registry_changed", "platform", None, "1")]
    # Expecting a bundle gone: a worker that still holds it failed.
    _reporting(redis, "a1", "acme", "2", {})
    _reporting(redis, "a2", "acme", "2", {"sales": {"bundle_version": "v1", "load_status": "loaded"}})
    outcome = bundle_converge._converge(redis, bundle_id="sales", owners=["acme"], expect={"a1": None, "a2": None},
                                   reason="undeploy", timeout=0.05)
    assert (outcome["acked"], outcome["failed"]) == (["a1"], ["a2"])
    # No owner: nothing is sent and nothing waited for.
    assert bundle_converge._converge(redis, bundle_id="sales", owners=[], expect={"a1": "v2"}, reason="x")["acked"] == []
    assert len(published) == 3


def test_the_notice_goes_out_again_while_a_worker_is_still_expected(monkeypatch) -> None:
    """A seat that subscribed after the first notice (it was waking) hears one of the later ones."""
    from motet.core.distributed import worker_tenancy

    redis = MemoryRedis()
    monkeypatch.setattr(worker_tenancy, "product_tenants", lambda ids: {i: "acme" for i in ids})
    published: List[Dict[str, Any]] = []
    monkeypatch.setattr("motet.core.workers.events.safe_publish", lambda event: published.append(event))
    clock = {"now": 100.0}
    monkeypatch.setattr(bundle_converge.time, "monotonic", lambda: clock["now"])

    def _sleep(_seconds: float) -> None:
        clock["now"] += 2.0
        # The seat reports once the notice has gone out a second time.
        if len(published) >= 2:
            _reporting(redis, "a1", "acme", "1", {"sales": {"bundle_version": "v2", "load_status": "loaded"}})

    monkeypatch.setattr("motet.core.workers.concurrency_primitives.worker_sleep", _sleep)
    outcome = bundle_converge._converge(redis, bundle_id="sales", owners=["acme"], expect={"a1": "v2"}, reason="publish",
                                   timeout=30.0)
    assert outcome["acked"] == ["a1"] and outcome["pending"] == []
    assert [e["data"]["reason"] for e in published] == ["publish", "publish"]
    assert {e["data"]["generation"] for e in published} == {"1"}


def test_the_gateway_lets_a_seat_write_its_own_report_row_alone() -> None:
    engine = rules.RuleEngine()
    seat = rules.Identity(seat_id="core_w1", tenant_id="acme", role="worker")
    own = engine.matching_rule(seat, "acme:bundle_registry:loaded:core_w1")
    assert (own.pattern, own.access) == ("{T}:bundle_registry:loaded:{S}", rules.READ_WRITE)
    assert engine.matching_rule(seat, "acme:bundle_registry:loaded:core_w2").access == rules.READ_ONLY
    assert engine.matching_rule(seat, "acme:bundle_registry:gen").access == rules.READ_ONLY
    assert engine.matching_rule(seat, "globex:bundle_registry:loaded:core_w1") is None
    bundle_seat = rules.Identity(seat_id="bundle_sales", tenant_id="acme", role="bundle", bundle_id="sales")
    assert engine.matching_rule(bundle_seat, "acme:bundle_registry:loaded:bundle_sales").access == rules.READ_WRITE
    assert engine.matching_rule(bundle_seat, "acme:bundle_registry:loaded:core_w1").access == rules.DENY
    assert engine.matching_rule(bundle_seat, "acme:bundle_registry:gen").access == rules.READ_ONLY
