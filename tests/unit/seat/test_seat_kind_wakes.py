"""
Motet - Media and Device Broker Seat Wake Tests (guest)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-06

Description:
    A Firecracker media or device broker seat takes its worker kind and
    tenant from each wake payload (``worker_assignment.adopt_seat_kind``)
    and serves only its component. A device broker's wake also sets the
    relays it dials and is refused without one; its broker starts on the
    listen loop and stops before the snapshot, and on any other seat those
    two hooks do nothing. ``entry._apply_seat`` sends each kind to its own
    wake.

Dependencies:
    - pytest: test runner
    - motet.core.seat.media / device_broker / entry
    - motet.core.workers.worker_assignment, components

Usage:
    pytest tests/unit/seat/test_seat_kind_wakes.py -q

Notes:
    - The worker context cache is faked; the seat conftest restores the
      environment and the assignment after each test.
"""

from __future__ import annotations

import os
from typing import Any, Dict, List

import pytest

from motet.core.devices import broker as device_broker_mod
from motet.core.seat import device_broker as seat_broker
from motet.core.seat import entry
from motet.core.seat import media as seat_media
from motet.core.workers import components as c
from motet.core.workers import worker_assignment as wa


@pytest.fixture(autouse=True)
def _blank_seat(monkeypatch: pytest.MonkeyPatch) -> Dict[str, Any]:
    monkeypatch.delenv(c.ENV_WORKER_KIND, raising=False)
    monkeypatch.delenv(wa.ENV_ASSIGNED_TENANT, raising=False)
    monkeypatch.delenv(device_broker_mod.ENV_DEVICE_RELAYS, raising=False)
    monkeypatch.setenv(wa.ENV_BLANK_POOL, "1")
    monkeypatch.setattr(wa, "_assignment", wa.ASSIGNMENT_UNASSIGNED)
    ctx: Dict[str, Any] = {"serves": [], "implements": ["runtime"]}
    monkeypatch.setattr("motet.core.workers.tasks._worker_context_cache", {os.getpid(): ctx})
    return ctx


def test_a_media_wake_takes_its_kind_and_tenant(monkeypatch: pytest.MonkeyPatch, _blank_seat: Dict[str, Any]) -> None:
    monkeypatch.setenv(c.ENV_IMAGE_TARGET, "media")
    assert seat_media.apply_media_wake({"worker_kind": "media", "assigned_tenant_id": "acme"}) == {
        "tenant_id": "acme", "worker_kind": "media"}
    assert os.environ[c.ENV_WORKER_KIND] == "media" and wa.get_worker_assignment() == "acme"
    assert _blank_seat["serves"] == [c.MEDIA]


def test_a_device_broker_wake_takes_its_kind_tenant_and_relays(
    monkeypatch: pytest.MonkeyPatch, _blank_seat: Dict[str, Any]
) -> None:
    monkeypatch.setenv(c.ENV_IMAGE_TARGET, "worker-base")
    payload = {"worker_kind": "device_broker", "assigned_tenant_id": "acme", "device_relays": "10.99.0.1:6394"}
    assert seat_broker.apply_device_broker_wake(payload)["device_relays"] == "10.99.0.1:6394"
    assert os.environ[c.ENV_WORKER_KIND] == "device_broker" and wa.get_worker_assignment() == "acme"
    assert device_broker_mod.relay_addresses() == [("10.99.0.1", 6394)]
    assert _blank_seat["serves"] == [c.DEVICE]


@pytest.mark.parametrize("payload, refusal", [
    ({"worker_kind": "media", "assigned_tenant_id": "acme", "device_relays": "h:6394"}, "names worker kind 'media'"),
    ({"worker_kind": "device_broker", "device_relays": "h:6394"}, "names no tenant"),
    ({"worker_kind": "device_broker", "assigned_tenant_id": "acme"}, "names no device relay"),
], ids=["another kind", "no tenant", "no relay"])
def test_a_device_broker_wake_is_refused_without_what_it_needs(payload: Dict[str, Any], refusal: str) -> None:
    with pytest.raises(RuntimeError, match=refusal):
        seat_broker.apply_device_broker_wake(payload)
    assert c.ENV_WORKER_KIND not in os.environ


def test_apply_seat_sends_each_kind_to_its_own_wake(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: List[str] = []
    monkeypatch.setattr(seat_media, "apply_media_wake", lambda payload: seen.append("media"))
    monkeypatch.setattr(seat_broker, "apply_device_broker_wake", lambda payload: seen.append("device_broker"))
    monkeypatch.setattr(entry, "_apply_lifecycle_stamps", lambda payload: ("", "", "", None))
    for kind in ("media", "device_broker"):
        entry._apply_seat({"seat_id": f"{kind}_1", "worker_kind": kind, "assigned_tenant_id": "acme"})
    assert seen == ["media", "device_broker"]


async def test_the_broker_runs_only_on_a_device_broker_seat(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: List[str] = []

    async def start() -> None:
        calls.append("start")

    async def stop() -> None:
        calls.append("stop")

    monkeypatch.setattr(device_broker_mod, "start_device_broker", start)
    monkeypatch.setattr(device_broker_mod, "stop_device_broker", stop)
    await seat_broker.start_on_listen()
    await seat_broker.stop_before_snapshot()
    assert calls == []
    monkeypatch.setenv(c.ENV_WORKER_KIND, c.KIND_DEVICE_BROKER)
    await seat_broker.start_on_listen()
    await seat_broker.stop_before_snapshot()
    assert calls == ["start", "stop"]
