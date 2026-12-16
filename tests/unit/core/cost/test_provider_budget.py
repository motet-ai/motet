"""
Motet - Identity provider budget tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-07

Description:
    An identity provider's own spend limits: what all the people it
    signed in spend together is counted per provider, a provider at its
    limit refuses its people and nobody else, the refusal names the
    application, and a counter rebuild restores the per-provider sums.

Dependencies:
    - motet.core.cost.budget_enforcer / budget_record: the code under test
    - tests.fixtures.memory_redis.MemoryRedis and the memory budget record fixture

Usage:
    pytest tests/unit/core/cost/test_provider_budget.py -q

Notes:
    - A provider's limits reach the enforcer in the organization's
      projected limits, under ``provider_limit_field``; the tests write
      those fields as the projection would.
"""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

import pytest

from motet.core.commands.public_errors import PublicErrorCode, public_error_for
from motet.core.cost import budget_record, usage_record
from motet.core.cost.budget_enforcer import (
    LIMIT_FIELDS, BudgetEnforcer, EnforcementAction, budget_refusal_message, limits_for,
)
from motet.core.types import LLMUsage
from tests.fixtures.memory_redis import MemoryRedis

ADA = "idp:portal:user-1"
BOB = "idp:portal:user-2"
ELSE = "idp:widget:user-1"


@pytest.fixture
def redis() -> MemoryRedis:
    return MemoryRedis()


@pytest.fixture
def enforcer(memory_budget_record: Any, redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> BudgetEnforcer:
    monkeypatch.setattr("motet.core.cost.budget_enforcer.get_sync_redis_client", lambda *a, **k: redis)
    monkeypatch.setattr("motet.core.cost.budget_enforcer._budget_enforcer_instance", None)
    return BudgetEnforcer()


def _limit(redis: MemoryRedis, period: str, provider_id: str, usd: float) -> None:
    redis.hset(budget_record.config_key("acme"), mapping={budget_record.provider_limit_field(period, provider_id): str(usd)})


def _spend(enforcer: BudgetEnforcer, principal_id: str, cost: float) -> None:
    enforcer.record_usage("acme", LLMUsage(prompt_tokens=10, output_tokens=5), "anthropic", "m",
                          principal_id=principal_id, cost_usd=cost)


def test_only_a_providers_person_is_checked_against_its_limits() -> None:
    assert limits_for("user:alice") == LIMIT_FIELDS and limits_for(None) == LIMIT_FIELDS
    assert limits_for(ADA)[len(LIMIT_FIELDS):] == (
        ("provider_daily", "provider_daily_limit_usd:portal"), ("provider_monthly", "provider_monthly_limit_usd:portal"))


def test_a_provider_at_its_limit_refuses_its_people_and_nobody_else(enforcer: BudgetEnforcer, redis: MemoryRedis) -> None:
    _limit(redis, "daily", "portal", 5.0)
    _spend(enforcer, ADA, 3.0)
    _spend(enforcer, BOB, 2.0)
    _spend(enforcer, ELSE, 4.0)
    _spend(enforcer, "user:alice", 9.0)

    for person in (ADA, BOB, "idp:portal:someone-new"):
        decision = enforcer.check_budget("acme", principal_id=person)
        assert (decision.action, decision.limit_type, decision.limit_usd, decision.spent_usd) == (
            EnforcementAction.BLOCK, "provider_daily", 5.0, 5.0), person
    assert enforcer.check_budget("acme", principal_id=ELSE).action is EnforcementAction.ALLOW
    assert enforcer.check_budget("acme", principal_id="user:alice").action is EnforcementAction.ALLOW
    usage = enforcer.current_usage("acme", ADA)
    assert (usage["provider_daily_cost_usd"], usage["provider_monthly_cost_usd"], usage["person_daily_cost_usd"]) == (
        5.0, 5.0, 3.0)
    assert "provider_daily_cost_usd" not in enforcer.current_usage("acme", "user:alice")


def test_the_monthly_limit_and_the_organizations_still_apply(enforcer: BudgetEnforcer, redis: MemoryRedis) -> None:
    _limit(redis, "monthly", "portal", 20.0)
    _spend(enforcer, ADA, 17.0)
    assert enforcer.check_budget("acme", principal_id=BOB).action is EnforcementAction.WARN
    _spend(enforcer, BOB, 3.0)
    assert enforcer.check_budget("acme", principal_id=ADA).limit_type == "provider_monthly"
    # The organization's per-person limit holds a provider's person like any other.
    enforcer.set_budget_config("acme", person_daily_limit_usd=1.0)
    _limit(redis, "monthly", "portal", 500.0)
    assert enforcer.check_budget("acme", principal_id=ADA).limit_type == "person_daily"


def test_the_refusal_names_the_application() -> None:
    message = budget_refusal_message("provider_daily", 5.0)
    assert message == ("This application has reached its daily spending limit ($5.00). "
                       "It resets at 00:00 UTC; an admin can raise it.")
    monthly = budget_refusal_message("provider_monthly", 20.0)
    assert monthly.startswith("This application has reached its monthly spending limit ($20.00).")
    err = public_error_for(f"LLM inference failed: BudgetExceededError: {message}")
    assert err.code is PublicErrorCode.BUDGET_EXCEEDED and err.message == message


def test_a_rebuild_restores_what_each_provider_spent(monkeypatch: pytest.MonkeyPatch, redis: MemoryRedis) -> None:
    monkeypatch.setattr("motet.core.distributed.redis_manager.acquire_distributed_lock_sync",
                        lambda **kw: SimpleNamespace(release_sync=lambda: True))
    now = datetime(2026, 12, 7, 12, tzinfo=timezone.utc)
    by_principal = {ADA: 2.0, BOB: 1.5, ELSE: 4.0, "user:alice": 9.0}
    sums = {period: {"cost_usd": 16.5, "requests": 4, "tokens": 400, "by_principal": by_principal}
            for period in ("daily", "monthly")}
    monkeypatch.setattr(usage_record, "budget_sums", lambda cur, tenant, moment: sums)
    monkeypatch.setattr(usage_record, "platform_key_spend", lambda cur, tenant, since: 0.0)
    assert budget_record.by_provider(by_principal) == {"portal": 3.5, "widget": 4.0}

    assert budget_record.rebuild_budget_counters(redis, None, "acme", now=now) is True

    keys = budget_record.counter_keys("acme", now)
    assert redis.hgetall(keys["daily_by_provider"]) == {"portal": "3.5", "widget": "4.0"}
    assert redis.hgetall(keys["monthly_by_provider"]) == {"portal": "3.5", "widget": "4.0"}
