"""
Motet - Installed hosted bundles rebuilt on the release's runtimes (unit)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-20

Description:
    The operator's rebuild takes each installed hosted version's stored
    package through publish's steps and keeps every install on the result.
    A version is rebuilt once however many organizations run it and its
    catalog is written into each registry that holds it; two publishers'
    bundles of one name are rebuilt apart; a package that names a runtime
    the release does not run needs its publisher unless the runtime is
    mapped, and a mapped package is published as a new version with every
    install moved to it and what the install chose kept; a version whose
    lint or build fails keeps its records and installs; a version already
    on the release's key is skipped; a dry run writes nothing; the filters
    narrow the versions; and the command line reports and exits 0, 1 or 2.
    Each result says what the version's catalog recorded before the rebuild
    (None when it named no runtime) apart from what it was rebuilt on.
    The base check marks a version on a runtime the release does not run.

Dependencies:
    - motet.core.bundles.rebuild, base_check
    - tests.fixtures.bundle_installs.MemoryPackageStore / memory_redis: the registries and the package store
    - the image build, lint, packages disk and propagate steps are faked
    - the Docker test runs publish's real catalog, lint, build, audit and
      describe steps on the hosted demo fixtures

Usage:
    pytest tests/unit/bundles/test_bundle_rebuild.py -q
    # The real builds (Docker, a registry to push to, the release's bases beside the bundle-base ref):
    MOTET_TEST_BUNDLE_BASE_IMAGE=local/bundle-base:dev MOTET_TEST_BUILD_REGISTRY=localhost:5599 \\
        pytest tests/unit/bundles/test_bundle_rebuild.py -q -k docker
"""

from __future__ import annotations

import copy
import json
import os
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from motet.core.bundles import base_check, rebuild
from motet.core.bundles import bundle_registry as registry
from motet.core.bundles.bundle_artifact import _artifact_to_bundle_files, _package_artifact
from motet.core.bundles.hosting import HOSTED_DESCRIPTORS_KEY
from motet.core.distributed.tenant_keys import product_key
from tests.fixtures.bundle_installs import MemoryPackageStore
from tests.fixtures.memory_redis import MemoryRedis

pytestmark = pytest.mark.unit

OLD_IMAGE = "registry.local/motet-bundle-worker-python3.11@sha256:" + "a" * 64
NEW_IMAGE = "registry.local/motet-bundle-worker-python3.14@sha256:" + "b" * 64
NODE_IMAGE = "registry.local/motet-bundle-worker-demo-ts@sha256:" + "c" * 64
CURRENT_KEY = "key-of-this-release"


def _files(name: str, exec_yaml: Optional[str] = None) -> Dict[str, bytes]:
    files = {"manifest.yaml": f"name: {name}\nversion: 1.0.0\ntype: tools\n".encode(),
             "commands/hello.py": b"# hi\n"}
    if exec_yaml is not None:
        files["config/exec.yaml"] = exec_yaml.encode()
    return files


def _old_catalog(name: str, runtime: str = "python3.11", image: str = OLD_IMAGE) -> Dict[str, Any]:
    return {"type": "tools", "namespace": name, "depends_on_versions": {"crm": "v7"},
            "exec": {"runtime": runtime, "worker_image_ref": image, "worker_content_key": "key-of-the-old-release",
                     "worker_build": {"runtime": runtime, "base_image": "registry.local/bundle-base:old"}},
            HOSTED_DESCRIPTORS_KEY: [{"kind": "command", "name": f"{name}.hello"}]}


