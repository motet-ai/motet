"""
Motet - Per-person budget limit tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-30

Description:
    A tenant admin's daily and monthly limit for each person (people and
    service-account tokens alike) refuses that principal's model calls once
    their own spend reaches it, with the message the person sees, while
    others in the organization go on. The organization's monthly limit is
    checked even when its daily alert threshold is passed. The refusal
    reaches a client as ``budget_exceeded`` with that message.

Dependencies:
    - motet.core.cost.budget_enforcer: BudgetEnforcer, budget_refusal_message
    - motet.core.cost.tracking_hooks: check_budget_before_inference
    - motet.core.commands.public_errors: public_error_for
    - tests.fixtures.memory_redis.MemoryRedis and the memory budget record fixture

Usage:
    pytest tests/unit/core/cost/test_person_budget.py -q

Notes:
    - The estimate is zero (no ``estimated_usage``) unless a test passes one,
      so each check reads only what the counters hold.
"""

from __future__ import annotations

from typing import Any

import pytest

from motet.core.commands.public_errors import PublicErrorCode, public_error_for
from motet.core.cost.budget_enforcer import (
    BudgetEnforcer,
    BudgetExceededError,
    EnforcementAction,
    budget_refusal_message,
)
from motet.core.cost.tracking_hooks import check_budget_before_inference
from motet.core.types import LLMUsage
from tests.fixtures.memory_redis import MemoryRedis


@pytest.fixture
def enforcer(memory_budget_record: Any, monkeypatch: pytest.MonkeyPatch) -> BudgetEnforcer:
    redis = MemoryRedis()
    monkeypatch.setattr("motet.core.cost.budget_enforcer.get_sync_redis_client", lambda *a, **k: redis)
    monkeypatch.setattr("motet.core.cost.budget_enforcer._budget_enforcer_instance", None)
    return BudgetEnforcer()


def _spend(enforcer: BudgetEnforcer, principal_id: str, cost: float) -> None:
    enforcer.record_usage("acme", LLMUsage(prompt_tokens=10, output_tokens=5), "anthropic", "m",
                          principal_id=principal_id, cost_usd=cost)


def test_a_person_at_their_daily_limit_is_refused_and_others_are_not(enforcer: BudgetEnforcer) -> None:
    enforcer.set_budget_config("acme", person_daily_limit_usd=5.0)
    _spend(enforcer, "user:alice", 5.0)
    _spend(enforcer, "user:bob", 1.0)

    alice = enforcer.check_budget("acme", principal_id="user:alice")
    bob = enforcer.check_budget("acme", principal_id="user:bob")
    nobody = enforcer.check_budget("acme")

    assert (alice.action, alice.limit_type, alice.limit_usd, alice.spent_usd) == (
        EnforcementAction.BLOCK, "person_daily", 5.0, 5.0)
    assert bob.action is EnforcementAction.ALLOW
    assert nobody.action is EnforcementAction.ALLOW


def test_a_service_account_token_has_the_same_monthly_limit(enforcer: BudgetEnforcer) -> None:
    enforcer.set_budget_config("acme", person_monthly_limit_usd=20.0)
    _spend(enforcer, "service-account:ci", 17.0)

    assert enforcer.check_budget("acme", principal_id="service-account:ci").action is EnforcementAction.WARN
    _spend(enforcer, "service-account:ci", 3.0)
    decision = enforcer.check_budget("acme", principal_id="service-account:ci")
    assert (decision.action, decision.limit_type) == (EnforcementAction.BLOCK, "person_monthly")


def test_the_monthly_limit_blocks_even_past_the_daily_alert(enforcer: BudgetEnforcer) -> None:
    enforcer.set_budget_config("acme", daily_limit_usd=10.0, monthly_limit_usd=8.5)
    _spend(enforcer, "user:alice", 8.5)

    decision = enforcer.check_budget("acme", principal_id="user:alice")
    assert (decision.action, decision.limit_type) == (EnforcementAction.BLOCK, "monthly")


def test_the_pre_call_check_raises_with_the_persons_message(enforcer: BudgetEnforcer, monkeypatch) -> None:
    monkeypatch.setattr("motet.core.cost.budget_enforcer.get_budget_enforcer", lambda: enforcer)
    enforcer.set_budget_config("acme", person_daily_limit_usd=5.0)
    _spend(enforcer, "user:alice", 6.0)

    with pytest.raises(BudgetExceededError) as raised:
        check_budget_before_inference("acme", principal_id="user:alice", estimated_tokens=0)
    assert str(raised.value) == (
        "You've reached your daily spending limit in this organization ($5.00). "
        "It resets at 00:00 UTC; an admin can raise it."
    )
    assert check_budget_before_inference("acme", principal_id="user:bob", estimated_tokens=0) is True


def test_limits_round_trip_and_zero_clears_one(enforcer: BudgetEnforcer) -> None:
    enforcer.set_budget_config("acme", daily_limit_usd=10.0, person_daily_limit_usd=2.0, person_monthly_limit_usd=30.0)
    assert enforcer.get_limits("acme") == {
        "daily_limit_usd": 10.0, "monthly_limit_usd": None, "person_daily_limit_usd": 2.0,
        "person_monthly_limit_usd": 30.0, "alert_threshold_pct": 80.0,
    }
    enforcer.set_budget_config("acme", person_daily_limit_usd=0)
    assert enforcer.get_limits("acme")["person_daily_limit_usd"] is None


@pytest.mark.parametrize(
    ("limit_type", "expected"),
    [
        ("person_monthly", "You've reached your monthly spending limit in this organization ($1,250.00). "
                           "It resets on the 1st at 00:00 UTC; an admin can raise it."),
        ("daily", "This organization has reached its daily spending limit ($1,250.00). "
                  "It resets at 00:00 UTC; an admin can raise it."),
    ],
)
def test_a_refusal_reaches_the_client_as_budget_exceeded(limit_type: str, expected: str) -> None:
    message = budget_refusal_message(limit_type, 1250.0)
    assert message == expected

    err = public_error_for(f"LLM inference failed: BudgetExceededError: {message}")
    assert err.code is PublicErrorCode.BUDGET_EXCEEDED
    assert err.message == expected
