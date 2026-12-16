"""
Motet - Hosted Bundle Image Reuse and Re-audit Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-10

Description:
    A publish whose content key is in the publisher's image index reuses the
    pin instead of building; the index is per publisher; a pin the engine
    cannot get back is rebuilt. The scheduled re-audit asks OSV about each
    indexed image's packages, records the audit on the entry (where the
    package listing reads it, with "dependencies unchanged"), tells the
    publisher of new fixable HIGH or CRITICAL findings once, and drops
    entries no version names. It reads the bundle record, so a publisher
    whose Valkey sleeps is audited without a wake, and a finding on an image
    several of a publisher's bundles share names every one of them.

Dependencies:
    - motet.core.bundles.bundle_image_build: build_and_pin_worker_image (fake Docker backend)
    - motet.core.bundles.bundle_registry / registry_views / reaudit
    - tests.fixtures.memory_redis: MemoryRedis

Usage:
    pytest tests/unit/bundles/test_bundle_image_reuse.py -q
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from motet_sdk import bundle_build as sdk_build

from motet.core.bundles import bundle_image_build as build
from motet.core.bundles import bundle_registry as registry
from motet.core.bundles import reaudit
from motet.core.bundles import registry_views as views
from motet.core.bundles.deploy import _PublisherImageIndex
from tests.fixtures.bundle_installs import MemoryPackageStore
from tests.fixtures.memory_redis import MemoryRedis

pytestmark = pytest.mark.unit

REQS = b"tabulate==0.9.0\n"
FILES = {"config/exec.yaml": b"worker_requirements_path: worker/requirements.txt\n", "worker/requirements.txt": REQS}
META = {"worker_requirements_path": "worker/requirements.txt",
        "worker_requirements_sha256": hashlib.sha256(REQS).hexdigest()}
IDENTITY = "i" * 64


class _Backend:
    """A fake Docker backend: counts builds; each build pins a new digest."""

    def __init__(self, *, local: bool = True) -> None:
        self.builds: List[str] = []
        self.local = local
        self.pulled: List[str] = []

    def base_identity(self, base_image: str) -> str:
        return IDENTITY

    def ensure_local(self, image_ref: str) -> bool:
        self.pulled.append(image_ref)
        return self.local or "/bundle-base:" in image_ref  # the runtime's base is always there; a pin may not be

    def build_dockerfile(self, *, context_dir: Path, dockerfile: Path, image_ref: str, build_args: Dict[str, str],
                         target: Optional[str] = None) -> str:
        self.builds.append(image_ref)
        self.requirements = (context_dir / "requirements.in").read_bytes()
        return "ok"

    def read_image_file(self, image_ref: str, path: str) -> bytes:
        wheel = sdk_build.sdk_wheel()
        return json.dumps({"packages": ["tabulate==0.9.0"], "findings": [], "sbom_sha256": "s" * 64,
                           "requirements_sha256": hashlib.sha256(self.requirements).hexdigest(),
                           "python": "3.14.10",
                           "sdk": {"name": "motet-sdk", "version": wheel.version, "sha256": wheel.sha256,
                                   "asked": ""}}).encode()

    def push_and_pin(self, image_ref: str) -> str:
        return f"localhost:5050/motet-bundle-worker-sales@sha256:{len(self.builds):064d}"


@pytest.fixture()
def redis(monkeypatch: pytest.MonkeyPatch) -> MemoryRedis:
    monkeypatch.setenv(build.ENV_HOSTING_ENABLED, "true")
    monkeypatch.setenv(build.ENV_ENABLED, "true")
    monkeypatch.setenv(build.ENV_REGISTRY, "localhost:5050")
    monkeypatch.setenv(build.ENV_BUNDLE_BASE_IMAGE, "localhost:5050/bundle-base:v1")
    return MemoryRedis()


def _publish_image(redis: MemoryRedis, backend: _Backend, version: str, *, publisher: str = "acme",
                   files: Optional[Dict[str, bytes]] = None) -> Dict[str, Any]:
    out = build.build_and_pin_worker_image(bundle_id="sales", bundle_version=version, bundle_files=files or FILES,
                                           exec_meta=dict(META), backend=backend,
                                           image_index=_PublisherImageIndex(redis, publisher))
    assert out is not None
    return out


def test_the_same_content_key_reuses_the_pin_without_building(redis: MemoryRedis) -> None:
    backend = _Backend()
    first = _publish_image(redis, backend, "1.0.0")
    key = sdk_build.content_key(requirements=sdk_build.requirement_set(REQS), base_identity=IDENTITY,
                                sdk_sha256=sdk_build.sdk_wheel().sha256)
    assert first["worker_content_key"] == key and first["worker_build"]["reused"] is False
    assert registry.list_images(redis, "acme") == [key]
    again = _publish_image(redis, backend, "1.0.1")  # a code-only change: the requirements are the same
    assert len(backend.builds) == 1
    assert again["worker_image_ref"] == first["worker_image_ref"]
    assert again["worker_build"]["reused"] is True and again["worker_build"]["packages"] == ["tabulate==0.9.0"]


def test_two_bundles_with_one_requirement_set_share_a_pin(redis: MemoryRedis) -> None:
    """The key names no bundle: comments and order aside, the same packages are the same image."""
    backend = _Backend()
    first = _publish_image(redis, backend, "1.0.0")
    other_reqs = b"# what the table tool needs\n\ntabulate==0.9.0  # pinned\n"
    files = {**FILES, "worker/requirements.txt": other_reqs}
    meta = {**META, "worker_requirements_sha256": hashlib.sha256(other_reqs).hexdigest()}
    second = build.build_and_pin_worker_image(bundle_id="billing", bundle_version="2.0.0", bundle_files=files,
                                              exec_meta=meta, backend=backend,
                                              image_index=_PublisherImageIndex(redis, "acme"))
    assert len(backend.builds) == 1 and second["worker_image_ref"] == first["worker_image_ref"]
    assert second["worker_content_key"] == first["worker_content_key"] and second["worker_build"]["reused"] is True
    assert backend.builds[0].startswith("localhost:5050/motet-bundle-worker-python3.14:")
    assert backend.builds[0].endswith(first["worker_content_key"][:24])


def test_new_requirements_build_and_index_a_new_pin(redis: MemoryRedis) -> None:
    backend = _Backend()
    first = _publish_image(redis, backend, "1.0.0")
    files = {**FILES, "worker/requirements.txt": b"tabulate==0.9.0\nrich==13.0.0\n"}
    meta = {**META, "worker_requirements_sha256": hashlib.sha256(files["worker/requirements.txt"]).hexdigest()}
    second = build.build_and_pin_worker_image(bundle_id="sales", bundle_version="1.1.0", bundle_files=files,
                                              exec_meta=meta, backend=backend,
                                              image_index=_PublisherImageIndex(redis, "acme"))
    assert len(backend.builds) == 2 and second["worker_image_ref"] != first["worker_image_ref"]
    assert len(registry.list_images(redis, "acme")) == 2


def test_reuse_never_crosses_publishers(redis: MemoryRedis) -> None:
    backend = _Backend()
    _publish_image(redis, backend, "1.0.0", publisher="acme")
    _publish_image(redis, backend, "1.0.0", publisher="globex")
    assert len(backend.builds) == 2


def test_a_pin_the_engine_cannot_get_back_is_rebuilt(redis: MemoryRedis) -> None:
    _publish_image(redis, _Backend(), "1.0.0")
    gone = _Backend(local=False)
    out = _publish_image(redis, gone, "1.0.1")
    assert gone.builds and out["worker_build"]["reused"] is False


def test_requirements_that_differ_from_the_catalogs_are_refused_before_anything_runs(redis: MemoryRedis) -> None:
    backend = _Backend()
    with pytest.raises(build.BundleImageBuildError, match="requirements_sha256 mismatch"):
        build.build_and_pin_worker_image(bundle_id="sales", bundle_version="1", bundle_files=FILES,
                                         exec_meta={**META, "worker_requirements_sha256": "0" * 64},
                                         backend=backend, image_index=_PublisherImageIndex(redis, "acme"))
    assert backend.builds == []


def test_an_install_keeps_the_versions_pin_whatever_the_base_is_now(redis: MemoryRedis) -> None:
    """One image per package version: an install publishes the stored version again and keeps its pin."""
    first = _publish_image(redis, _Backend(), "1.0.0")

    class _NewBase(_Backend):
        def base_identity(self, base_image: str) -> str:
            return "n" * 64

    backend = _NewBase()
    kept = build.build_and_pin_worker_image(bundle_id="sales", bundle_version="1.0.0", bundle_files=FILES,
                                            exec_meta=dict(first), backend=backend,
                                            image_index=_PublisherImageIndex(redis, "acme"),
                                            stored_pin=first["worker_image_ref"])
    assert backend.builds == [] and kept["worker_image_ref"] == first["worker_image_ref"]
    assert kept["worker_build"]["reused"] is True
    with pytest.raises(build.BundleImageBuildError, match="not reachable"):
        build.build_and_pin_worker_image(bundle_id="sales", bundle_version="1.0.0", bundle_files=FILES,
                                         exec_meta=dict(first), backend=_Backend(local=False),
                                         stored_pin=first["worker_image_ref"])


# --- the re-audit -------------------------------------------------------------


def _package(redis: MemoryRedis, version: str, exec_meta: Dict[str, Any], *, publisher: str = "acme",
             name: str = "sales") -> None:
    registry.publish_package(redis, owner=publisher, name=name, bundle_version=version, artifact_bytes=b"x" + version.encode(),
                             manifest_version=version, catalog={"exec": exec_meta}, store=MemoryPackageStore())


VULN = {"package": "tabulate", "version": "0.9.0", "id": "GHSA-1", "aliases": [], "fix_versions": ["0.9.1"],
        "severity": ["HIGH"]}


def test_the_reaudit_records_findings_tells_the_publisher_once_and_the_listing_shows_them(
    redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch,
) -> None:
    published: List[Dict[str, Any]] = []
    monkeypatch.setattr("motet.core.workers.events.safe_publish", lambda event: published.append(event))
    backend = _Backend()
    v1 = _publish_image(redis, backend, "1.0.0")
    _package(redis, "1.0.0", v1)
    v2 = _publish_image(redis, backend, "1.0.1")
    _package(redis, "1.0.1", v2)
    registry.install_package(redis, tenant_id="acme", publisher="acme", name="sales", bundle_version="1.0.0",
                             installed_by="op")

    listing = {v["bundle_version"]: v for v in views.package_listing(redis, "acme")[0]["versions"]}
    assert listing["1.0.1"]["image"]["dependencies_unchanged"] is True
    assert listing["1.0.1"]["image"]["reused"] is True and listing["1.0.1"]["image"]["audit"] is None

    summary = reaudit.reaudit_images(redis, audit=lambda packages, **_: [dict(VULN)], now=100.0)
    assert summary["images"] == 1 and summary["fixable"] == 1
    (event,) = published
    assert event["kind"] == reaudit.AUDIT_FINDINGS_EVENT
    assert event["data"]["tenant_id"] == "acme" and event["data"]["bundle_id"] == "sales"
    assert [v["bundle_version"] for v in event["data"]["versions"]] == ["1.0.0", "1.0.1"]
    listing = {v["bundle_version"]: v for v in views.package_listing(redis, "acme")[0]["versions"]}
    assert listing["1.0.1"]["image"]["audit"]["fixable"][0]["id"] == "GHSA-1"
    assert listing["1.0.0"]["image"]["audit"]["at"] == 100.0
    # The same finding again is recorded, not told again; nothing is withdrawn.
    reaudit.reaudit_images(redis, audit=lambda packages, **_: [dict(VULN)], now=200.0)
    assert len(published) == 1
    assert registry.get_package(redis, "acme", "sales", "1.0.0") is not None


def test_the_reaudit_drops_an_image_no_version_names(redis: MemoryRedis) -> None:
    _publish_image(redis, _Backend(), "1.0.0")  # indexed, but no package version was stored for it
    summary = reaudit.reaudit_images(redis, audit=lambda packages, **_: pytest.fail("nothing to audit"))
    assert summary["dropped"] == 1 and registry.list_images(redis, "acme") == []


def test_an_osv_failure_keeps_the_last_audit(redis: MemoryRedis) -> None:
    v1 = _publish_image(redis, _Backend(), "1.0.0")
    _package(redis, "1.0.0", v1)
    reaudit.reaudit_images(redis, audit=lambda packages, **_: [], now=1.0)

    def down(packages: List[str], **_: Any) -> List[Dict[str, Any]]:
        raise OSError("osv unreachable")

    summary = reaudit.reaudit_images(redis, audit=down, now=2.0)
    assert summary["errors"] == 1
    (key,) = registry.list_images(redis, "acme")
    assert registry.get_image(redis, "acme", key)["audit"]["at"] == 1.0


class _AsleepFor:
    """A Valkey client on which one owner's keys answer as a sleeping gateway does (``ASLEEP``)."""

    def __init__(self, inner: MemoryRedis, owner: str) -> None:
        self._inner, self._prefix = inner, f"{owner}:"

    def _check(self, args: tuple) -> None:
        if args and isinstance(args[0], str) and args[0].startswith(self._prefix):
            raise RuntimeError("ASLEEP the tenant's Valkey sleeps")

    def pipeline(self, transaction: bool = True) -> Any:
        outer = self

        class _Pipe:
            def __init__(self) -> None:
                self._pipe = outer._inner.pipeline(transaction)

            def __getattr__(self, name: str) -> Any:
                attr = getattr(self._pipe, name)
                if not callable(attr):
                    return attr

                def call(*args: Any, **kwargs: Any) -> Any:
                    outer._check(args)
                    return attr(*args, **kwargs)
                return call

            def __enter__(self) -> Any:
                return self

            def __exit__(self, *exc: Any) -> None:
                return None

        return _Pipe()

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self._inner, name)
        if not callable(attr):
            return attr

        def call(*args: Any, **kwargs: Any) -> Any:
            self._check(args)
            return attr(*args, **kwargs)
        return call