class Stack:
    """A fake Valkey with its registries and package store, and the rebuild's steps faked and recorded."""

    def __init__(self) -> None:
        self.redis = MemoryRedis()
        self.store = MemoryPackageStore()
        self.built: List[Dict[str, Any]] = []
        self.linted: List[str] = []
        self.disks: List[str] = []
        self.propagated: List[tuple] = []
        self.fail_build: Dict[str, Exception] = {}
        self.fail_lint: Dict[str, Exception] = {}
        self.running: Dict[str, List[str]] = {}

    def publish(self, publisher: str, name: str, version: str, files: Dict[str, bytes], catalog: Dict[str, Any],
                owners: List[str], *, available_to: Optional[List[str]] = None, shared: bool = False,
                targeting: Optional[Dict[str, Any]] = None, seats: Optional[Dict[str, Any]] = None) -> None:
        registry.publish_package(self.redis, owner=publisher, name=name, bundle_version=version,
                                 artifact_bytes=_package_artifact(files), manifest_version="1.0.0", catalog=catalog,
                                 source_fingerprint=f"git:{name}", available_to=available_to, store=self.store)
        self.redis.sadd(product_key("tenant:index"), *[o for o in owners if o != "platform"])
        for owner in owners:
            registry.install_package(self.redis, tenant_id=owner, publisher=publisher, name=name,
                                     bundle_version=version, targeting=targeting, follow="latest" if shared else None,
                                     shared=shared and owner == "platform", seats=seats, store=self.store)

    def fetch(self, redis_client: Any, owner: str, name: str, version: str) -> Optional[bytes]:
        return registry.fetch_package_bytes(redis_client, owner, name, version, store=self.store)

    def source_catalog(self, bundle_id: str, files: Dict[str, bytes], publisher: str) -> Dict[str, Any]:
        runtime = rebuild.named_runtime(files) or "python3.14"
        return {"bundle_id": bundle_id, "type": "tools", "namespace": bundle_id, "exec": {"runtime": runtime}}

    def lint(self, bundle_id: str, files: Dict[str, bytes], publisher: str = "") -> None:
        self.linted.append(bundle_id)
        if bundle_id in self.fail_lint:
            raise self.fail_lint[bundle_id]

    def build(self, redis_client: Any, publisher: str, bundle_id: str, bundle_version: str, catalog: Dict[str, Any],
              artifact_bytes: bytes, *, dry_run: bool) -> Dict[str, Any]:
        self.built.append({"publisher": publisher, "bundle": bundle_id, "version": bundle_version,
                           "dry_run": dry_run, "files": _artifact_to_bundle_files(artifact_bytes)})
        if bundle_id in self.fail_build:
            raise self.fail_build[bundle_id]
        runtime = catalog["exec"]["runtime"]
        image = NODE_IMAGE if runtime.startswith("node") else NEW_IMAGE
        return {**catalog, "commands": [f"{bundle_id}.hello"], "tools": [],
                "exec": {"runtime": runtime, "worker_image_ref": image, "worker_content_key": CURRENT_KEY,
                         "worker_build": {"runtime": runtime, "sdk": {"version": "0.7.0"}}},
                HOSTED_DESCRIPTORS_KEY: [{"kind": "command", "name": f"{bundle_id}.hello"}],
                "bundle_process": {"sdk": {"version": "0.7.0"}}}

    def steps(self) -> rebuild.Steps:
        return rebuild.Steps(
            fetch=self.fetch, source_catalog=self.source_catalog, lint=self.lint, build=self.build,
            current_key=lambda bundle_id, files, exec_meta: CURRENT_KEY, pin_reachable=lambda ref: True,
            export_disk=lambda bundle_id, exec_meta: self.disks.append(exec_meta["worker_image_ref"]) or None,
            propagate=lambda redis_client, bundle_id, owners: self.propagated.append((bundle_id, sorted(owners))) or {},
            running_seats=lambda bundle_id, owners: [o for o in owners if o in self.running.get(bundle_id, [])],
        )

    def run(self, **options: Any) -> Dict[str, Any]:
        return rebuild.rebuild_installed_bundles(self.redis, steps=self.steps(), store=self.store, **options)

    def catalog(self, owner: str, name: str, version: str) -> Dict[str, Any]:
        record = registry.get_package(self.redis, owner, name, version)
        assert record is not None, (owner, name, version)
        return dict(record.catalog)


@pytest.fixture
def stack() -> Stack:
    return Stack()


def _names(entries: List[Dict[str, Any]]) -> List[tuple]:
    return [(e["publisher"], e["name"]) for e in entries]


def test_a_version_is_rebuilt_once_and_every_registry_that_holds_it_gets_the_new_pin(stack: Stack) -> None:
    """No exec.yaml: the package names no runtime, so it rebuilds on the default one under its own version."""
    stack.publish("platform", "sales", "v1", _files("sales"), _old_catalog("sales"), ["acme", "globex"])
    stack.running["sales"] = ["globex"]

    report = stack.run()

    assert report["checked"] == 1 and report["failed"] == [] and report["skipped"] == []
    assert len(stack.built) == 1 and stack.built[0]["publisher"] == "platform" and stack.built[0]["version"] == "v1"
    done = report["rebuilt"][0]
    assert sorted(done["owners"]) == ["acme", "globex"] and done["package_changed"] is False
    assert (done["from_runtime"], done["runtime"]) == ("python3.11", "python3.14")
    assert (done["from_image"], done["image_ref"]) == (OLD_IMAGE, NEW_IMAGE)
    assert done["running_seats"] == ["globex"]  # they keep the old image's packages until their next start
    for owner in ("platform", "acme", "globex"):
        catalog = stack.catalog(owner, "sales", "v1")
        assert catalog["exec"]["worker_image_ref"] == NEW_IMAGE and catalog["exec"]["runtime"] == "python3.14"
        assert catalog["depends_on_versions"] == {"crm": "v7"}  # what its publish recorded stays
        assert catalog[rebuild.REBUILT_KEY]["from_image"] == OLD_IMAGE
        assert catalog[rebuild.REBUILT_KEY]["package_changed"] is False
        assert "bundle_id" not in catalog
    for owner in ("acme", "globex"):
        assert registry.get_install(stack.redis, owner, "sales").bundle_version == "v1"
    assert stack.disks == [NEW_IMAGE] and stack.propagated == [("sales", ["acme", "globex"])]


