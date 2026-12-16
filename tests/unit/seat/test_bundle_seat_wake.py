"""
Motet - Bundle Seat Wake Tests (guest)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-17

Description:
    A hosted bundle's Firecracker seat takes its bundle, tenant and packages
    disk from each wake payload (motet.core.seat.bundle): the bundle env var,
    the name of the packages disk it binds,
    the adopted tenant, the bundle's packages kept off the runtime's sys.path and the ``bundle:<id>``
    component it serves. Its first wake from the golden loads the bundle; later wakes
    only run the on_wake hooks. A hibernate fails and acknowledges the
    commands its drain gave up on. A wake hands the worker context the
    wake's Redis client and event observer manager.

Dependencies:
    - pytest: test runner
    - motet.core.seat.bundle / worker, motet.core.workers.worker_assignment

Usage:
    pytest tests/unit/seat/test_bundle_seat_wake.py -q

Notes:
    - mount, blkid and the worker context are faked; sys.path and the
      assignment state are restored after each test.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, List

import pytest

from motet.core.bundles import hosting
from motet.core.seat import bundle as seat_bundle
from motet.core.workers import worker_assignment as wa


@pytest.fixture(autouse=True)
def _restore(monkeypatch: pytest.MonkeyPatch):
    path = list(sys.path)
    monkeypatch.delenv(hosting.ENV_WORKER_BUNDLE, raising=False)
    monkeypatch.delenv(hosting.ENV_PACKAGES_DISK, raising=False)
    monkeypatch.delenv(wa.ENV_ASSIGNED_TENANT, raising=False)
    monkeypatch.setenv(wa.ENV_BLANK_POOL, "1")
    monkeypatch.setattr(wa, "_assignment", wa.ASSIGNMENT_UNASSIGNED)
    yield
    sys.path[:] = path


def test_a_payload_without_a_bundle_changes_nothing() -> None:
    assert seat_bundle.apply_bundle_wake({"seat_id": "mcp_x"}) == {}
    assert hosting.ENV_WORKER_BUNDLE not in os.environ


def test_a_bundle_wake_sets_the_bundle_tenant_and_component_and_keeps_packages_off_the_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MOTET_IMAGE_TARGET", "worker-base")  # a Firecracker bundle seat's image
    mount = tmp_path / "mnt"
    packages = mount / "rootfs" / "opt" / "bundle"
    packages.mkdir(parents=True)
    ctx = {"serves": [], "implements": ["runtime"]}
    monkeypatch.setattr("motet.core.workers.tasks._worker_context_cache", {os.getpid(): ctx})
    monkeypatch.setattr(seat_bundle, "BUNDLE_MOUNT", str(mount))
    monkeypatch.setattr(seat_bundle, "PACKAGES_PATH", str(packages))
    monkeypatch.setattr(seat_bundle, "mount_packages_disk", lambda: "mounted")
    sys.path.append(str(packages))  # what a warm snapshot cut before the rule carries
    report = seat_bundle.apply_bundle_wake({"bundle_id": "Sales", "assigned_tenant_id": "acme"})
    assert report == {"bundle_id": "sales", "tenant_id": "acme", "disk": "mounted", "paths_dropped": [str(packages)]}
    assert os.environ[hosting.ENV_WORKER_BUNDLE] == "sales" and hosting.worker_bundle_id() == "sales"
    assert wa.get_worker_assignment() == "acme" and os.environ[wa.ENV_ASSIGNED_TENANT] == "acme"
    assert wa.ENV_BLANK_POOL not in os.environ
    assert ctx["serves"] == ["bundle:sales"] and ctx["implements"] == ["bundle:sales", "core.device", "runtime"]
    assert not any(entry.startswith(str(mount)) for entry in sys.path), "the runtime never imports the bundle's packages"
    # The bundle process still gets them, through its own sandbox.
    from motet.core.bundles.process.launcher import ENV_PACKAGES

    assert os.environ[ENV_PACKAGES] == str(packages)
    assert hosting.seat_packages_disk() == ""  # a payload that names no disk


def test_a_bundle_wake_records_the_packages_disk_it_binds(monkeypatch: pytest.MonkeyPatch) -> None:
    """The seat refuses to load a version pinned to another disk (bundle_reload), so it must know its own."""
    monkeypatch.setenv("MOTET_IMAGE_TARGET", "worker-base")
    monkeypatch.delenv(hosting.ENV_PACKAGES_DISK, raising=False)
    monkeypatch.setattr("motet.core.workers.tasks._worker_context_cache", {os.getpid(): {}})
    monkeypatch.setattr(seat_bundle, "mount_packages_disk", lambda: "mounted")
    seat_bundle.apply_bundle_wake({"bundle_id": "sales", "assigned_tenant_id": "acme", "bundle_disk": "bundle-0123abcd.sqsh"})
    assert hosting.seat_packages_disk() == "bundle-0123abcd.sqsh"


def test_a_module_the_runtime_lacks_is_not_found_in_the_bundles_packages(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A bundle shipping a module the runtime imports and lacks cannot have it imported by the runtime."""
    import importlib.util

    mount = tmp_path / "mnt"
    packages = mount / "rootfs" / "opt" / "bundle"
    packages.mkdir(parents=True)
    (packages / "motet_optional_probe_xyz.py").write_text("RAN = True\n")
    monkeypatch.setattr(seat_bundle, "BUNDLE_MOUNT", str(mount))
    sys.path.append(str(packages))
    assert importlib.util.find_spec("motet_optional_probe_xyz") is not None  # the hole, before the drop
    assert seat_bundle.drop_bundle_paths() == [str(packages)]
    importlib.invalidate_caches()
    assert importlib.util.find_spec("motet_optional_probe_xyz") is None
    assert seat_bundle.drop_bundle_paths() == []