def test_the_reaudit_audits_a_sleeping_publisher_from_the_record_and_wakes_nothing(
    redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A scheduled re-audit is no tenant's work: it reads the record and leaves a sleeping Valkey asleep."""
    from motet.core.bundles.bundle_record import get_bundle_record
    from motet.core.distributed import tenant_valkey_sleep

    published: List[Dict[str, Any]] = []
    monkeypatch.setattr("motet.core.workers.events.safe_publish", lambda event: published.append(event))
    for waker in ("wake", "wake_if_asleep", "wake_asleep", "request_wake_if_asleep"):
        monkeypatch.setattr(tenant_valkey_sleep, waker, lambda *a, _w=waker, **k: pytest.fail(f"{_w} was called"))
    v1 = _publish_image(redis, _Backend(), "1.0.0")
    _package(redis, "1.0.0", v1)
    asleep = _AsleepFor(redis, "acme")
    with pytest.raises(RuntimeError, match="ASLEEP"):
        registry.list_images(asleep, "acme")  # the Valkey answers as a sleeping one does

    summary = reaudit.reaudit_images(asleep, audit=lambda packages, **_: [dict(VULN)], now=300.0)
    assert summary["images"] == 1 and summary["fixable"] == 1 and summary["errors"] == 0
    (event,) = published
    assert event["data"]["publisher"] == "acme" and event["data"]["bundle_ids"] == ["sales"]
    # The audit is in the record; the Valkey takes it at the catalog pass after its wake.
    images = get_bundle_record().snapshot("acme")[1].images
    assert images[v1["worker_content_key"]]["audit"]["at"] == 300.0


def test_a_finding_on_an_image_two_bundles_share_names_both(redis: MemoryRedis,
                                                             monkeypatch: pytest.MonkeyPatch) -> None:
    """One image serves a publisher's bundles with one requirement set: one audit, every bundle told and listed."""
    published: List[Dict[str, Any]] = []
    monkeypatch.setattr("motet.core.workers.events.safe_publish", lambda event: published.append(event))
    backend = _Backend()
    sales = _publish_image(redis, backend, "1.0.0")
    _package(redis, "1.0.0", sales)
    billing = build.build_and_pin_worker_image(bundle_id="billing", bundle_version="2.0.0", bundle_files=FILES,
                                               exec_meta=dict(META), backend=backend,
                                               image_index=_PublisherImageIndex(redis, "acme"))
    _package(redis, "2.0.0", billing, name="billing")
    assert len(backend.builds) == 1 and billing["worker_content_key"] == sales["worker_content_key"]

    summary = reaudit.reaudit_images(redis, audit=lambda packages, **_: [dict(VULN)], now=400.0)
    assert summary["images"] == 1  # one image, audited once
    (event,) = published
    assert event["data"]["bundle_id"] == "sales" and event["data"]["bundle_ids"] == ["billing", "sales"]
    assert {(v["bundle_id"], v["bundle_version"]) for v in event["data"]["versions"]} == {
        ("sales", "1.0.0"), ("billing", "2.0.0")}
    assert summary["notified"][0]["bundle_ids"] == ["billing", "sales"]
    for name in ("sales", "billing"):
        (listed,) = [p for p in views.package_listing(redis, "acme") if p["bundle_id"] == name]
        assert listed["versions"][0]["image"]["audit"]["fixable"][0]["id"] == "GHSA-1"


def test_osv_answers_become_findings_with_severity_and_fixed_versions() -> None:
    posted: List[Dict[str, Any]] = []

    def post(url: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        posted.append(payload)
        return {"results": [{"vulns": [{"id": "GHSA-a"}]}, {}]}

    records = {
        "GHSA-a": {"aliases": ["CVE-1"], "database_specific": {"severity": "MODERATE"}, "affected": [
            {"package": {"name": "urllib3", "ecosystem": "PyPI"},
             "ranges": [{"events": [{"introduced": "0"}, {"fixed": "1.26.19"}]},
                        {"events": [{"introduced": "2.0.0"}, {"fixed": "2.2.2"}]}]},
            {"package": {"name": "other", "ecosystem": "PyPI"}, "ranges": [{"events": [{"fixed": "9"}]}]}]},
        "CVE-1": {"database_specific": {"severity": "HIGH"}},
    }
    findings = reaudit.osv_audit(["urllib3==2.2.1", "tabulate==0.9.0", "not-pinned"], post=post,
                                 get=lambda url: records[url.rsplit("/", 1)[-1]])
    assert posted[0]["queries"] == [{"package": {"name": "urllib3", "ecosystem": "PyPI"}, "version": "2.2.1"},
                                    {"package": {"name": "tabulate", "ecosystem": "PyPI"}, "version": "0.9.0"}]
    assert findings == [{"package": "urllib3", "version": "2.2.1", "id": "GHSA-a", "aliases": ["CVE-1"],
                         "fix_versions": ["1.26.19", "2.2.2"], "severity": ["HIGH", "MODERATE"]}]
    assert reaudit.fixable_high(findings) == findings


def test_the_reaudit_is_a_daily_platform_task(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.workers import schedule_tasks

    task = schedule_tasks.reaudit_bundle_images
    (schedule,) = task.labels["schedule"]
    assert task.task_name == "imf.bundles.reaudit"
    assert schedule["interval"].total_seconds() == 24 * 3600
    assert schedule["labels"]["queue_name"] == schedule_tasks._lifecycle_queue()
    monkeypatch.setenv(reaudit.ENV_HOURS, "6")
    assert reaudit.interval_hours() == 6.0


# --- the key a publish would give now, without building (the installed-bundles rebuild's skip) ---


def test_the_current_content_key_is_the_one_a_build_records_and_builds_nothing(redis: MemoryRedis) -> None:
    backend = _Backend()
    key = build.current_worker_content_key(bundle_id="sales", bundle_files=FILES, exec_meta=dict(META),
                                           backend=backend)
    assert backend.builds == []
    assert key == _publish_image(redis, backend, "1.0.0")["worker_content_key"]
    # No requirements file named: the SDK and its dependencies alone, another key.
    bare = build.current_worker_content_key(bundle_id="sales", bundle_files={}, exec_meta={}, backend=backend)
    assert bare and bare != key


def test_the_current_content_key_raises_when_it_cannot_be_told(redis: MemoryRedis,
                                                               monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(build.BundleImageBuildError, match="not present in bundle files"):
        build.current_worker_content_key(bundle_id="sales", bundle_files={}, exec_meta=dict(META), backend=_Backend())
    with pytest.raises(build.BundleImageBuildError, match="worker_lockfile_path and its package.json"):
        build.current_worker_content_key(bundle_id="demo", bundle_files={}, exec_meta={"runtime": "node26"},
                                         backend=_Backend())
    monkeypatch.delenv(build.ENV_BUNDLE_BASE_IMAGE)
    with pytest.raises(build.BundleImageBuildError, match="names no bundle-base ref"):
        build.current_worker_content_key(bundle_id="sales", bundle_files=FILES, exec_meta=dict(META),
                                         backend=_Backend())


def test_the_rebuilds_build_step_is_publishs_image_stage_and_a_dry_run_indexes_nothing(
        redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    """The rebuild builds through ``_build_bundle_images`` with no stored pin; its dry run reads the index only."""
    from motet.core.bundles import deploy, rebuild
    from motet.core.bundles.bundle_artifact import _package_artifact

    backend = _Backend()
    monkeypatch.setattr(build, "default_backend", lambda: backend)
    monkeypatch.setattr(deploy, "_describe_hosted", lambda bundle_id, image_ref, files: {
        "hosted_descriptors": [{"kind": "command", "name": "sales.x"}], "commands": ["sales.x"], "tools": []})
    files = {**FILES, "manifest.yaml": b"name: sales\ntype: tools\n", "commands/x.py": b"# x\n"}
    catalog = {"type": "tools", "namespace": "sales", "exec": {**META, "runtime": "python3.14"}}

    dry = rebuild._build(redis, "acme", "sales", "v1", catalog, _package_artifact(files), dry_run=True)
    assert len(backend.builds) == 1 and "@sha256:" in dry["exec"]["worker_image_ref"]
    assert dry["commands"] == ["sales.x"] and registry.list_images(redis, "acme") == []

    real = rebuild._build(redis, "acme", "sales", "v1", catalog, _package_artifact(files), dry_run=False)
    assert len(backend.builds) == 2 and registry.list_images(redis, "acme") == [real["exec"]["worker_content_key"]]
    assert rebuild._current_key("sales", files, catalog["exec"]) == real["exec"]["worker_content_key"]
