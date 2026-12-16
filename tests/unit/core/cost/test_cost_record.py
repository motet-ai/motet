"""
Motet - Cost record unit tests: the stream, the conversation rollup, budget counters and limits

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-01

Description:
    A priced call appends one event to its tenant's cost stream, its root
    conversation resolved, and writes nothing else; a stream entry becomes
    a row; a conversation's spend sums its rows in the record and its calls
    still in the stream, each once, rolling children up; a rebuild brings
    the budget counters up to the record and never lowers one; budget
    limits are written to the record and projected for the seats. Each
    event says whose key paid and what to bill; a call on the tenant's own
    key is priced at its own price when it sets one; a call with no price
    is recorded with a null cost, never 0.

Dependencies:
    - tests.fixtures.memory_redis.MemoryRedis, tests.fixtures.memory_catalog.MemoryBudgetRecord
    - motet.core.cost: cost_tracking_service, usage_record, budget_record, budget_enforcer

Usage:
    pytest tests/unit/core/cost/test_cost_record.py -q

Notes:
    - The record's SQL runs in the Docker suite
      (``tests/integration/test_cost_record_postgres.py``); here the reads
      are stubbed at ``read_connection``.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any, Optional

import pytest

import motet.core.cost.cost_tracking_service as cts
from motet.core.cost import budget_record, usage_record
from motet.core.types import LLMUsage
from tests.fixtures.memory_redis import MemoryRedis

STREAM = "acme:cost:model_usage:acme"


class _Calc:
    def __init__(self, priced: bool = True) -> None:
        self.priced = priced

    def price_call(self, **_kw: Any) -> Any:
        return (0.25, 0.3) if self.priced else None


@pytest.fixture()
def redis(monkeypatch: pytest.MonkeyPatch) -> MemoryRedis:
    fake = MemoryRedis()
    monkeypatch.setattr(cts, "get_portal_redis_client", lambda *a, **k: fake)
    monkeypatch.setattr(cts, "get_sync_redis_client", lambda *a, **k: fake)
    return fake


def _track(service: cts.CostTrackingService, conversation_id: str, **kw: Any) -> float:
    return service.track_model_usage(
        usage=LLMUsage(prompt_tokens=10, output_tokens=5, total_tokens=15),
        execution_provenance={"provider": "openai", "model_name": "gpt-4o-mini"},
        tenant_id="acme", conversation_id=conversation_id, principal_id="u1", **kw,
    )


def test_a_priced_call_appends_one_event_and_nothing_else(redis, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("motet.core.conversations.lineage.root_conversation_id_of",
                        lambda cid, tenant_id=None: "root-1")
    service = cts.CostTrackingService(cost_calculator=_Calc())

    assert _track(service, "child-1") == 0.25

    assert list(redis._data) == [STREAM]
    ((entry_id, fields),) = redis.xrange(STREAM)
    assert fields["root_conversation_id"] == "root-1" and fields["cost_usd"] == "0.25"
    row = usage_record.row_from_cost_event(entry_id, fields)
    assert row["event_id"] == entry_id and row["tenant_id"] == "acme"
    assert row["cost_usd"] == Decimal("0.25") and row["prompt_tokens"] == 10 and row["tools_enabled"] is False


def test_an_event_says_whose_key_paid_and_what_to_bill(redis, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("motet.core.conversations.lineage.root_conversation_id_of", lambda cid, tenant_id=None: cid)
    service = cts.CostTrackingService(cost_calculator=_Calc())

    _track(service, "c1", key_source="platform")
    _track(service, "c2", key_source="tenant")

    (platform_id, platform), (tenant_id, tenant) = redis.xrange(STREAM)
    assert (platform["key_source"], platform["billed_usd"]) == ("platform", "0.25")
    assert (tenant["key_source"], tenant["billed_usd"]) == ("tenant", "0.0")
    row = usage_record.row_from_cost_event(tenant_id, tenant)
    assert row["key_source"] == "tenant" and row["billed_usd"] == Decimal("0.0") and row["cost_usd"] == Decimal("0.25")


def test_an_unpriced_call_is_recorded_with_its_tokens_and_no_cost(redis, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("motet.core.conversations.lineage.root_conversation_id_of", lambda cid, tenant_id=None: cid)

    assert _track(cts.CostTrackingService(cost_calculator=_Calc(priced=False)), "c1") is None

    ((entry_id, fields),) = redis.xrange(STREAM)
    assert fields["cost_usd"] == "" and fields["billed_usd"] == "" and fields["prompt_tokens"] == "10"
    row = usage_record.row_from_cost_event(entry_id, fields)
    assert row["cost_usd"] is None and row["billed_usd"] is None and row["cache_savings_usd"] is None
    assert row["total_tokens"] == 15 and row["key_source"] == "platform"


def test_a_tenant_key_price_wins_over_the_catalog() -> None:
    from motet.core.cost.cost_calculator import CostCalculator
    from motet.core.models.provider_keys import ModelPrice

    usage = LLMUsage(prompt_tokens=1_000_000, output_tokens=500_000, cache_read_tokens=200_000, total_tokens=1_500_000)
    price = ModelPrice(input_per_mtok=0.2, output_per_mtok=0.6, cache_read_per_mtok=0.05)
    cost, full = CostCalculator().price_call("openai", "my-llama", usage, "acme", tenant_price=price)
    assert round(cost, 6) == round(0.8 * 0.2 + 0.2 * 0.05 + 0.5 * 0.6, 6)
    assert round(full, 6) == round(1.0 * 0.2 + 0.5 * 0.6, 6)
    # Neither a catalog nor a tenant price: unknown.
    assert CostCalculator().price_call("openai", "my-llama", usage, "acme") is None
    # The catalog still prices a known model.
    assert CostCalculator().price_call("openai", "gpt-4o-mini", usage, "acme") is not None


def test_billing_is_zero_on_the_tenants_own_key_and_the_cost_on_the_platforms() -> None:
    from motet.core.cost.billing import billed_usd

    assert billed_usd(tenant_id="acme", provider="openai", key_source="tenant", cost_usd=0.4) == 0.0
    assert billed_usd(tenant_id="acme", provider="openai", key_source="tenant", cost_usd=None) == 0.0
    assert billed_usd(tenant_id="acme", provider="openai", key_source="platform", cost_usd=0.4) == 0.4
    assert billed_usd(tenant_id="acme", provider="openai", key_source="platform", cost_usd=None) is None


def test_a_failed_append_still_returns_the_cost(redis, monkeypatch: pytest.MonkeyPatch) -> None:
    def _down(*_a: Any, **_k: Any) -> None:
        raise ConnectionError("down")

    monkeypatch.setattr(redis, "xadd", _down)
    assert _track(cts.CostTrackingService(cost_calculator=_Calc()), "c1", root_conversation_id="c1") == 0.25


def test_an_entry_without_a_time_or_tenant_is_not_a_row() -> None:
    assert usage_record.row_from_cost_event("1-0", {"tenant_id": "acme"}) is None
    assert usage_record.row_from_cost_event("1-0", {"timestamp": "2026-10-03T00:00:00+00:00"}) is None


def test_a_conversation_sums_the_record_and_what_is_still_in_the_stream(redis, monkeypatch) -> None:
    service = cts.CostTrackingService(cost_calculator=_Calc())
    _track(service, "root-1", root_conversation_id="root-1")      # recorded below, and still in the stream
    _track(service, "child-1", root_conversation_id="root-1")     # only in the stream
    _track(service, "other", root_conversation_id="other")        # another conversation
    recorded_id = redis.xrange(STREAM)[0][0]
    recorded = [{"event_id": recorded_id, "conversation_id": "root-1", "provider": "openai", "model": "gpt-4o-mini",
                 "cost_usd": Decimal("0.25"), "full_cost_usd": Decimal("0.3"), "prompt_tokens": 10,
                 "output_tokens": 5, "total_tokens": 15},
                {"event_id": "old-1", "conversation_id": "root-1", "provider": "anthropic", "model": "claude",
                 "cost_usd": Decimal("1"), "full_cost_usd": Decimal("1"), "prompt_tokens": 1, "output_tokens": 1,
                 "total_tokens": 2}]

    @contextmanager
    def _cursor(tenant_id: Optional[str], *, admin: bool = False):
        yield None

    monkeypatch.setattr(cts, "read_connection", _cursor)
    monkeypatch.setattr(cts, "conversation_rows", lambda cur, tenant, cid, include_children: [
        r for r in recorded if include_children or r["conversation_id"] == cid])

    alone = service.get_conversation_cost_summary("acme", "root-1")
    assert alone["event_count"] == 2 and alone["cost_usd"] == 1.25 and alone["child_conversation_ids"] == []

    rolled = service.get_conversation_cost_summary("acme", "root-1", include_children=True)
    assert rolled["event_count"] == 3 and rolled["cost_usd"] == 1.5
    assert rolled["child_conversation_ids"] == ["child-1"]
    assert rolled["models"] == ["gpt-4o-mini", "claude"] and rolled["providers"] == ["openai", "anthropic"]


def test_a_blank_conversation_reads_nothing(redis) -> None:
    summary = cts.CostTrackingService(cost_calculator=_Calc()).get_conversation_cost_summary("acme", " ")
    assert summary["event_count"] == 0 and summary["conversation_id"] is None


def test_a_rebuild_brings_counters_up_to_the_record_and_never_lowers_one(monkeypatch) -> None:
    from types import SimpleNamespace

    monkeypatch.setattr("motet.core.distributed.redis_manager.acquire_distributed_lock_sync",
                        lambda **kw: SimpleNamespace(release_sync=lambda: True))
    redis = MemoryRedis()
    now = datetime(2026, 10, 3, 12, tzinfo=timezone.utc)
    sums = {"daily": {"cost_usd": 2.0, "requests": 4, "tokens": 400, "by_principal": {"u1": 2.0}},
            "monthly": {"cost_usd": 9.0, "requests": 20, "tokens": 2000, "by_principal": {"u1": 5.0, "u:2": 4.0}}}
    monkeypatch.setattr(usage_record, "budget_sums", lambda cur, tenant, moment: sums)
    monkeypatch.setattr(usage_record, "platform_key_spend", lambda cur, tenant, since: 3.0 if since else 7.5)
    keys = budget_record.counter_keys("acme", now)
    redis.hset(keys["monthly"], mapping={"cost_usd": "12.5", "requests": "25", "tokens": "100"})  # holds more cost

    assert budget_record.rebuild_budget_counters(redis, None, "acme", now=now) is True

    assert redis.hgetall(keys["daily"]) == {"cost_usd": "2.0", "requests": "4", "tokens": "400"}
    assert redis.hgetall(keys["monthly"]) == {"cost_usd": "12.5", "requests": "25", "tokens": "2000"}
    assert redis.hgetall(keys["monthly_by_principal"]) == {"u1": "5.0", "u_2": "4.0"}
    # The platform-key spend counters the provider allowance reads: this month's and all time.
    from motet.core.models.provider_policy import allowance_key

    assert redis.hgetall(allowance_key("acme", "month", now)) == {"cost_usd": "3.0"}
    assert redis.hgetall(allowance_key("acme", "once", now)) == {"cost_usd": "7.5"}
    assert budget_record.rebuild_budget_counters(redis, None, "acme", now=now) is False  # the marker stands


def test_budget_limits_are_recorded_projected_and_rebuilt(memory_budget_record, monkeypatch) -> None:
    from motet.core.cost.budget_enforcer import BudgetEnforcer

    redis = MemoryRedis()
    monkeypatch.setattr("motet.core.cost.budget_enforcer.get_sync_redis_client", lambda *a, **k: redis)

    BudgetEnforcer().set_budget_config("acme", daily_limit_usd=10.0, monthly_limit_usd=100.0)

    assert memory_budget_record.rows["acme"]["daily_limit_usd"] == "10.0"
    assert redis.hgetall(budget_record.config_key("acme"))["monthly_limit_usd"] == "100.0"
    redis.flushdb()
    report = budget_record.reconcile_budget_projection(redis, memory_budget_record)
    assert report["rebuilt"] == ["acme"]
    assert redis.hgetall(budget_record.config_key("acme"))["daily_limit_usd"] == "10.0"


def test_a_past_days_usage_summary_is_read_from_the_record(redis, monkeypatch: pytest.MonkeyPatch) -> None:
    """The summary for any day comes from audit.model_usage, not the (expiring) budget counters."""
    queries: list = []

    class _Cur:
        def execute(self, sql: str, params: Any = None) -> None:
            queries.append((sql, params))

        def fetchone(self) -> Any:
            # Per period, (cost, requests, tokens) then seat time (seconds, MiB-seconds, wakes, cold):
            # the day first, then the month to the end of that day.
            sql = queries[-1][0]
            day = sum(1 for q, _ in queries[:-1] if "seat_usage" in q) == 0
            if "workspace_storage" in sql:  # byte-seconds held: a GiB-day for the day, three for the month
                first = sum(1 for q, _ in queries[:-1] if "workspace_storage" in q) == 0
                return ((1 << 30) * 86400,) if first else (3 * (1 << 30) * 86400,)
            if "seat_usage" in sql:
                return (7200.0, 7200.0 * 2048, 3, 1) if day else (36000.0, 36000.0 * 2048, 20, 2)
            return (Decimal("1.25"), 5, 300) if day else (Decimal("9.50"), 40, 2400)

        def fetchall(self) -> Any:
            # Per key source: (source, cost, billed, requests, unpriced).
            day = sum(1 for q, _ in queries[:-1] if "seat_usage" in q) == 0
            if day:
                return [("tenant", Decimal("1.0"), Decimal("0"), 3, 1), ("platform", Decimal("0.25"), Decimal("0.25"), 2, 0)]
            return [("platform", Decimal("9.50"), Decimal("9.50"), 40, 0)]

    @contextmanager
    def _read(tenant_id: Optional[str], *, admin: bool = False):
        assert tenant_id == "acme" and not admin
        yield _Cur()

    monkeypatch.setattr(cts, "read_connection", _read)
    # Counters for that day would have expired long ago; none are present.
    summary = cts.CostTrackingService(cost_calculator=_Calc()).get_usage_summary("acme", "2026-08-14")
    assert summary == {
        "tenant_id": "acme", "date": "2026-08-14",
        "daily": {"cost_usd": 1.25, "requests": 5, "tokens": 300,
                  "cost_tenant_usd": 1.0, "cost_platform_usd": 0.25, "cost_principal_usd": 0.0,
                  "requests_tenant": 3, "requests_platform": 2, "requests_principal": 0,
                  "billed_usd": 0.25, "unpriced_requests": 1,
                  "seat_hours": 2.0, "seat_gib_hours": 4.0, "seat_wakes": 3, "seat_cold_wakes": 1,
                  "workspace_gib_days": 1.0},
        "monthly": {"cost_usd": 9.5, "requests": 40, "tokens": 2400,
                    "cost_tenant_usd": 0.0, "cost_platform_usd": 9.5, "cost_principal_usd": 0.0,
                    "requests_tenant": 0, "requests_platform": 40, "requests_principal": 0,
                    "billed_usd": 9.5, "unpriced_requests": 0,
                    "seat_hours": 10.0, "seat_gib_hours": 20.0, "seat_wakes": 20, "seat_cold_wakes": 2,
                    "workspace_gib_days": 3.0},
    }
    (_, day), (_, day_split), (_, day_seats), (_, day_held), (_, month), (_, month_split), (_, month_seats), (_, month_held) = queries
    assert day_held == (["acme"], date(2026, 8, 14), date(2026, 8, 15)) and month_held[1] == date(2026, 8, 1)
    assert day_seats["tenants"] == ["acme"] and day_seats["start"] == datetime(2026, 8, 14, tzinfo=timezone.utc)
    assert day == day_split == ("acme", datetime(2026, 8, 14, tzinfo=timezone.utc), datetime(2026, 8, 15, tzinfo=timezone.utc))
    assert month == month_split == ("acme", datetime(2026, 8, 1, tzinfo=timezone.utc), datetime(2026, 8, 15, tzinfo=timezone.utc))