def test_the_packages_disk_is_mounted_read_only(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    ran: List[List[str]] = []
    monkeypatch.setattr(seat_bundle, "BUNDLE_MOUNT", str(tmp_path / "mnt"))
    monkeypatch.setattr("motet.core.seat.disks.find_seat_devices", lambda: {"bundle": "/dev/vdc"})
    monkeypatch.setattr("motet.core.seat.disks.subprocess.run", lambda args, **kw: ran.append(args) or SimpleNamespace(returncode=0, stderr=""))
    assert seat_bundle.mount_packages_disk() == "mounted"
    assert ran == [["mount", "-t", "squashfs", "-o", "ro", "/dev/vdc", str(tmp_path / "mnt")]]
    monkeypatch.setattr("motet.core.seat.disks.find_seat_devices", lambda: {})
    assert seat_bundle.mount_packages_disk() == "absent"


def test_a_wake_needs_a_valid_bundle_and_a_tenant() -> None:
    with pytest.raises(RuntimeError, match="names no tenant"):
        seat_bundle.apply_bundle_wake({"bundle_id": "sales"})
    with pytest.raises(RuntimeError, match="invalid bundle id"):
        seat_bundle.apply_bundle_wake({"bundle_id": "../x", "assigned_tenant_id": "acme"})


def test_a_seat_keeps_the_tenant_it_adopted() -> None:
    assert wa.adopt_seat_assignment("acme") == "acme"
    assert wa.adopt_seat_assignment("acme") == "acme"
    with pytest.raises(RuntimeError, match="assigned to 'acme'"):
        wa.adopt_seat_assignment("globex")


def test_the_first_wake_loads_the_bundle_and_later_wakes_run_the_hooks(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.seat import worker as seat_worker

    calls: List[str] = []
    monkeypatch.setattr(seat_worker, "_loaded_bundle", "")
    monkeypatch.setattr("motet.core.bundles.bundle_reload.sync_installs",
                        lambda reason, only_if_changed=False: calls.append(f"sync:{reason}:{only_if_changed}") or {"loaded": ["sales"]})
    monkeypatch.setattr("motet.core.bundles.bundle_reload.start_bundle_sync", lambda: calls.append("listen") or True)
    monkeypatch.setattr(seat_worker, "_run_bundle_hooks", lambda kind: calls.append(kind))
    monkeypatch.setenv(hosting.ENV_WORKER_BUNDLE, "sales")
    # Every wake syncs (one read when nothing moved); the hooks run inside the sync.
    seat_worker._wake_bundles()
    seat_worker._wake_bundles()
    assert calls == ["sync:resume:True", "listen", "sync:resume:True", "listen"]
    assert seat_worker._loaded_bundle == "sales"
    monkeypatch.delenv(hosting.ENV_WORKER_BUNDLE)
    seat_worker._wake_bundles()  # a worker seat syncs the same way
    assert calls[-2:] == ["sync:resume:True", "listen"]

    # A sync that raises does not stop the wake: the hooks still run.
    def broken(reason, only_if_changed=False):
        raise RuntimeError("registry gone")

    monkeypatch.setattr("motet.core.bundles.bundle_reload.sync_installs", broken)
    seat_worker._wake_bundles()
    assert calls[-1] == "on_wake"


def test_a_wake_rebinds_the_worker_contexts_redis_client(monkeypatch: pytest.MonkeyPatch) -> None:
    """The golden's client names the cutting host's gateway; a seat on another host must not keep it."""
    from motet.core.seat import entry

    fresh = object()
    ctx = {"redis": object()}
    monkeypatch.setattr("motet.core.workers.tasks._worker_context_cache", {os.getpid(): ctx})
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", lambda *a, **k: fresh)
    entry._rebind_context_redis()
    assert ctx["redis"] is fresh


def test_a_wake_hands_the_worker_context_the_wakes_observer_manager(monkeypatch: pytest.MonkeyPatch) -> None:
    """The snapshot reset stops the golden's observer manager; motet.observe_events must not register on it."""
    from motet.core.seat import entry
    from motet.core.workers import event_observer_manager as eom

    stopped = object()
    wakes = object()
    ctx = {"redis": object(), "observer_manager": stopped}
    monkeypatch.setattr("motet.core.workers.tasks._worker_context_cache", {os.getpid(): ctx})
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", lambda *a, **k: object())
    monkeypatch.setattr(eom, "_event_observer_manager", wakes)
    entry._rebind_context_redis()
    assert ctx["observer_manager"] is wakes is eom.get_event_observer_manager()


def test_a_context_without_an_observer_system_gets_none_on_a_wake(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.seat import entry

    ctx = {"redis": object(), "observer_manager": None}
    monkeypatch.setattr("motet.core.workers.tasks._worker_context_cache", {os.getpid(): ctx})
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", lambda *a, **k: object())
    entry._rebind_context_redis()
    assert ctx["observer_manager"] is None


def test_redis_urls_in_logs_carry_no_lease() -> None:
    from motet.core.distributed.redis_manager import redacted_url

    url = "redis://bundle_1:sl_secretlease@172.31.83.56:6390/0"
    assert redacted_url(url) == "redis://bundle_1:***@172.31.83.56:6390/0"
    assert redacted_url("redis://valkey:6379/0") == "redis://valkey:6379/0"
    # An ElastiCache login keeps its user and host as written, never its password.
    assert redacted_url("rediss://dev-platform:s3cret@Master.Cache:6379/0") == "rediss://dev-platform:***@Master.Cache:6379/0"


def test_a_hibernate_fails_what_the_drain_gave_up_on_for_its_own_consumer(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.seat import worker as seat_worker
    from motet.core.workers import taskiq_app

    seen: List[Any] = []
    monkeypatch.setattr("motet.core.workers.worker_utils.get_worker_id", lambda: "bundle_1")
    monkeypatch.setattr(taskiq_app.broker, "consumer_name", "seat-consumer", raising=False)
    monkeypatch.setattr("motet.core.distributed.command_reclaim.fail_delivered_commands",
                        lambda worker_id, **kw: seen.append((worker_id, kw["consumer_name"], kw["reason"])) or ["c1"])
    seat_worker._fail_abandoned_commands()
    assert seen == [("bundle_1", "seat-consumer", "worker {worker_id} hibernated before the command finished")]

    def _down(worker_id, **kw):
        raise ConnectionError("valkey down")

    monkeypatch.setattr("motet.core.distributed.command_reclaim.fail_delivered_commands", _down)
    seat_worker._fail_abandoned_commands()  # logs, never keeps the seat from hibernating