def test_the_from_runtime_is_what_the_catalog_recorded_never_the_default(stack: Stack) -> None:
    """dev-ovh 2026-11-10: a version that recorded no runtime was reported as ``python3.14 -> python3.14``."""
    unnamed = _old_catalog("sales")
    del unnamed["exec"]["runtime"]  # ran on the default; its image was built for python3.11
    stack.publish("platform", "sales", "v1", _files("sales"), unnamed, ["acme"])
    bare = _old_catalog("crm")
    del bare["exec"]["runtime"]
    del bare["exec"]["worker_build"]
    stack.publish("platform", "crm", "v1", _files("crm"), bare, ["acme"])
    stack.publish("platform", "billing", "v1", _files("billing", "runtime: python3.14\n"),
                  _old_catalog("billing", runtime="python3.14"), ["acme"])

    report = stack.run()

    assert report["failed"] == []
    done = {e["name"]: e for e in report["rebuilt"]}
    assert (done["sales"]["from_runtime"], done["sales"]["from_built_runtime"], done["sales"]["runtime"]) == (
        None, "python3.11", "python3.14")
    assert (done["crm"]["from_runtime"], done["crm"]["from_built_runtime"], done["crm"]["runtime"]) == (
        None, None, "python3.14")
    assert (done["billing"]["from_runtime"], done["billing"]["runtime"]) == ("python3.14", "python3.14")
    # The JSON line keeps null for "none recorded"; the version's own record says the same.
    line = json.loads(json.dumps(report, default=str))
    assert [e["from_runtime"] for e in line["rebuilt"] if e["name"] == "crm"] == [None]
    assert stack.catalog("platform", "sales", "v1")[rebuild.REBUILT_KEY]["from_runtime"] is None
    assert stack.catalog("platform", "sales", "v1")[rebuild.REBUILT_KEY]["runtime"] == "python3.14"


def test_a_failed_version_still_says_what_it_recorded(stack: Stack) -> None:
    unnamed = _old_catalog("sales")
    del unnamed["exec"]["runtime"]
    stack.publish("platform", "sales", "v1", _files("sales"), unnamed, ["acme"])
    stack.fail_build["sales"] = RuntimeError("no base")

    (failed,) = stack.run()["failed"]

    assert failed["from_runtime"] is None and failed["from_built_runtime"] == "python3.11"


def test_two_publishers_of_one_name_are_rebuilt_apart_each_as_its_publisher(stack: Stack) -> None:
    stack.publish("acme", "evt-watch", "va", _files("evt-watch"), _old_catalog("evt-watch"), ["acme"],
                  available_to=["acme"])
    stack.publish("examples", "evt-watch", "ve", _files("evt-watch"), _old_catalog("evt-watch"), ["examples"],
                  available_to=["examples"])

    report = stack.run()

    assert _names(report["rebuilt"]) == [("acme", "evt-watch"), ("examples", "evt-watch")]
    assert [(b["publisher"], b["version"]) for b in stack.built] == [("acme", "va"), ("examples", "ve")]
    assert stack.catalog("acme", "evt-watch", "va")["exec"]["worker_image_ref"] == NEW_IMAGE
    assert stack.catalog("examples", "evt-watch", "ve")["exec"]["worker_image_ref"] == NEW_IMAGE
    assert registry.get_install(stack.redis, "acme", "evt-watch").publisher == "acme"
    assert registry.get_install(stack.redis, "examples", "evt-watch").publisher == "examples"


def test_a_runtime_the_release_does_not_run_needs_its_publisher_and_is_left_as_it_is(stack: Stack) -> None:
    files = _files("demo-ts", "runtime: node24\nworker_lockfile_path: package-lock.json\n")
    stack.publish("platform", "demo-ts", "v1", files, _old_catalog("demo-ts", "node24", NODE_IMAGE), ["acme"])

    report = stack.run()

    assert report["rebuilt"] == [] and stack.built == [] and stack.linted == []
    failed = report["failed"][0]
    assert failed["error"] == "RebuildRefused: needs its publisher: names node24" and failed["needs_publisher"] is True
    assert failed["owners"] == ["acme"] and failed["publisher"] == "platform" and "partly_written" not in failed
    assert stack.catalog("acme", "demo-ts", "v1")["exec"]["runtime"] == "node24"
    assert registry.get_install(stack.redis, "acme", "demo-ts").bundle_version == "v1"
    assert stack.propagated == []


