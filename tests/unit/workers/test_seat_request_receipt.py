"""
Motet - Seat Request Receipt Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-20

Description:
    A worker that serves the whole fleet runs only seat requests from a
    seat's stamped entry; workers of one tenant and unstamped entries are
    unaffected. ``core.worker_lifecycle`` acts for the platform, or for a
    product tenant only on that tenant's workers.

Dependencies:
    - motet.core.workers.command_tasks._seat_request_refusal
    - motet.core.distributed.dispatch_stamp: the stamp the gateway writes

Usage:
    pytest tests/unit/workers/test_seat_request_receipt.py -q

Notes:
    - The stamp is set through ``set_current_stamp`` and reset after each test.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from motet.core.distributed import dispatch_stamp
from motet.core.distributed.dispatch_stamp import DispatchStamp
from motet.core.workers import command_tasks


@pytest.fixture
def stamped(monkeypatch: pytest.MonkeyPatch):
    def _set(tenant: str = "beta", seat: str = "core_b1", role: str = "worker") -> None:
        from motet.core.tenancy import caller

        stamp = DispatchStamp(tenant_id=tenant, seat_id=seat, role=role)
        monkeypatch.setattr(dispatch_stamp, "current_stamp", lambda: stamp)
        monkeypatch.setattr(caller, "current_stamp", lambda: stamp)  # imported by name there

    return _set


def _command(command_type: str) -> SimpleNamespace:
    return SimpleNamespace(get_command_type=lambda: command_type, command_type=command_type)


def _fleet(monkeypatch: pytest.MonkeyPatch, whole: bool) -> None:
    from motet.core.workers import worker_assignment

    monkeypatch.setattr(worker_assignment, "serves_whole_fleet", lambda: whole)


def test_a_fleet_worker_runs_only_seat_requests_from_a_seat(stamped, monkeypatch: pytest.MonkeyPatch) -> None:
    _fleet(monkeypatch, True)
    stamped()
    assert command_tasks._seat_request_refusal(_command("core.ensure_tenant_seat")) == ""
    assert command_tasks._seat_request_refusal(_command("core.ensure_bundle_seat")) == ""
    for other in ("core.worker_lifecycle", "core.claim_tenant_worker", "core.publish_bundle", ""):
        reason = command_tasks._seat_request_refusal(_command(other))
        assert "may ask this worker only for seat requests" in reason and "core_b1" in reason


def test_unstamped_entries_and_tenant_workers_are_not_affected(stamped, monkeypatch: pytest.MonkeyPatch) -> None:
    _fleet(monkeypatch, True)
    monkeypatch.setattr(dispatch_stamp, "current_stamp", lambda: None)
    assert command_tasks._seat_request_refusal(_command("core.worker_lifecycle")) == ""
    _fleet(monkeypatch, False)
    stamped()
    assert command_tasks._seat_request_refusal(_command("core.agent_turn")) == ""


def test_worker_lifecycle_acts_for_the_platform_or_on_the_callers_own_workers(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.commands.builtin import worker_lifecycle as wl
    from motet.core.distributed import worker_tenancy

    monkeypatch.setattr(dispatch_stamp, "current_stamp", lambda: None)
    monkeypatch.setattr(worker_tenancy, "product_tenants", lambda ids: {i: ("acme" if i == "core_a1" else "beta") for i in ids})
    wl._require_lifecycle_caller(SimpleNamespace(tenant_id="platform"), "core_b9")
    wl._require_lifecycle_caller(SimpleNamespace(tenant_id="acme"), "core_a1")
    with pytest.raises(PermissionError, match="does not serve tenant 'acme'"):
        wl._require_lifecycle_caller(SimpleNamespace(tenant_id="acme"), "core_b9")


def test_worker_lifecycle_refuses_a_seat(stamped) -> None:
    from motet.core.commands.builtin import worker_lifecycle as wl

    stamped(tenant="acme")
    with pytest.raises(PermissionError, match="seat 'core_b1' cannot send it"):
        wl._require_lifecycle_caller(SimpleNamespace(tenant_id="acme"), "core_a1")
