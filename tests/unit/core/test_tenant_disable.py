"""
Motet - Disabling a tenant: unit tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-30

Description:
    A tenant's ``disabled`` status is projected into ``motet:tenant:disabled``
    at its record revision (and rebuilt after a flush); the platform tenant
    cannot be disabled. While it is disabled its principals are refused at
    sign-in, its device tokens are refused, its work is refused at dispatch
    (control work addressed to the platform still runs), its seats are not
    woken, and its schedules wait; enabling it again undoes all of it. When
    the set cannot be trusted (Valkey unreadable, the projection's sentinel
    missing) the stored record answers; when that cannot be read either the
    check refuses.

Dependencies:
    - motet.core.tenancy: tenant_registry, tenant_projection, tenant_status
    - tests.fixtures.memory_redis.MemoryRedis

Usage:
    pytest tests/unit/core/test_tenant_disable.py -q

Notes:
    - One MemoryRedis backs the registry and the status reads; the status
      cache is cleared around each test, and the projection's sentinel is
      set, as after a reconcile.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException

import motet.core.tenancy.tenant_registry as tr
from motet.core.tenancy import tenant_status
from motet.core.tenancy.tenant_projection import SENTINEL_KEY, reconcile_tenant_projection
from motet.core.tenancy.tenant_registry import TenantRegistry, TenantValidationError
from motet.core.tenancy.tenant_status import (
    DISABLED_KEY, TenantDisabledError, TenantStatusUnreadable, require_tenant_enabled, tenant_disabled,
)
from motet.core.types import Principal
from tests.fixtures.memory_redis import MemoryRedis


@pytest.fixture
def redis(monkeypatch: pytest.MonkeyPatch) -> MemoryRedis:
    fake = MemoryRedis()
    monkeypatch.setattr(tr, "get_sync_redis_client", lambda *_a, **_k: fake)
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", lambda *_a, **_k: fake)
    monkeypatch.setattr("motet.core.workers.worker_assignment.serves_whole_fleet", lambda: True)
    monkeypatch.setattr(tr, "_mint_tenant_kek", lambda _tid: True)
    tenant_status.forget_cached_status()
    fake.set(SENTINEL_KEY, "1")
    yield fake
    tenant_status.forget_cached_status()


@pytest.fixture
def registry(redis: MemoryRedis) -> TenantRegistry:
    registry = TenantRegistry()
    registry.create_tenant(tenant_id="acme")
    return registry


def test_disabling_projects_the_status_and_enabling_undoes_it(registry, redis, memory_tenant_catalog) -> None:
    assert not tenant_disabled("acme")
    registry.update_tenant("acme", status="disabled")
    assert redis.sismember(DISABLED_KEY, "acme") and tenant_disabled("acme")

    redis.flushdb()  # lost with Valkey, rebuilt from the record
    tenant_status.forget_cached_status()
    reconcile_tenant_projection(redis, memory_tenant_catalog)
    assert tenant_disabled("acme")

    registry.update_tenant("acme", status="active")
    assert not redis.sismember(DISABLED_KEY, "acme") and not tenant_disabled("acme")


def test_the_platform_tenant_cannot_be_disabled(registry) -> None:
    registry.create_tenant(tenant_id="platform")
    with pytest.raises(TenantValidationError):
        registry.update_tenant("platform", status="disabled")
    assert not tenant_disabled("platform")


def _down(*_a: Any, **_k: Any) -> Any:
    raise ConnectionError("down")


def test_a_seat_answers_enabled(redis, monkeypatch) -> None:
    redis.sadd(DISABLED_KEY, "acme")
    monkeypatch.setattr("motet.core.workers.worker_assignment.serves_whole_fleet", lambda: False)
    assert not tenant_disabled("acme")  # a seat cannot read the set


def test_the_projected_set_answers_while_its_sentinel_is_there(registry, redis, memory_tenant_catalog,
                                                                monkeypatch) -> None:
    redis.sadd(DISABLED_KEY, "acme")  # the record still says active: the set is what is read
    monkeypatch.setattr(memory_tenant_catalog, "get_tenant", _down)
    assert tenant_disabled("acme")


def test_a_missing_sentinel_is_answered_from_the_record(registry, redis) -> None:
    registry.update_tenant("acme", status="disabled")
    redis.flushdb()  # the set and the sentinel are gone until the next reconcile
    tenant_status.forget_cached_status()
    assert tenant_disabled("acme")
    with pytest.raises(TenantDisabledError):
        require_tenant_enabled("acme")


def test_an_unreadable_set_is_answered_from_the_record_and_cached(registry, redis, memory_tenant_catalog,
                                                                 monkeypatch) -> None:
    registry.update_tenant("acme", status="disabled")
    tenant_status.forget_cached_status()
    monkeypatch.setattr(redis, "pipeline", _down)
    reads = []
    get_tenant = memory_tenant_catalog.get_tenant
    monkeypatch.setattr(memory_tenant_catalog, "get_tenant", lambda tid: reads.append(tid) or get_tenant(tid))
    assert tenant_disabled("acme") and tenant_disabled("acme")
    assert reads == ["acme"]  # one read of the record, then the cached answer
    assert not tenant_disabled("other")  # no row: not disabled


def test_an_unreadable_set_and_record_refuse_without_caching(registry, redis, memory_tenant_catalog,
                                                              monkeypatch) -> None:
    pipeline = redis.pipeline
    monkeypatch.setattr(redis, "pipeline", _down)
    monkeypatch.setattr(memory_tenant_catalog, "get_tenant", _down)
    assert tenant_disabled("acme")  # fails closed
    with pytest.raises(TenantStatusUnreadable):
        require_tenant_enabled("acme", "dispatch")
    monkeypatch.setattr(redis, "pipeline", pipeline)  # readable again: the unknown answer was not kept
    assert not tenant_disabled("acme")


def test_sign_in_is_unavailable_when_the_status_cannot_be_read(registry, redis, memory_tenant_catalog,
                                                                monkeypatch) -> None:
    from motet.core.commands.public_errors import PublicErrorCode, public_error_for
    from motet.core.security import auth

    monkeypatch.setattr(auth, "_extract_principal", lambda cfg, request: Principal(id="u1", tenant_id="acme"))
    monkeypatch.setattr(redis, "pipeline", _down)
    monkeypatch.setattr(memory_tenant_catalog, "get_tenant", _down)
    with pytest.raises(HTTPException) as refused:
        auth.extract_principal(None, None)
    assert refused.value.status_code == 503
    assert public_error_for(TenantStatusUnreadable("acme", "dispatch")).code == PublicErrorCode.UNAVAILABLE


def test_sign_in_is_refused_for_a_disabled_tenant(registry, monkeypatch) -> None:
    from motet.core.security import auth

    monkeypatch.setattr(auth, "_extract_principal", lambda cfg, request: Principal(id="u1", tenant_id="acme"))
    assert auth.extract_principal(None, None).tenant_id == "acme"
    registry.update_tenant("acme", status="disabled")
    with pytest.raises(HTTPException) as refused:
        auth.extract_principal(None, None)
    assert refused.value.status_code == 403


def test_dispatch_is_refused_but_platform_control_work_runs(registry) -> None:
    from motet.core.workers.command_invoker import _refuse_disabled_tenant
    from motet.core.workers.worker_utils import PLATFORM_TARGET

    command = SimpleNamespace(command_type="core.agent_turn",
                              distributed_context=SimpleNamespace(tenant_id="acme", target_worker_id=None))
    _refuse_disabled_tenant(command, None)
    registry.update_tenant("acme", status="disabled")
    with pytest.raises(TenantDisabledError):
        _refuse_disabled_tenant(command, None)
    _refuse_disabled_tenant(command, PLATFORM_TARGET)  # e.g. core.release_tenant_seats


def test_a_disabled_tenants_seat_is_not_woken(registry) -> None:
    from motet.core.commands.builtin.tenancy import ensure_tenant_seat
    from motet.core.commands.command_data_classes import EnsureTenantSeatData

    registry.update_tenant("acme", status="disabled")
    run = getattr(ensure_tenant_seat, "__wrapped__", ensure_tenant_seat)
    with pytest.raises(TenantDisabledError):
        run(EnsureTenantSeatData(tenant_id="acme"), SimpleNamespace(tenant_id="platform"))


def test_a_disabled_tenants_schedules_wait(registry, monkeypatch) -> None:
    from motet.core.orchestration.scheduling import manager as manager_module

    schedule = SimpleNamespace(schedule_id="s1", tenant_id="acme", should_execute=lambda: True)
    taken_out = []
    storage = SimpleNamespace(redis=None, retrieve_schedule=lambda sid: schedule,
                              set_next=lambda sid, when: taken_out.append(sid))
    monkeypatch.setattr(manager_module.due, "due_ids", lambda redis, rebuild: ["s1"])
    manager = manager_module.ScheduledCommandManager.__new__(manager_module.ScheduledCommandManager)
    manager.storage = storage

    assert manager.get_schedules_ready_for_execution() == [schedule]
    registry.update_tenant("acme", status="disabled")
    assert manager.get_schedules_ready_for_execution() == [] and taken_out == []  # still due
