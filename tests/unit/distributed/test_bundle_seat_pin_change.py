"""
Motet - Bundle Seat Pin Change Unit Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-08

Description:
    A hosted bundle's Firecracker seat follows its pin. A start on the same
    packages disk keeps the running seat (a code-only release reloads in
    place); a start on another disk re-mints the seat, running or parked:
    terminated where it runs, its warm snapshot dropped, its record, lease
    and roster row retired, its in-flight calls failed, then started on the
    new disk under a fresh lease. The host's ``bundle_changed`` refusal
    re-mints it the same way, and the fleet re-mints before it places the
    start. A bundle seat that knows its disk refuses to load a version
    pinned to another. A kept workspace follows its bundle's exec image the
    same way: a running one on another bundle disk is released (its volume
    kept) and started on the new disk.

Dependencies:
    - motet.core.distributed.seats.backends_firecracker: start_bundle_seat, re-mint helpers
    - motet.core.distributed.seats.backends_fleet: the fleet's start_bundle_seat
    - motet.core.bundles.hosting / bundle_reload: the seat's packages disk check

Usage:
    pytest tests/unit/distributed/test_bundle_seat_pin_change.py -q

Notes:
    - The host agent is a fake ``portal_request`` that records every
      /lifecycle body and answers by action from a queue.
    - The seat registry is in memory; the roster and the lost-command
      failure are recorded, not run.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, List

import httpx
import pytest

import motet.core.distributed.seats.backends_firecracker as fc_mod
from motet.core.bundles.hosting import bundle_packages_disk_name
from motet.core.distributed.seats.backends_firecracker import FirecrackerSeatBackend
from motet.core.distributed.seats.backends import SeatStart

IMAGE = "reg.example/motet-bundle-worker-sales@sha256:" + "a" * 64
NEW_IMAGE = "reg.example/motet-bundle-worker-sales@sha256:" + "b" * 64


class _FakeResponse:
    def __init__(self, payload: Dict[str, Any], status_code: int = 200) -> None:
        self._payload = payload
        self.status_code = status_code
        self.content = b"x"
        self.text = str(payload)

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise httpx.HTTPStatusError("error", request=httpx.Request("POST", "http://agent/lifecycle"),
                                        response=httpx.Response(self.status_code, text=self.text))

    def json(self) -> Dict[str, Any]:
        return self._payload


@pytest.fixture(autouse=True)
def seat_registry(monkeypatch):
    from motet.core.distributed.seats import registry as sr

    monkeypatch.setenv("MOTET_LIFECYCLE_FC_BASE_URL", "http://kvm:9400")
    registry = sr.SeatRegistry(sr.MemorySeatStore())
    sr.set_seat_registry(registry)
    yield registry
    sr.set_seat_registry(None)


@pytest.fixture()
def host(monkeypatch) -> Dict[str, Any]:
    """A host agent recording every /lifecycle body, answering by action (``answers[action]``, queued)."""
    state: Dict[str, Any] = {"calls": [], "answers": {}, "rows_removed": [], "lost": []}

    def _fake_request(method: str, url: str, **kwargs: Any) -> _FakeResponse:
        payload = dict(kwargs.get("json") or {})
        payload.pop("grant_mode", None)
        state["seat_config"] = payload.pop("seat_config", None)
        if url.endswith("/shelf"):
            return _FakeResponse({"success": True, "vault_mode": "lease"})
        state["calls"].append(payload)
        queued = state["answers"].get(payload.get("action")) or []
        return _FakeResponse(dict(queued.pop(0)) if queued else {"success": True})

    class _Readiness:
        def remove_worker(self, worker_id: str) -> None:
            state["rows_removed"].append(worker_id)

    import motet.core.distributed.seats.registry_hooks as hooks
    import motet.core.distributed.worker_readiness as readiness

    monkeypatch.setattr(fc_mod, "portal_request", _fake_request)
    monkeypatch.setattr(readiness, "get_readiness_service", lambda: _Readiness())
    monkeypatch.setattr(hooks, "_fail_lost_commands",
                        lambda ids, delivered_only: state["lost"].append((sorted(ids), delivered_only)))
    return state


def _backend() -> FirecrackerSeatBackend:
    backend = FirecrackerSeatBackend("http://kvm:9400")
    backend.registry_host_id = "fc-host-1"
    return backend


def _actions(host: Dict[str, Any]) -> List[str]:
    return [c["action"] for c in host["calls"]]


def test_a_code_only_release_keeps_the_running_seat(host, seat_registry) -> None:
    backend = _backend()
    backend.start_seat(SeatStart(role="bundle", seat_id="bundle_1", tenant_id="acme", options={"bundle_id": "sales", "image_ref": IMAGE, "namespace": "sales"}))
    host["calls"].clear()
    host["answers"]["start"] = [{"success": True, "note": "already_running"}]

    result = backend.start_seat(SeatStart(role="bundle", seat_id="bundle_1", tenant_id="acme", options={"bundle_id": "sales", "image_ref": IMAGE, "namespace": "sales"}))

    assert result["success"] and result["note"] == "already_running" and "reminted" not in result
    assert _actions(host) == ["start"]  # no stop, no forget: the seat reloads in place
    assert "vault_lease" not in host["calls"][0]  # the running guest keeps its lease
    assert host["rows_removed"] == [] and host["lost"] == []


def _sales(size_class: str = "") -> SeatStart:
    options = {"bundle_id": "sales", "image_ref": IMAGE, "namespace": "sales"}
    return SeatStart(role="bundle", seat_id="bundle_1", tenant_id="acme",
                     options={**options, **({"size_class": size_class} if size_class else {})})


def test_a_start_names_its_class_and_gives_the_bundle_process_that_classs_memory(host, seat_registry) -> None:
    host["answers"]["start"] = [{"success": True, "size_class": "large", "mem_mib": 2048}]
    _backend().start_seat(_sales("large"))
    assert host["calls"][0]["size_class"] == "large"
    assert host["seat_config"]["bundle_process_memory_mib"] == 1536  # 2 GiB less the runtime's 512 MiB
    assert seat_registry.get("bundle_1").size_class == "large"


def test_a_seat_of_another_class_is_reminted_on_the_new_classs_golden(host, seat_registry) -> None:
    backend = _backend()
    host["answers"]["start"] = [{"success": True, "size_class": "medium"}, {"success": True, "size_class": "large"}]
    backend.start_seat(_sales("medium"))
    host["calls"].clear()

    result = backend.start_seat(_sales("large"))

    assert result["success"] and result["reminted"] == "class_changed"
    stop, start = host["calls"]
    assert stop["action"] == "stop" and start["action"] == "start" and start["size_class"] == "large"
    assert seat_registry.get("bundle_1").size_class == "large"
    # The same class, or a start that names none: the seat stands.
    host["calls"].clear()
    host["answers"]["start"] = [{"success": True, "note": "already_running"}] * 2
    assert "reminted" not in backend.start_seat(_sales("large")) and "reminted" not in backend.start_seat(_sales())
    assert _actions(host) == ["start", "start"]


def test_a_running_seat_on_another_pin_is_terminated_and_started_on_the_new_disk(host, seat_registry) -> None:
    """dev-ovh 2026-10-12: the running seat answered already_running and imported the old packages."""
    backend = _backend()
    backend.start_seat(SeatStart(role="bundle", seat_id="bundle_1", tenant_id="acme", options={"bundle_id": "sales", "image_ref": IMAGE, "namespace": "sales"}))
    old_lease = seat_registry.get("bundle_1").lease_hash
    host["calls"].clear()

    result = backend.start_seat(SeatStart(role="bundle", seat_id="bundle_1", tenant_id="acme", options={"bundle_id": "sales", "image_ref": NEW_IMAGE, "namespace": "sales"}))

    assert result["success"] and result["reminted"] == "image_changed"
    stop, start = host["calls"]
    assert stop == {"seat_id": "bundle_1", "action": "stop", "timeout_seconds": 30}  # terminated, not hibernated
    assert start["action"] == "start" and start["bundle"] == bundle_packages_disk_name(NEW_IMAGE)
    assert seat_registry.verify_lease(start["vault_lease"]).bundle_id == "sales"  # a fresh lease for a fresh seat
    record = seat_registry.get("bundle_1")
    assert record.lease_hash != old_lease
    assert record.fields["image_ref"] == NEW_IMAGE and record.fields["bundle_disk"] == bundle_packages_disk_name(NEW_IMAGE)
    # Its calls in flight end with it at once; the ensure waits for the new seat's row.
    assert host["lost"] == [(["bundle_1"], True)]
    assert host["rows_removed"] == ["bundle_1"]


def test_a_parked_seat_on_another_pin_loses_its_warm_snapshot(host, seat_registry, monkeypatch) -> None:
    backend = _backend()
    backend.start_seat(SeatStart(role="bundle", seat_id="bundle_1", tenant_id="acme", options={"bundle_id": "sales", "image_ref": IMAGE, "namespace": "sales"}))
    host["answers"]["stop"] = [{"success": True, "snapshot_id": "bundle-bundle_1-1726400000"}]
    backend.hibernate_seat("bundle_1", "acme")
    assert seat_registry.get("bundle_1").state == "hibernated"
    forgotten: List[str] = []
    monkeypatch.setattr(backend, "forget_snapshot", lambda sid, volume_id="", **_: forgotten.append(sid) or {"success": True})
    host["calls"].clear()
    host["answers"]["stop"] = [{"success": True, "note": "not_running"}]

    result = backend.start_seat(SeatStart(role="bundle", seat_id="bundle_1", tenant_id="acme", snapshot_hint="bundle-bundle_1-1726400000", options={"bundle_id": "sales", "image_ref": NEW_IMAGE, "namespace": "sales"}))

    assert result["success"] and result["reminted"] == "image_changed"
    assert forgotten == ["bundle-bundle_1-1726400000"]  # never restored onto the new pin
    start = host["calls"][-1]
    assert start["action"] == "start" and "snapshot_hint" not in start and start["vault_lease"]
    assert host["lost"] == []  # a parked seat had nothing in flight


def test_the_host_refusing_a_running_seat_on_another_disk_re_mints_it(host, seat_registry) -> None:
    """The record can be wrong or gone; the host knows what the running guest binds."""
    backend = _backend()
    host["answers"]["start"] = [
        {"success": False, "note": "bundle_changed", "bundle": bundle_packages_disk_name(IMAGE), "error": "another disk"},
        {"success": True},
    ]

    result = backend.start_seat(SeatStart(role="bundle", seat_id="bundle_1", tenant_id="acme", options={"bundle_id": "sales", "image_ref": NEW_IMAGE, "namespace": "sales"}))

    assert result["success"] and result["reminted"] == "host_disk_changed"
    assert _actions(host) == ["start", "stop", "start"]
    assert host["calls"][-1]["vault_lease"] and host["calls"][-1]["bundle"] == bundle_packages_disk_name(NEW_IMAGE)
    assert host["rows_removed"] == ["bundle_1"]


def test_a_seat_that_cannot_be_stopped_is_not_started_again(host, seat_registry) -> None:
    backend = _backend()
    backend.start_seat(SeatStart(role="bundle", seat_id="bundle_1", tenant_id="acme", options={"bundle_id": "sales", "image_ref": IMAGE, "namespace": "sales"}))
    host["calls"].clear()
    host["answers"]["stop"] = [{"success": False, "error": "agent busy"}]

    result = backend.start_seat(SeatStart(role="bundle", seat_id="bundle_1", tenant_id="acme", options={"bundle_id": "sales", "image_ref": NEW_IMAGE, "namespace": "sales"}))

    assert not result["success"] and result["note"] == "remint_failed" and "agent busy" in result["error"]
    assert _actions(host) == ["stop"]
    assert seat_registry.get("bundle_1").fields["image_ref"] == IMAGE


def test_a_host_backend_leaves_a_seat_on_another_host_to_the_fleet(host, seat_registry) -> None:
    other = FirecrackerSeatBackend("http://kvm:9400")
    other.registry_host_id = "fc-host-2"
    _backend().start_seat(SeatStart(role="bundle", seat_id="bundle_1", tenant_id="acme", options={"bundle_id": "sales", "image_ref": IMAGE, "namespace": "sales"}))
    host["calls"].clear()

    assert fc_mod.remint_bundle_seat_on_new_pin(other, "bundle_1", "acme", bundle_packages_disk_name(NEW_IMAGE),
                                                host_id="fc-host-2") is None
    assert host["calls"] == []


def test_the_fleet_re_mints_on_the_seats_host_before_it_places_the_start(seat_registry, monkeypatch) -> None:
    from motet.core.distributed.seats.backends_fleet import FirecrackerSeatFleet

    seat_registry.record_start("bundle_1", role="bundle", tenant_id="acme", host_id="fc-host-1",
                               fields={"bundle_id": "sales", "image_ref": IMAGE, "bundle_disk": bundle_packages_disk_name(IMAGE)})
    order: List[str] = []
    fleet = FirecrackerSeatFleet.__new__(FirecrackerSeatFleet)
    monkeypatch.setattr(fleet, "_registry", lambda: seat_registry, raising=False)
    monkeypatch.setattr(fleet, "discard_seat", lambda seat_id, volume_id="": order.append("retire") or {
        "success": True, "stop": {"success": True}, "snapshot_id": "", "snapshot_forgotten": False}, raising=False)
    monkeypatch.setattr(fleet, "_candidates", lambda *a, **k: [], raising=False)
    monkeypatch.setattr(fleet, "_start_placed", lambda *a, **k: (order.append("start") or {"success": True}, "fc-host-1"),
                        raising=False)
    monkeypatch.setattr(fleet, "_backends", {}, raising=False)
    import motet.core.distributed.seats.registry_hooks as hooks
    import motet.core.distributed.worker_readiness as readiness

    monkeypatch.setattr(hooks, "_fail_lost_commands", lambda ids, delivered_only: None)
    monkeypatch.setattr(readiness, "get_readiness_service", lambda: SimpleNamespace(remove_worker=lambda w: None))

    result = fleet.start_seat(SeatStart(role="bundle", seat_id="bundle_1", tenant_id="acme", options={"bundle_id": "sales", "image_ref": NEW_IMAGE, "namespace": "sales"}))

    assert order == ["retire", "start"] and result["reminted"] == "image_changed"


class TestSeatPackagesDiskCheck:
    """A Firecracker bundle seat loads only versions pinned to the disk it was started on."""

    def test_a_version_on_the_seats_disk_loads(self) -> None:
        from motet.core.bundles.hosting import packages_disk_refusal

        catalog = {"exec": {"worker_image_ref": IMAGE}}
        assert packages_disk_refusal(catalog, bundle_packages_disk_name(IMAGE)) == ""
        assert packages_disk_refusal(catalog, "") == ""  # a seat that knows no disk is not checked
        assert packages_disk_refusal({}, bundle_packages_disk_name(IMAGE)) == ""

    def test_a_version_pinned_to_another_image_is_refused(self) -> None:
        from motet.core.bundles.hosting import packages_disk_refusal

        refusal = packages_disk_refusal({"exec": {"worker_image_ref": NEW_IMAGE}}, bundle_packages_disk_name(IMAGE))
        assert bundle_packages_disk_name(NEW_IMAGE) in refusal and "started again" in refusal

    def test_the_seat_load_refuses_before_the_tree_is_touched(self, monkeypatch, tmp_path) -> None:
        import motet.core.bundles.bundle_reload as reload_mod
        from motet.core.bundles import bundle_registry as registry
        from motet.core.bundles.hosting import ENV_PACKAGES_DISK, LOAD_SEAT

        monkeypatch.setenv(ENV_PACKAGES_DISK, bundle_packages_disk_name(IMAGE))
        monkeypatch.setattr(reload_mod, "bundle_load_mode", lambda bundle_id, owner=None: LOAD_SEAT)
        monkeypatch.setattr(reload_mod, "PLUGIN_ROOT", tmp_path)
        monkeypatch.setattr(registry, "get_package", lambda client, owner, name, version: SimpleNamespace(
            catalog={"exec": {"worker_image_ref": NEW_IMAGE}}))
        (tmp_path / "sales").mkdir()
        (tmp_path / "sales" / ".bundle_version").write_text("v1")

        with pytest.raises(reload_mod.BundleLoadRefused, match="started again on the new pin"):
            reload_mod._bring_up(object(), "sales", {"bundle_version": "v2", "owner": "acme"})
        assert (tmp_path / "sales" / ".bundle_version").read_text() == "v1"  # it keeps the version it holds


# --- a kept workspace follows its bundle's exec image ---

EXEC = "localhost:5050/motet-bundle-exec-demo@sha256:" + "c" * 64
NEW_EXEC = "localhost:5050/motet-bundle-exec-demo@sha256:" + "d" * 64


def _workspace(image: str, *, call_id: str = "") -> SeatStart:
    from motet.core.bundles.hosting import bundle_disk_name

    return SeatStart(role="workspace", seat_id="workspace_1", tenant_id="acme", options={
        "image_stack": "python-minimal", "volume_id": "ws-acme-1", "workspace_key": "wk-1", "owner_seat_id": "core_1",
        "conversation_id": "conv-1", "bundle_id": "demo", "skill_name": "pdf", "bundle_disk": bundle_disk_name(image),
        "oci_image_ref": image, "call_id": call_id,
    })


def test_a_running_workspace_on_another_exec_image_is_released_and_started_on_it(host, seat_registry) -> None:
    """dev-ovh 2026-10-27: a republish left the running skill workspace on the old exec image."""
    backend = _backend()
    backend.start_seat(_workspace(EXEC))
    host["calls"].clear()

    result = backend.start_seat(_workspace(NEW_EXEC))

    assert result["success"] and result["reminted"] == "image_changed"
    stop, start = host["calls"]
    assert stop == {"seat_id": "workspace_1", "action": "stop", "hibernate": True, "tenant_id": "acme"}  # volume kept
    assert start["action"] == "start" and start["bundle"] == _workspace(NEW_EXEC).options["bundle_disk"]
    assert start["volume_id"] == "ws-acme-1" and start["fresh_volume"] is False and "snapshot_hint" not in start
    assert seat_registry.get("workspace_1").fields["bundle_disk"] == _workspace(NEW_EXEC).options["bundle_disk"]


def test_a_workspace_on_the_same_image_runs_on(host, seat_registry) -> None:
    backend = _backend()
    backend.start_seat(_workspace(EXEC))
    host["calls"].clear()
    host["answers"]["start"] = [{"success": True, "note": "already_running"}]

    result = backend.start_seat(_workspace(EXEC))

    assert result["note"] == "already_running" and "reminted" not in result
    assert _actions(host) == ["start"]


def test_a_shelved_workspace_starts_on_the_new_image_without_a_release(host, seat_registry) -> None:
    """The host binds the disk at start: a workspace that is not running has nothing to release."""
    backend = _backend()
    backend.start_seat(_workspace(EXEC))
    backend.hibernate_seat("workspace_1", "acme")
    host["calls"].clear()

    result = backend.start_seat(_workspace(NEW_EXEC))

    assert result["success"] and "reminted" not in result
    assert _actions(host) == ["start"] and host["calls"][0]["bundle"] == _workspace(NEW_EXEC).options["bundle_disk"]


def test_a_workspace_that_cannot_be_released_is_not_started_on_the_old_seat(host, seat_registry) -> None:
    backend = _backend()
    backend.start_seat(_workspace(EXEC))
    host["calls"].clear()
    host["answers"]["stop"] = [{"success": False, "error": "agent busy"}]

    result = backend.start_seat(_workspace(NEW_EXEC))

    assert not result["success"] and result["note"] == "release_failed" and "agent busy" in result["error"]
    assert _actions(host) == ["stop"]


def test_a_host_backend_leaves_a_workspace_on_another_host_alone(host, seat_registry) -> None:
    other = FirecrackerSeatBackend("http://kvm:9400")
    other.registry_host_id = "fc-host-2"
    _backend().start_seat(_workspace(EXEC))
    host["calls"].clear()

    assert fc_mod.release_workspace_on_new_image(other, "workspace_1", "acme",
                                                 _workspace(NEW_EXEC).options["bundle_disk"], host_id="fc-host-2") is None
    assert host["calls"] == []