def test_a_mapped_runtime_rewrites_the_package_and_moves_every_install_to_the_new_version(stack: Stack) -> None:
    exec_yaml = "# the runtime\nruntime: node24  # was current\nworker_lockfile_path: package-lock.json\n"
    stack.publish("platform", "demo-ts", "v1", _files("demo-ts", exec_yaml), _old_catalog("demo-ts", "node24", NODE_IMAGE),
                  ["platform", "acme", "globex"], shared=True, targeting={"project_ids": ["staging"]},
                  seats={"size_class": "m"})

    report = stack.run(runtime_map=rebuild.parse_runtime_map(["node24=node26"]))

    assert report["failed"] == [] and report["runtime_map"] == {"node24": "node26"}
    done = report["rebuilt"][0]
    new_version = done["new_version"]
    assert done["package_changed"] is True and new_version != "v1" and done["runtime_map"] == {"node24": "node26"}
    assert "the stored package was changed" in done["note"] and "node24 -> node26" in done["note"]
    assert sorted(done["moved"]) == ["acme", "globex", "platform"] and done["left"] == []
    # Only the runtime line changed; the build saw the changed package under its new version.
    built = stack.built[0]
    assert built["version"] == new_version
    assert built["files"]["config/exec.yaml"] == exec_yaml.replace("node24", "node26").encode()
    assert built["files"]["commands/hello.py"] == b"# hi\n"
    record = registry.get_package(stack.redis, "platform", "demo-ts", new_version)
    assert record is not None and record.manifest_version == "1.0.0" and record.source_fingerprint == "git:demo-ts"
    assert record.published_by == rebuild.REBUILT_BY and record.available_to == []
    assert record.catalog[rebuild.REBUILT_KEY]["package_changed"] is True
    assert record.catalog[rebuild.REBUILT_KEY]["from_version"] == "v1"
    assert record.catalog["exec"]["runtime"] == "node26"
    stored = _artifact_to_bundle_files(stack.fetch(stack.redis, "globex", "demo-ts", new_version) or b"")
    assert b"runtime: node26" in stored["config/exec.yaml"]
    for owner in ("platform", "acme", "globex"):
        install = registry.get_install(stack.redis, owner, "demo-ts")
        assert install.bundle_version == new_version and install.publisher == "platform"
        assert install.targeting == {"project_ids": ["staging"]} and install.follow == "latest"
        assert install.seats == {"size_class": "m"} and install.installed_by == rebuild.REBUILT_BY
        assert install.shared is (owner == "platform")
    assert stack.propagated == [("demo-ts", ["acme", "globex", "platform"])]


def test_a_tenants_private_mapped_package_stays_private(stack: Stack) -> None:
    stack.publish("acme", "mine", "v1", _files("mine", "runtime: python3.11\n"), _old_catalog("mine"), ["acme"],
                  available_to=["acme"])

    report = stack.run(runtime_map={"python3.11": "python3.14"})

    new_version = report["rebuilt"][0]["new_version"]
    assert registry.get_package(stack.redis, "acme", "mine", new_version).available_to == ["acme"]


def test_an_install_that_changed_meanwhile_keeps_what_it_has(stack: Stack) -> None:
    files = _files("demo-ts", "runtime: node24\n")
    stack.publish("platform", "demo-ts", "v1", files, _old_catalog("demo-ts", "node24", NODE_IMAGE), ["acme", "globex"])
    steps = stack.steps()
    build = steps.build

    def build_then_upgrade(*args: Any, **kwargs: Any) -> Dict[str, Any]:
        pinned = build(*args, **kwargs)
        stack.publish("platform", "demo-ts", "v2", _files("demo-ts", "runtime: node26\n"),
                      _old_catalog("demo-ts", "node26", NODE_IMAGE), ["globex"])
        return pinned

    steps.build = build_then_upgrade
    report = rebuild.rebuild_installed_bundles(stack.redis, steps=steps, store=stack.store,
                                               runtime_map={"node24": "node26"})

    done = report["rebuilt"][0]
    assert done["moved"] == ["acme"] and done["left"] == ["globex"]
    assert registry.get_install(stack.redis, "globex", "demo-ts").bundle_version == "v2"
    assert registry.get_install(stack.redis, "acme", "demo-ts").bundle_version == done["new_version"]


