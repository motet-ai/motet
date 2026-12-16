"""
Motet - User Grant Bundle Binding Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    Every hop into a bundle seat narrows the grant to that seat's bundle and
    binds it to the seat's lease; out of a bundle seat the grant is re-bound
    to the target seat, keeping its narrowing; a grant narrowed to one bundle
    never travels to another and is dropped instead. A bundle seat accepts
    only a grant narrowed to its bundle and bound to it, and the vault holds
    a bundle seat's lease to the same when it resolves for a user.

Dependencies:
    - motet.core.security.user_grant_dispatch: target_binding, bind_for_target
    - motet.core.security.user_grant_check: acceptance and resolve outcomes
    - SeatRegistry over MemorySeatStore: the target seats and their leases

Usage:
    pytest tests/unit/core/security/test_user_grant_bundle_binding.py -q

Notes:
    - The whole-fleet (minting) path runs in-process with a generated key
      ring; the seat path's exchange call is recorded.
"""

from __future__ import annotations

from typing import Any, Dict, List

import pytest

from motet.core.commands.builtin.tool import tool_execution
from motet.core.commands.command_data_classes import ToolExecutionData
from motet.core.distributed.seats import registry as sr
from motet.core.security import user_grant_check as check
from motet.core.security import user_grant_dispatch as dispatch
from motet.core.security.user_grant_token import unverified_claims
from motet.core.security.user_grants import GrantKeyRing, lease_confirmation, mint_user_grant

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _revocations(monkeypatch: pytest.MonkeyPatch):
    from tests.fixtures.memory_redis import MemoryRedis, mark_records_whole

    store = mark_records_whole(MemoryRedis())
    monkeypatch.setattr("motet.core.security.user_grant_revocations._redis", lambda: store)
    dispatch._BOUND.clear()


@pytest.fixture()
def ring(monkeypatch: pytest.MonkeyPatch) -> GrantKeyRing:
    ring = GrantKeyRing.generate()
    monkeypatch.setattr("motet.core.security.user_grant_keys.verifier_jwks", lambda: ring.jwks())
    monkeypatch.setattr("motet.core.security.user_grant_keys.grant_key_ring", lambda: ring)
    monkeypatch.setenv("MOTET_USER_GRANT_MODE", "enforce")
    monkeypatch.delenv("MOTET_VAULT_AUTH_TOKEN", raising=False)
    monkeypatch.setattr("motet.core.tenancy.tenant_domains.tenant_user_grant_mode", lambda tid: None)
    return ring


@pytest.fixture()
def leases() -> Dict[str, str]:
    registry = sr.SeatRegistry(sr.MemorySeatStore())
    out = {}
    for seat_id, role, tenant, fields in (
        ("bundle_sales", "bundle", "acme", {"bundle_id": "sales"}),
        ("bundle_crm", "bundle", "acme", {"bundle_id": "crm"}),
        ("core_w1", "worker", "acme", None),
        ("bundle_globex", "bundle", "globex", {"bundle_id": "sales"}),
    ):
        registry.record_start(seat_id, role=role, tenant_id=tenant, host_id="h1", fields=fields)
        out[seat_id] = registry.issue_lease(seat_id)
    sr.set_seat_registry(registry)
    yield out
    sr.set_seat_registry(None)


def _command(ring: GrantKeyRing, **grant: Any):
    command = tool_execution(task_id="t1", tenant_id="acme", principal_id="u1",
                             data=ToolExecutionData(tool_name="sales.report", parameters={}))
    command.distributed_context.user_grant = mint_user_grant(
        ring, **{"tenant_id": "acme", "principal_id": "u1", "root": command.command_id, **grant})
    return command


def _claims(command) -> Dict[str, Any]:
    return unverified_claims(command.distributed_context.user_grant)


def _as_platform(monkeypatch) -> None:
    monkeypatch.setattr("motet.core.workers.worker_assignment.serves_whole_fleet", lambda: True)


