"""
Motet - MCP Server Seats for mcp Bundle Versions Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    An MCP server seat for an mcp bundle version runs that version's own
    disk. The platform names the disk and size class from the version's
    stored catalog, and only for a tenant that installed the version or
    published it; a version with no pinned image is refused. The Firecracker
    backend sends the disk and class to the host, records the disk on the
    seat, and stops a running seat on another server before the start.

Dependencies:
    - motet.core.distributed.seats.tenant: mcp_server_version
    - motet.core.distributed.seats.backends_firecracker: FirecrackerSeatBackend
    - motet.core.bundles.bundle_registry: publishing and installing records
    - tests.fixtures.memory_redis: the registry's working store

Usage:
    pytest tests/unit/distributed/test_mcp_server_version_seats.py -q
"""

from __future__ import annotations

from typing import Any, Dict, List

import pytest

from motet.core.bundles import bundle_registry as registry
from tests.fixtures.memory_redis import MemoryRedis

pytestmark = pytest.mark.unit

PINNED = "localhost:5050/motet-mcp-weather@sha256:" + "ab" * 32
VERSION = "weather-v1"


@pytest.fixture
def redis(monkeypatch: pytest.MonkeyPatch) -> MemoryRedis:
    store = MemoryRedis()
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", lambda *a, **k: store)
    catalog = {"type": "mcp", "namespace": "weather", "mcp_servers": ["weather"],
               "server": {"exec_image": PINNED, "command": "mcp-weather", "x-seat": {"size_class": "large"}},
               "resources": {"min_size": "large"}}
    registry.publish_package(store, owner="platform", name="weather", bundle_version=VERSION, artifact_bytes=None,
                             catalog=catalog, mode=registry.MODE_HOT, available_to=["acme"])
    registry.install_package(store, tenant_id="acme", publisher="platform", name="weather", bundle_version=VERSION)
    return store


def test_a_tenant_runs_the_version_it_installed_from_that_versions_disk(redis: MemoryRedis) -> None:
    from motet.core.bundles.hosting import bundle_disk_name
    from motet.core.distributed.seats.tenant import mcp_server_version

    disk, size_class, exec_image = mcp_server_version(tenant_id="acme", service_id="weather",
                                                      bundle_publisher="platform", bundle_version=VERSION)
    # The exported disk a Firecracker seat binds, and the pinned image a Docker seat runs.
    assert disk == bundle_disk_name(PINNED) and size_class == "large" and exec_image == PINNED
    # The publisher's listing tenant lists the version at publish, before anyone installs it: the
    # operator tenant for the platform's publishes (dev-ovh 2026-10-31: refused, the listing never started).
    assert mcp_server_version(tenant_id="operator", service_id="weather", bundle_publisher="platform",
                              bundle_version=VERSION).disk == disk


def test_a_tenant_may_not_run_a_version_it_neither_installed_nor_published(redis: MemoryRedis) -> None:
    from motet.core.distributed.seats.tenant import mcp_server_version

    with pytest.raises(PermissionError, match="has not installed"):
        mcp_server_version(tenant_id="globex", service_id="weather", bundle_publisher="platform",
                                bundle_version=VERSION)
    with pytest.raises(PermissionError):  # the platform itself lists nothing: its listing tenant is the operator
        mcp_server_version(tenant_id="platform", service_id="weather", bundle_publisher="platform",
                                bundle_version=VERSION)
    with pytest.raises(PermissionError):
        mcp_server_version(tenant_id="acme", service_id="weather", bundle_publisher="platform",
                                bundle_version="weather-v2")


def test_a_version_without_a_pinned_image_is_refused(redis: MemoryRedis) -> None:
    from motet.core.distributed.seats.tenant import mcp_server_version

    registry.publish_package(redis, owner="acme", name="weather", bundle_version="draft", artifact_bytes=None,
                             catalog={"type": "mcp", "namespace": "weather", "server": {"exec_image": "weather:local"}},
                             mode=registry.MODE_HOT, available_to=["acme"])
    with pytest.raises(RuntimeError, match="pinned image"):
        mcp_server_version(tenant_id="acme", service_id="weather", bundle_publisher="acme",
                                bundle_version="draft")


def test_a_remote_servers_version_names_its_marker_not_a_disk(redis: MemoryRedis) -> None:
    from motet.core.distributed.seats.tenant import mcp_server_version

    version = "cd" * 32
    catalog = {"type": "mcp", "namespace": "linear", "mcp_servers": ["linear"],
               "server": {"transport": "remote", "remote": {"url": "https://mcp.linear.app/mcp", "auth": "key"},
                          "tools": [{"name": "list_issues", "state": "offered"}]}}
    registry.publish_package(redis, owner="acme", name="linear", bundle_version=version, artifact_bytes=None,
                             catalog=catalog, mode=registry.MODE_HOT, available_to=["acme"])
    registry.install_package(redis, tenant_id="acme", publisher="acme", name="linear", bundle_version=version)
    assert mcp_server_version(tenant_id="acme", service_id="linear", bundle_publisher="acme",
                              bundle_version=version) == (f"remote:{version}", "small", "")
    with pytest.raises(PermissionError):
        mcp_server_version(tenant_id="globex", service_id="linear", bundle_publisher="acme",
                                bundle_version=version)