def test_a_failed_build_or_lint_is_reported_and_its_records_and_installs_stay(stack: Stack) -> None:
    from motet.core.bundles.deploy_models import BundleDeployError

    stack.publish("platform", "sales", "v1", _files("sales"), _old_catalog("sales"), ["acme", "globex"])
    stack.publish("platform", "cms", "v1", _files("cms"), _old_catalog("cms"), ["acme"])
    stack.publish("platform", "ok", "v1", _files("ok"), _old_catalog("ok"), ["acme"])
    stack.fail_build["sales"] = BundleDeployError(
        "Bundle describe failed: describe failed (exit 3)",
        details={"stderr_tail": "Traceback\nModuleNotFoundError: No module named 'httpx'\n"})
    stack.fail_lint["cms"] = BundleDeployError(
        "Bundle lint failed", details={"lint_errors": [{"file": "commands/x.py", "message": "imports motet"}]})

    report = stack.run()

    assert _names(report["rebuilt"]) == [("platform", "ok")]
    failed = {f["name"]: f for f in report["failed"]}
    assert failed["sales"]["stage"] == "build" and "describe failed" in failed["sales"]["error"]
    assert "No module named 'httpx'" in failed["sales"]["stderr_tail"]
    assert sorted(failed["sales"]["owners"]) == ["acme", "globex"] and "partly_written" not in failed["sales"]
    assert failed["cms"]["stage"] == "lint"
    assert failed["cms"]["error"] == "BundleDeployError: Bundle lint failed (commands/x.py: imports motet)"
    for owner in ("platform", "acme", "globex"):
        assert stack.catalog(owner, "sales", "v1") == _old_catalog("sales")
    assert registry.get_install(stack.redis, "acme", "sales").bundle_version == "v1"
    assert stack.propagated == [("ok", ["acme"])] and stack.disks == [NEW_IMAGE]


def test_a_second_run_skips_what_the_first_rebuilt(stack: Stack) -> None:
    stack.publish("platform", "sales", "v1", _files("sales"), _old_catalog("sales"), ["acme"])
    stack.publish("platform", "demo-ts", "v1", _files("demo-ts", "runtime: node24\n"),
                  _old_catalog("demo-ts", "node24", NODE_IMAGE), ["acme"])
    options = {"runtime_map": {"node24": "node26"}}
    first = stack.run(**options)
    assert len(first["rebuilt"]) == 2 and len(stack.built) == 2
    before = {name: stack.catalog("acme", name, registry.get_install(stack.redis, "acme", name).bundle_version)
              for name in ("sales", "demo-ts")}

    second = stack.run(**options)

    assert second["rebuilt"] == [] and second["failed"] == [] and len(stack.built) == 2
    assert _names(second["skipped"]) == [("platform", "demo-ts"), ("platform", "sales")]
    assert all(s["reason"] == "already built for this release's base and SDK" for s in second["skipped"])
    assert before == {name: stack.catalog("acme", name, registry.get_install(stack.redis, "acme", name).bundle_version)
                      for name in ("sales", "demo-ts")}
    assert len(stack.propagated) == 2  # nothing propagated again
    # Each skipped version's packages disk is asked for again: a second run makes an export the first could not.
    assert stack.disks == [NODE_IMAGE, NEW_IMAGE, NODE_IMAGE, NEW_IMAGE]


def test_a_pin_that_is_not_reachable_or_a_key_that_cannot_be_told_is_rebuilt(stack: Stack) -> None:
    stack.publish("platform", "sales", "v1", _files("sales"), _old_catalog("sales"), ["acme"])
    stack.run()
    steps = stack.steps()
    steps.pin_reachable = lambda ref: False
    assert len(rebuild.rebuild_installed_bundles(stack.redis, steps=steps, store=stack.store)["rebuilt"]) == 1

    def no_key(*_a: Any) -> str:
        raise RuntimeError("no base named")

    steps = stack.steps()
    steps.current_key = no_key
    assert len(rebuild.rebuild_installed_bundles(stack.redis, steps=steps, store=stack.store)["rebuilt"]) == 1


def test_a_dry_run_builds_and_describes_and_writes_nothing(stack: Stack) -> None:
    stack.publish("platform", "sales", "v1", _files("sales"), _old_catalog("sales"), ["acme"])
    stack.publish("platform", "demo-ts", "v1", _files("demo-ts", "runtime: node24\n"),
                  _old_catalog("demo-ts", "node24", NODE_IMAGE), ["acme"])
    data_before = copy.deepcopy(stack.redis._data)
    objects_before = dict(stack.store.objects)

    report = stack.run(dry_run=True, runtime_map={"node24": "node26"})

    assert report["dry_run"] is True and len(report["rebuilt"]) == 2 and report["failed"] == []
    assert all(b["dry_run"] is True for b in stack.built) and len(stack.built) == 2
    assert all(r["dry_run"] is True and r["image_ref"] for r in report["rebuilt"])
    assert stack.redis._data == data_before  # no record, install, image index entry or generation
    assert stack.store.objects == objects_before
    assert stack.catalog("acme", "sales", "v1") == _old_catalog("sales")
    assert registry.get_install(stack.redis, "acme", "demo-ts").bundle_version == "v1"
    assert registry.list_versions(stack.redis, "platform", "demo-ts") == ["v1"]
    assert stack.disks == [] and stack.propagated == []