def test_into_a_bundle_seat_the_grant_is_narrowed_and_bound(ring, leases, monkeypatch) -> None:
    _as_platform(monkeypatch)
    command = _command(ring)
    dispatch.bind_for_target(command, "bundle_sales")
    claims = _claims(command)
    assert claims["bundle"] == "sales" and claims["cnf"] == lease_confirmation(leases["bundle_sales"])


def test_a_grant_narrowed_to_one_bundle_never_travels_to_another(ring, leases, monkeypatch) -> None:
    _as_platform(monkeypatch)
    command = _command(ring, bundle="sales", cnf=lease_confirmation(leases["bundle_sales"]))
    dispatch.bind_for_target(command, "bundle_crm")
    assert command.distributed_context.user_grant is None  # dropped: an enforcing check refuses the command
    command = _command(ring)
    dispatch.bind_for_target(command, "bundle_globex")  # another tenant's seat
    assert command.distributed_context.user_grant is None


def test_out_of_a_bundle_seat_the_grant_is_rebound_keeping_its_narrowing(ring, leases, monkeypatch) -> None:
    _as_platform(monkeypatch)
    command = _command(ring, bundle="sales", cnf=lease_confirmation(leases["bundle_sales"]))
    dispatch.bind_for_target(command, "core_w1")
    claims = _claims(command)
    assert claims["bundle"] == "sales" and claims["cnf"] == lease_confirmation(leases["core_w1"])
    command = _command(ring, bundle="sales", cnf=lease_confirmation(leases["bundle_sales"]))
    dispatch.bind_for_target(command, "platform_a")  # no lease: unbound, still narrowed
    claims = _claims(command)
    assert claims["bundle"] == "sales" and not claims.get("cnf")


def test_a_plain_grant_to_a_worker_seat_is_left_as_it_is(ring, leases, monkeypatch) -> None:
    _as_platform(monkeypatch)
    command = _command(ring)
    before = command.distributed_context.user_grant
    dispatch.bind_for_target(command, "core_w1")
    assert command.distributed_context.user_grant is before


def test_a_seat_asks_the_exchange_once_per_grant_and_target(ring, leases, monkeypatch) -> None:
    monkeypatch.setattr("motet.core.workers.worker_assignment.serves_whole_fleet", lambda: False)
    monkeypatch.setattr(dispatch, "_target_is_bundle_seat", lambda target: target.startswith("bundle_"))
    asked: List[str] = []
    narrowed = mint_user_grant(ring, tenant_id="acme", principal_id="u1", root="r", bundle="sales",
                               cnf=lease_confirmation(leases["bundle_sales"]))
    monkeypatch.setattr(dispatch, "_exchange_on_seat", lambda grant, **kw: asked.append(kw["target_seat_id"]) or narrowed)
    first, second = _command(ring), _command(ring)
    second.distributed_context.user_grant = first.distributed_context.user_grant  # the same inherited grant
    dispatch.bind_for_target(first, "bundle_sales")
    dispatch.bind_for_target(second, "bundle_sales")
    assert asked == ["bundle_sales"] and first.distributed_context.user_grant is narrowed is second.distributed_context.user_grant
    plain = _command(ring)
    dispatch.bind_for_target(plain, "core_w1")  # a plain grant to a worker seat: no exchange
    assert asked == ["bundle_sales"]


def test_a_seat_that_cannot_read_the_targets_roster_row_drops_the_grant(ring, leases, monkeypatch) -> None:
    """A roster read error never sends the plain, wider grant to what may be a bundle seat."""
    monkeypatch.setattr("motet.core.workers.worker_assignment.serves_whole_fleet", lambda: False)

    class _BrokenReadiness:
        def get_worker_info(self, worker_id: str) -> Any:
            raise ConnectionError("roster unreadable")

    monkeypatch.setattr("motet.core.distributed.worker_readiness.get_readiness_service", lambda: _BrokenReadiness())
    exchanged: List[str] = []
    monkeypatch.setattr(dispatch, "_exchange_on_seat", lambda grant, **kw: exchanged.append(kw["target_seat_id"]))
    command = _command(ring)
    dispatch.bind_for_target(command, "bundle_sales")
    assert command.distributed_context.user_grant is None and exchanged == []


