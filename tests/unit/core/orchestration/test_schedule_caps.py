"""
Motet - Schedule cadence and caps tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-30

Description:
    Every schedule fires at most once a minute, and a person and an
    organization have at most so many schedules that can still fire:

    - ``cadence_problem``: an interval of at least 60 s, a cron of five
      fields; the bundle schedule lint and an admin's override hold to it;
    - ``caps``: 50 per person and 2,000 per organization, the operator's
      plan raises either, the tenant admin lowers either (to zero), never
      above the plan; a plan lowered under an admin's limit clears it;
    - ``ScheduledCommandManager.schedule_command`` refuses a create past a
      cap or the cadence, and a bundle's declared schedule is not counted.

Dependencies:
    - motet_sdk.schedule_files: ``cadence_problem`` and the lint
    - motet.core.orchestration.scheduling.caps / manager
    - motet.core.tenancy.tenant_domains: the plan and the admin's limits
    - tests.fixtures.memory_catalog: ``MemoryScheduleRecord``

Usage:
    pytest tests/unit/core/orchestration/test_schedule_caps.py -q
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from motet.core.commands.distributed import ScheduleType
from motet.core.orchestration.scheduling import caps
from motet.core.orchestration.scheduling.manager import ScheduledCommandManager
from motet.core.orchestration.scheduling.models import ScheduleMetadata, ScheduleStatus
from motet.core.orchestration.scheduling.schedule_record import ScheduleRow
from motet.core.tenancy.tenant_domains import TenantDomainRecord, TenantDomainRegistry, TenantDomainValidationError
from motet_sdk.schedule_files import cadence_problem
from tests.fixtures.memory_catalog import MemoryScheduleRecord
from tests.fixtures.memory_redis import MemoryRedis

pytestmark = pytest.mark.unit


def test_a_schedule_fires_at_most_once_a_minute() -> None:
    assert cadence_problem("0 9 * * MON", None) == "" and cadence_problem(None, 60) == ""
    assert "5 fields" in cadence_problem("* * * * * */5", None)
    assert "at least 60" in cadence_problem(None, 59)
    assert cadence_problem(None, True) and cadence_problem(None, "60")


def test_the_bundle_lint_and_an_admins_override_hold_to_it() -> None:
    from motet.core.bundles.deploy import override_problems
    from motet_sdk.schedule_files import schedule_problems

    raw = {"name": "tick", "target": "core.agent_turn", "when": {"cron": "*/5 * * * * *"}}
    assert any("5 fields" in p for p in schedule_problems("schedules/tick.yaml", raw))
    schedules = [{"name": "tick"}]
    assert any("5 fields" in p for p in override_problems(schedules, {"tick": {"cron": "* * * * * *"}}))
    assert any("at least 60" in p for p in override_problems(schedules, {"tick": {"interval_seconds": 30}}))
    assert override_problems(schedules, {"tick": {"interval_seconds": 60}}) == []


def test_the_caps_are_the_platforms_the_plan_raises_them_and_the_admin_lowers_them() -> None:
    applies = caps.caps(None)
    assert (applies.per_person, applies.per_organization) == (50, 2000)
    plan = TenantDomainRecord(tenant_id="acme", schedules_per_person=200, schedules_per_organization=10000)
    assert (caps.caps(plan).per_person, caps.caps(plan).per_organization) == (200, 10000)
    lowered = TenantDomainRecord(tenant_id="acme", schedules_per_person_limit=0, schedules_per_organization_limit=300)
    assert (caps.caps(lowered).per_person, caps.caps(lowered).per_organization) == (0, 300)
    assert caps.caps(lowered).plan_per_person == 50


def test_the_check_refuses_past_either_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    domain = TenantDomainRecord(tenant_id="acme", schedules_per_person_limit=2, schedules_per_organization_limit=3)
    monkeypatch.setattr("motet.core.tenancy.tenant_domains.get_tenant_domain_or_raise", lambda _t: domain)
    counts: Dict[Any, int] = {None: 0, "ada": 0}
    storage = SimpleNamespace(count_live=lambda tenant, created_by=None: counts[created_by])
    caps.check("acme", "ada", storage)
    counts["ada"] = 2
    with pytest.raises(caps.ScheduleCapReached, match=r"ada has 2 .*\(2\)"):
        caps.check("acme", "ada", storage)
    counts.update({None: 3, "ada": 0})
    with pytest.raises(caps.ScheduleCapReached, match=r"organization has 3 .*\(3\)"):
        caps.check("acme", "ada", storage)


def _row(schedule_id: str, created_by: str, *, status: str = "active", counted: bool = True) -> ScheduleRow:
    from datetime import datetime, timezone

    return ScheduleRow(schedule_id=schedule_id, tenant_id="acme", project_id="default", created_by=created_by,
                       command_type="core.agent_turn", schedule_type="recurring", status=status,
                       created_at=datetime.now(timezone.utc), fields={"counted": counted})


def test_only_schedules_that_can_still_fire_and_are_not_declared_count() -> None:
    record = MemoryScheduleRecord()
    for row in (_row("a", "ada"), _row("b", "ada", status="paused"), _row("c", "ada", status="completed"),
                _row("d", "ada", counted=False), _row("e", "ben")):
        record.insert(row)
    assert record.count_live("acme") == 3 and record.count_live("acme", created_by="ada") == 2


@pytest.fixture
def manager(monkeypatch: pytest.MonkeyPatch) -> Any:
    domain = TenantDomainRecord(tenant_id="acme", schedules_per_person_limit=1)
    monkeypatch.setattr("motet.core.tenancy.tenant_domains.get_tenant_domain_or_raise", lambda _t: domain)
    stored: List[ScheduleMetadata] = []

    def count_live(tenant: str, created_by: Any = None) -> int:
        return sum(1 for s in stored if s.counted and (created_by is None or s.created_by == created_by))

    found = ScheduledCommandManager.__new__(ScheduledCommandManager)
    found.storage = SimpleNamespace(count_live=count_live, store_schedule=lambda s: stored.append(s) or True)
    found.stored = stored
    return found


def _command(*, interval: int = 3600, cron: Any = None) -> Any:
    context = SimpleNamespace(
        schedule_type=ScheduleType.RECURRING, cron_expression=cron, schedule_timezone=None, interval_seconds=interval,
        scheduled_at=None, schedule_name="n", recurring_until=None, max_executions=None, tenant_id="acme",
        project_id="default", principal_id="ada", target_worker_id=None, preferred_worker_ids=[],
        worker_affinity=None, avoid_worker_ids=[], schedule_id=None,
        model_dump=lambda **_k: {"tenant_id": "acme", "principal_id": "ada"})
    return SimpleNamespace(command_id="c1", distributed_context=context, data={"messages": []},
                           get_command_type=lambda: "core.agent_turn")


def test_the_manager_holds_every_create_to_the_cadence_and_the_caps(manager: Any) -> None:
    with pytest.raises(RuntimeError, match="at least 60"):
        manager.schedule_command(_command(interval=30), made_by="ada")
    with pytest.raises(RuntimeError, match="5 fields"):
        manager.schedule_command(_command(interval=None, cron="*/5 * * * * *"), made_by="ada")
    manager.schedule_command(_command(), made_by="ada")
    with pytest.raises(RuntimeError, match="the most a person may have here"):
        manager.schedule_command(_command(), made_by="ada")
    # A bundle's declared schedule is not held to the caps, and is not counted.
    manager.schedule_command(_command(), made_by="ada", counted=False)
    assert [s.counted for s in manager.stored] == [True, False]


@pytest.fixture()
def registry(monkeypatch: pytest.MonkeyPatch) -> TenantDomainRegistry:
    from motet.core.distributed.seats import seat_budget

    monkeypatch.setattr("motet.core.tenancy.tenant_domains.invalidate_domain_cache", lambda _tid: None)
    monkeypatch.setattr(seat_budget, "fixed_seats_mib", lambda tid, domain=None, **kw: {"worker": 1 << 10})
    reg = TenantDomainRegistry(redis_client=MemoryRedis())
    reg.upsert_domain(tenant_id="acme", status="ready")
    return reg


def test_the_admin_lowers_the_caps_and_never_raises_them(registry: TenantDomainRegistry) -> None:
    after = registry.set_schedule_limits("acme", per_person=0, per_organization=100)
    assert (after.schedules_per_person_limit, after.schedules_per_organization_limit) == (0, 100)
    with pytest.raises(TenantDomainValidationError, match="the plan's 50"):
        registry.set_schedule_limits("acme", per_person=51, per_organization=None)
    after = registry.set_schedule_limits("acme", per_person=None, per_organization=None)
    assert (after.schedules_per_person_limit, after.schedules_per_organization_limit) == (None, None)
    # A re-provision keeps the plan and the limits.
    registry.set_schedule_limits("acme", per_person=5, per_organization=None)
    registry.set_plan("acme", schedules_per_organization=5000)
    kept = registry.upsert_domain(tenant_id="acme", status="ready")
    assert (kept.schedules_per_person_limit, kept.schedules_per_organization_limit, kept.schedules_per_organization) \
        == (5, None, 5000)


def test_the_plan_raises_a_cap_and_a_lower_plan_clears_a_limit_above_it(registry: TenantDomainRegistry) -> None:
    registry.set_plan("acme", schedules_per_person=200)
    registry.set_schedule_limits("acme", per_person=150, per_organization=None)
    change = registry.set_plan("acme", schedules_per_person=100)
    assert change.schedule_limits_cleared == {"schedules_per_person_limit": 150}
    assert change.record.schedules_per_person_limit is None and caps.caps(change.record).per_person == 100
    with pytest.raises(TenantDomainValidationError):
        registry.set_plan("acme", schedules_per_person=-1)


def test_a_stored_schedule_keeps_whether_it_counts() -> None:
    schedule = ScheduleMetadata(schedule_id="s", command_id="c", command_type="core.agent_turn",
                                schedule_type=ScheduleType.RECURRING, status=ScheduleStatus.ACTIVE, counted=False)
    assert schedule.model_dump(mode="json")["counted"] is False