def test_the_filters_narrow_the_versions(stack: Stack) -> None:
    stack.publish("platform", "sales", "v1", _files("sales"), _old_catalog("sales"), ["acme"])
    stack.publish("acme", "mine", "v1", _files("mine"), _old_catalog("mine"), ["acme"], available_to=["acme"])
    stack.publish("acme", "other", "v1", _files("other"), _old_catalog("other"), ["acme"], available_to=["acme"])

    assert _names(stack.run(dry_run=True, publishers=["acme"])["rebuilt"]) == [("acme", "mine"), ("acme", "other")]
    assert _names(stack.run(dry_run=True, bundles=["sales", "other"])["rebuilt"]) == [("acme", "other"),
                                                                                      ("platform", "sales")]
    assert _names(stack.run(dry_run=True, publishers=["acme"], bundles=["mine"])["rebuilt"]) == [("acme", "mine")]


def test_missing_bytes_fail_the_version(stack: Stack) -> None:
    stack.publish("platform", "sales", "v1", _files("sales"), _old_catalog("sales"), ["acme"])
    steps = stack.steps()
    steps.fetch = lambda *_a: None
    report = rebuild.rebuild_installed_bundles(stack.redis, steps=steps, store=stack.store)
    assert report["failed"][0]["error"] == "RebuildRefused: the package's stored bytes are not there"
    assert report["failed"][0]["stage"] == "read"


def test_the_runtime_map_takes_only_a_removed_runtime_to_one_of_its_language() -> None:
    assert rebuild.parse_runtime_map(["node24=node26", " python3.11 = python3.14 "]) == {
        "node24": "node26", "python3.11": "python3.14"}
    for bad, why in (("node24", "not OLD=NEW"), ("node24=node22", "not a runtime this release runs"),
                     ("node26=node26", "nothing to map"), ("node24=python3.14", "not the same language")):
        with pytest.raises(ValueError, match=why):
            rebuild.parse_runtime_map([bad])


def test_the_rewrite_changes_the_runtime_line_alone_and_refuses_what_it_cannot_read() -> None:
    quoted = _files("x", 'worker_lockfile_path: a\nruntime: "node24"\n')
    assert rebuild.with_runtime(quoted, "node24", "node26")["config/exec.yaml"] == (
        b'worker_lockfile_path: a\nruntime: "node26"\n')
    with pytest.raises(rebuild.RebuildRefused, match="could not be rewritten"):
        rebuild.with_runtime(_files("x", "{runtime: node24}\n"), "node24", "node26")
    assert rebuild.named_runtime(_files("x")) == ""


def test_the_command_line_reports_and_exits_0_1_or_2(stack: Stack, monkeypatch: pytest.MonkeyPatch,
                                                    capsys: pytest.CaptureFixture) -> None:
    stack.publish("platform", "sales", "v1", _files("sales"), _old_catalog("sales"), ["acme"])
    seen: Dict[str, Any] = {}
    real = rebuild.rebuild_installed_bundles

    def run(redis_client: Any, **options: Any) -> Dict[str, Any]:
        seen.update(options)
        return real(redis_client, steps=stack.steps(), store=stack.store, **options)

    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", lambda *_a, **_k: stack.redis)
    monkeypatch.setattr(rebuild, "rebuild_installed_bundles", run)

    assert rebuild.main(["--dry-run", "--publisher", "platform", "--bundle", "sales",
                         "--runtime-map", "node24=node26"]) == 0
    assert seen == {"runtime_map": {"node24": "node26"}, "dry_run": True, "publishers": ["platform"],
                    "bundles": ["sales"]}
    line = capsys.readouterr().out.strip().splitlines()[-1]
    assert line.startswith(rebuild.REPORT_MARKER + " ")
    report = json.loads(line[len(rebuild.REPORT_MARKER) + 1:])
    assert report["checked"] == 1 and report["rebuilt"][0]["name"] == "sales" and report["failed"] == []

    from motet.core.bundles.deploy_models import BundleDeployError

    stack.fail_build["sales"] = BundleDeployError("Bundle describe failed", details={})
    assert rebuild.main([]) == 1
    assert json.loads(capsys.readouterr().out.strip().splitlines()[-1].split(" ", 1)[1])["failed"][0]["name"] == "sales"

    assert rebuild.main(["--runtime-map", "node24=node22"]) == 2  # refused before a version is read
    assert "not a runtime this release runs" in capsys.readouterr().out