class _Backend:
    """The Firecracker backend with the host request captured and the registry in memory."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from motet.core.distributed.seats import registry as sr
        from motet.core.distributed.seats.backends_firecracker import FirecrackerSeatBackend

        monkeypatch.setenv("MOTET_LIFECYCLE_FC_BASE_URL", "http://kvm:9400")
        self.registry = sr.SeatRegistry(sr.MemorySeatStore())
        monkeypatch.setattr(sr, "get_seat_registry", lambda: self.registry)
        self.backend = FirecrackerSeatBackend("http://kvm:9400")
        self.sent: List[Dict[str, Any]] = []
        self.stopped: List[str] = []
        monkeypatch.setattr(self.backend, "_request", self._request)
        monkeypatch.setattr(self.backend, "_registry", lambda: self.registry)
        monkeypatch.setattr(self.backend, "stop_seat", lambda seat_id, **k: self.stopped.append(seat_id) or {"success": True})

    def _request(self, payload: Dict[str, Any], **_: Any) -> Dict[str, Any]:
        self.sent.append(dict(payload))
        return {"success": True, "snapshot_id": "mcp-server.large-1", "link": {"host": "10.77.4.2", "port": 7788}}

    def start(self, disk: str = "", **extra: Any) -> Dict[str, Any]:
        from motet.core.distributed.seats.backends import SeatStart

        options: Dict[str, Any] = {"service_id": "weather", "instance_key": "weather:acme:default", **extra}
        if disk:
            options.update(bundle_disk=disk, size_class="large")
        return self.backend.start_seat(SeatStart(role="mcp_server", seat_id="mcp_1", tenant_id="acme", options=options))


def test_the_backend_sends_a_versions_disk_and_class_and_records_the_disk(monkeypatch: pytest.MonkeyPatch) -> None:
    fc = _Backend(monkeypatch)
    fc.start("bundle-0123abcd.sqsh")
    assert fc.sent[-1]["bundle"] == "bundle-0123abcd.sqsh" and fc.sent[-1]["size_class"] == "large"
    assert fc.registry.get("mcp_1").fields["bundle_disk"] == "bundle-0123abcd.sqsh"
    # A catalog service names no disk and sends none.
    fc.registry.record_discard("mcp_1")
    fc.start()
    assert "bundle" not in fc.sent[-1] and "bundle_disk" not in fc.registry.get("mcp_1").fields


@pytest.mark.parametrize("extra,recorded", [({}, "true"), ({"warm": True}, "true"), ({"warm": False}, "false")])
def test_the_backend_records_the_servers_warm(monkeypatch: pytest.MonkeyPatch, extra: Dict[str, Any], recorded: str) -> None:
    fc = _Backend(monkeypatch)
    fc.start("bundle-0123abcd.sqsh", **extra)
    assert fc.registry.get("mcp_1").fields["warm"] == recorded
    assert "warm" not in fc.sent[-1]  # the platform's record, not the host's


def test_a_running_seat_on_another_server_is_stopped_before_the_start(monkeypatch: pytest.MonkeyPatch) -> None:
    fc = _Backend(monkeypatch)
    fc.start("bundle-0123abcd.sqsh")
    fc.start("bundle-0123abcd.sqsh")  # the same server: nothing stopped
    assert fc.stopped == []
    fc.start("bundle-ffffeeee.sqsh")  # a new version
    assert fc.stopped == ["mcp_1"] and fc.sent[-1]["bundle"] == "bundle-ffffeeee.sqsh"
    fc.start()  # the catalog service of the same instance
    assert fc.stopped == ["mcp_1", "mcp_1"]


def test_a_seat_runs_in_the_class_the_tenants_install_chose(redis: MemoryRedis) -> None:
    from motet.core.distributed.seats.tenant import mcp_server_version

    registry.set_seat_settings(redis, "acme", "weather", {"size_class": "medium"})  # below the version's large
    assert mcp_server_version(tenant_id="acme", service_id="weather", bundle_publisher="platform",
                              bundle_version=VERSION).size_class == "large"
    catalog = {**registry.get_package(redis, "platform", "weather", VERSION).catalog,
               "resources": {"min_size": "small"}}
    registry.update_package_catalog(redis, "acme", "weather", VERSION, catalog)
    assert mcp_server_version(tenant_id="acme", service_id="weather", bundle_publisher="platform",
                              bundle_version=VERSION).size_class == "medium"


def test_a_released_seat_of_another_class_is_discarded_before_its_start(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.distributed.seats import tenant
    from motet.core.distributed.seats.registry import MemorySeatStore, SeatRegistry, set_seat_registry

    seats = SeatRegistry(MemorySeatStore())
    set_seat_registry(seats)
    seats.record_start("mcp_old", role="mcp_server", tenant_id="acme", host_id="h1", size_class="small")
    seats.record_release("mcp_old", "hibernated", snapshot_id="mcp-server-weather-i-1")
    seats.record_start("mcp_same", role="mcp_server", tenant_id="acme", host_id="h1", size_class="large")
    seats.record_release("mcp_same", "hibernated", snapshot_id="mcp-server-weather-i-2")
    seats.record_start("mcp_running", role="mcp_server", tenant_id="acme", host_id="h1", size_class="small")
    discarded: List[str] = []

    class _Backend:
        def discard_seat(self, seat_id: str, volume_id: str = "") -> Dict[str, Any]:
            discarded.append(seat_id)
            return {"success": True}

    try:
        for seat_id in ("mcp_old", "mcp_same", "mcp_running", "mcp_unknown"):
            tenant._discard_released_seat_of_another_class(_Backend(), seat_id, "acme", "large")
        tenant._discard_released_seat_of_another_class(_Backend(), "mcp_old", "acme", "")
    finally:
        set_seat_registry(None)
    assert discarded == ["mcp_old"]