def test_a_bundle_seat_accepts_only_a_grant_narrowed_to_it_and_bound(ring, leases, monkeypatch) -> None:
    monkeypatch.setenv("MOTET_WORKER_BUNDLE_ID", "sales")
    monkeypatch.setenv("MOTET_VAULT_AUTH_TOKEN", leases["bundle_sales"])
    bound = lease_confirmation(leases["bundle_sales"])
    assert check.grant_outcome(_command(ring, bundle="sales", cnf=bound)) == "ok"
    assert check.grant_outcome(_command(ring)) == "bundle_mismatch"
    assert check.grant_outcome(_command(ring, bundle="crm", cnf=bound)) == "bundle_mismatch"
    assert check.grant_outcome(_command(ring, bundle="sales")) == "unbound"


def test_the_vault_holds_a_bundle_seats_lease_to_a_narrowed_bound_grant(ring, leases) -> None:
    bound = lease_confirmation(leases["bundle_sales"])
    narrowed = mint_user_grant(ring, tenant_id="acme", principal_id="u1", root="r", bundle="sales", cnf=bound).reveal()
    plain = mint_user_grant(ring, tenant_id="acme", principal_id="u1", root="r").reveal()
    outcome = lambda grant: check.resolve_grant_outcome(grant, tenant_id="acme", principal_id="u1",  # noqa: E731
                                                        lease_hash=bound, bundle_id="sales")
    assert outcome(narrowed) == "ok" and outcome(plain) == "bundle_mismatch"


def test_the_seats_rebound_grants_do_not_pile_up(ring, monkeypatch) -> None:
    """A seat keeps rebound grants only while they have time left."""
    fresh = mint_user_grant(ring, tenant_id="acme", principal_id="u1", root="r")
    dispatch._BOUND[("old-jti", "bundle_sales")] = fresh
    monkeypatch.setattr("motet.core.security.user_grant_token.needs_refresh", lambda grant: grant is fresh)
    newer = mint_user_grant(ring, tenant_id="acme", principal_id="u1", root="r2")
    dispatch._remember_bound(("new-jti", "bundle_sales"), newer)
    assert list(dispatch._BOUND) == [("new-jti", "bundle_sales")]



def test_a_grant_travels_to_a_bundle_the_caller_declares_in_depends_on(ring, leases, monkeypatch) -> None:
    """A bundle calls another hosted bundle's command as the user only when its manifest names it."""
    from tests.fixtures.bundle_installs import install_bundle
    from tests.fixtures.memory_redis import MemoryRedis

    _as_platform(monkeypatch)
    redis = MemoryRedis()
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", lambda *a, **k: redis)
    install_bundle(redis, "sales", "v1", tenants=["acme"], hosted=True, catalog={"depends_on": ["crm"]})
    install_bundle(redis, "crm", "v1", tenants=["acme"], hosted=True, catalog={"depends_on": []})

    # sales declares crm: its grant is re-narrowed to crm and bound to crm's seat.
    command = _command(ring, bundle="sales", cnf=lease_confirmation(leases["bundle_sales"]))
    dispatch.bind_for_target(command, "bundle_crm")
    claims = _claims(command)
    assert claims["bundle"] == "crm" and claims["cnf"] == lease_confirmation(leases["bundle_crm"])
    # crm declares nothing: its grant does not travel back to sales.
    command = _command(ring, bundle="crm", cnf=lease_confirmation(leases["bundle_crm"]))
    dispatch.bind_for_target(command, "bundle_sales")
    assert command.distributed_context.user_grant is None
    # The declaration is the installed package's, not the caller's word: no install, no travel.
    redis2 = MemoryRedis()
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", lambda *a, **k: redis2)
    command = _command(ring, bundle="sales", cnf=lease_confirmation(leases["bundle_sales"]))
    dispatch.bind_for_target(command, "bundle_crm")
    assert command.distributed_context.user_grant is None
    assert dispatch.declares_dependency("acme", "sales", "crm") is False