def test_the_real_catalog_and_lint_steps_take_a_repo_bundle(monkeypatch: pytest.MonkeyPatch) -> None:
    """Publish's own catalog and lint steps, on the hosted demo fixture as a stored package holds it."""
    from pathlib import Path

    monkeypatch.setenv("MOTET_BUNDLE_HOSTING_ENABLED", "true")

    from motet.core.bundles.deploy import _read_bundle_files_local

    root = Path(__file__).resolve().parents[2] / "bundles" / "hosted-demo"
    files = _artifact_to_bundle_files(_package_artifact(_read_bundle_files_local(root)))
    catalog = rebuild._source_catalog("hosted-demo", files, "platform")
    assert catalog["type"] == "tools" and catalog["exec"]["runtime"] == (rebuild.named_runtime(files) or "python3.14")
    rebuild._lint("hosted-demo", files)
    with pytest.raises(rebuild.RebuildRefused, match="names 'hosted-demo', not 'other'"):
        rebuild._source_catalog("other", files, "platform")


def test_propagate_drops_the_discovery_markers_and_records_the_workers_outcome(
        stack: Stack, monkeypatch: pytest.MonkeyPatch) -> None:
    """A rebuilt version keeps its content version, so its discovery marker would hide the new descriptors."""
    from motet.core.bundles import bundle_discovery, deploy

    stack.publish("platform", "sales", "v1", _files("sales"), _old_catalog("sales"), ["acme", "globex"])
    for owner in ("acme", "globex"):
        stack.redis.hset(bundle_discovery.versions_key(bundle_discovery.scope_of_owner(owner)), "sales", "v1")
    seen: Dict[str, Any] = {}

    def propagate_version(motet: Any, redis_client: Any, bundle_id: str, entry: Dict[str, Any]) -> Dict[str, Any]:
        seen.update(entry=entry, markers=[bundle_discovery.published_version(
            redis_client, bundle_discovery.scope_of_owner(o), bundle_id) for o in entry["tenant_ids"]])
        return {"bundle_version": "v1", "owners": entry["tenant_ids"], "acked": ["core_acme_1"], "failed": [],
                "pending": ["core_globex_1"], "discovery_failed": []}

    monkeypatch.setattr(deploy, "_propagate_version", propagate_version)

    outcome = rebuild._propagate(stack.redis, "sales", ["acme", "globex"])

    assert seen["entry"]["tenant_ids"] == ["acme", "globex"] and seen["entry"]["bundle_version"] == "v1"
    assert seen["markers"] == ["", ""]
    assert outcome == {"acked": ["core_acme_1"], "pending": ["core_globex_1"]}
    assert registry.get_install(stack.redis, "acme", "sales").status == "degraded"


# --- the base check names what a rebuild would fix ---


def test_the_base_check_fails_a_version_on_a_runtime_the_release_does_not_run_without_describing_it(
        stack: Stack) -> None:
    stack.publish("platform", "old", "v1", _files("old"), _old_catalog("old"), ["acme"])
    current = _old_catalog("sales", "python3.14", NEW_IMAGE)
    current["exec"]["worker_build"]["base_image"] = "registry.local/bundle-base:py3.14-old"
    stack.publish("platform", "sales", "v1", _files("sales"), current, ["acme"])
    described: List[str] = []

    def describe(image: str, bundle_id: str, files: Dict[str, bytes], *, packages_from: Optional[str]) -> Dict:
        from motet_sdk.bundle_build.describe import DescribeError

        described.append(bundle_id)
        raise DescribeError("describe failed (exit 3)", details={})

    report = base_check.check_installed_bundles(stack.redis, "registry.local/bundle-base:new", describe=describe,
                                                fetch=stack.fetch, parallel=1)

    failed = {f["name"]: f for f in report["failed"]}
    assert described == ["sales"]
    assert failed["old"]["needs_rebuild"] is True
    assert failed["old"]["error"].startswith("RuntimeNotRun: the version runs on python3.11, which this release "
                                             "does not run")
    # Built on another base than the one it was described on: a rebuild is what would fix it.
    assert failed["sales"]["needs_rebuild"] is True


# --- the real steps: lint, build, audit, push, describe (Docker) ---


@pytest.mark.skipif(not (os.environ.get("MOTET_TEST_BUNDLE_BASE_IMAGE") and os.environ.get("MOTET_TEST_BUILD_REGISTRY")),
                    reason="needs the release's bundle bases (MOTET_TEST_BUNDLE_BASE_IMAGE) and a registry to push "
                           "to (MOTET_TEST_BUILD_REGISTRY)")
@pytest.mark.timeout(1800)
def test_installed_python_and_node_versions_rebuild_in_docker(stack: Stack, monkeypatch: pytest.MonkeyPatch) -> None:
    """A Python version recorded on python3.11 and a Node version that names node24, rebuilt for real, then skipped."""
    from motet.core.bundles import bundle_image_build as build
    from motet.core.bundles.deploy import _read_bundle_files_local, _strip_node_package

    monkeypatch.setenv(build.ENV_HOSTING_ENABLED, "true")
    monkeypatch.setenv(build.ENV_ENABLED, "true")
    monkeypatch.setenv(build.ENV_REGISTRY, os.environ["MOTET_TEST_BUILD_REGISTRY"])
    monkeypatch.setenv(build.ENV_BUNDLE_BASE_IMAGE, os.environ["MOTET_TEST_BUNDLE_BASE_IMAGE"])
    fixtures = Path(__file__).resolve().parents[2] / "bundles"
    python_files = _read_bundle_files_local(fixtures / "hosted-demo")
    stack.publish("examples", "hosted-demo", "v-python", python_files, _old_catalog("hosted-demo"),
                  ["examples", "acme"], available_to=["*"])
    # The Node fixture as a release that ran node24 stored it: its TypeScript stripped, node24 in its exec.yaml.
    node_files = _read_bundle_files_local(fixtures / "hosted-demo-ts")
    stripped = _artifact_to_bundle_files(_strip_node_package(
        "hosted-demo-ts", {"type": "tools", "exec": {"runtime": "node26"}}, _package_artifact(node_files)))
    stored = rebuild.with_runtime(stripped, "node26", "node24")
    stack.publish("platform", "hosted-demo-ts", "v-node", stored,
                  _old_catalog("hosted-demo-ts", "node24", NODE_IMAGE), ["acme"])
    steps = rebuild.Steps(fetch=stack.fetch,
                          export_disk=lambda bundle_id, exec_meta: stack.disks.append(exec_meta["worker_image_ref"]),
                          propagate=lambda redis_client, bundle_id, owners: {}, running_seats=lambda b, o: [])
    pins: List[str] = []
    try:
        unmapped = rebuild.rebuild_installed_bundles(stack.redis, steps=steps, store=stack.store, dry_run=True)
        pins += [r["image_ref"] for r in unmapped["rebuilt"]]
        assert [f["error"] for f in unmapped["failed"]] == ["RebuildRefused: needs its publisher: names node24"]
        assert [r["name"] for r in unmapped["rebuilt"]] == ["hosted-demo"]
        assert stack.catalog("acme", "hosted-demo", "v-python") == _old_catalog("hosted-demo")  # a dry run

        report = rebuild.rebuild_installed_bundles(stack.redis, steps=steps, store=stack.store,
                                                   runtime_map={"node24": "node26"})
        pins += [r["image_ref"] for r in report["rebuilt"]]
        assert report["failed"] == [], report["failed"]
        done = {r["name"]: r for r in report["rebuilt"]}
        assert sorted(done) == ["hosted-demo", "hosted-demo-ts"]
        python_catalog = stack.catalog("acme", "hosted-demo", "v-python")
        assert python_catalog["exec"]["runtime"] == "python3.14"
        assert python_catalog["exec"]["worker_image_ref"] == done["hosted-demo"]["image_ref"]
        assert "@sha256:" in done["hosted-demo"]["image_ref"]
        assert python_catalog["exec"]["worker_build"]["sdk"]["name"] == "motet-sdk"
        assert str(python_catalog["exec"]["worker_build"]["python"]).startswith("3.14")
        assert any(p.startswith("tabulate==") for p in python_catalog["exec"]["worker_build"]["packages"])
        assert python_catalog["commands"] and python_catalog[HOSTED_DESCRIPTORS_KEY]
        node = done["hosted-demo-ts"]
        assert node["package_changed"] is True and node["runtime"] == "node26"
        install = registry.get_install(stack.redis, "acme", "hosted-demo-ts")
        assert install.bundle_version == node["new_version"]
        node_catalog = stack.catalog("acme", "hosted-demo-ts", node["new_version"])
        assert node_catalog["exec"]["runtime"] == "node26" and node_catalog["commands"]
        assert node_catalog["bundle_process"]["sdk"]["name"] == "motet-sdk-typescript"

        again = rebuild.rebuild_installed_bundles(stack.redis, steps=steps, store=stack.store,
                                                  runtime_map={"node24": "node26"})
        assert again["rebuilt"] == [] and again["failed"] == [] and len(again["skipped"]) == 2
    finally:
        # The pins, and the tags the builds gave them in the test's registry.
        listed = subprocess.run(["docker", "images", "--format", "{{.Repository}}:{{.Tag}}",
                                 f"{os.environ['MOTET_TEST_BUILD_REGISTRY']}/{build.WORKER_IMAGE_PREFIX}-*"],
                                capture_output=True, text=True, timeout=60)
        tags = [t for t in listed.stdout.split() if not t.endswith(":<none>")]
        for ref in sorted({p for p in pins if p} | set(tags)):
            subprocess.run(["docker", "rmi", "-f", ref], capture_output=True, timeout=60)
