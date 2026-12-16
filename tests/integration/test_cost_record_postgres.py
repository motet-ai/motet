"""
Motet - Cost record integration tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-10

Description:
    The cost record end to end on real Postgres and Valkey: priced calls
    appended to a tenant's cost stream are ingested into
    ``audit.model_usage`` once each and leave the stream empty; the daily
    summary, spend per principal, the newest calls (paged with ``before``)
    and a conversation's spend with its children read back from the
    record; the API's read login sees only the tenant it is asked for;
    retention drops cost partitions older than the cost retention; budget
    limits are written to ``catalog.budgets`` with a revision and projected
    to Valkey; and the budget counters are rebuilt from the record. Each
    row says whose key paid and what to bill, the summaries split spend by
    key source, and a call with no price is a row with a null cost.

Dependencies:
    - Postgres at MOTET_POSTGRES_URL and Valkey at MOTET_REDIS_URL (the
      Docker test stack, tests/docker-compose.test.yml)
    - motet.core.cost: cost_tracking_service, usage_record, budget_record
    - motet.core.audit: migrate, ingest, retention

Usage:
    docker-compose -f tests/docker-compose.test.yml run --rm test-runner \\
        python -m pytest tests/integration/test_cost_record_postgres.py -q

Notes:
    - Each test uses its own tenant id, so rows and streams never collide
      with another run; the schema itself is left in place.
"""

from __future__ import annotations

import os
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict

import pytest

pytestmark = [pytest.mark.integration, pytest.mark.requires_redis]

PG = os.environ.get("MOTET_POSTGRES_URL", "")
if not PG:
    pytest.skip("MOTET_POSTGRES_URL is not set (run in the Docker test stack)", allow_module_level=True)

psycopg = pytest.importorskip("psycopg")


class _Calc:
    def __init__(self, priced: bool = True) -> None:
        self.priced = priced

    def price_call(self, **_kw: Any) -> Any:
        return (0.25, 0.3) if self.priced else None


@pytest.fixture(scope="module", autouse=True)
def _schema() -> None:
    from motet.core.audit.migrate import upgrade

    upgrade(PG)


@pytest.fixture()
def tenant(monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setenv("MOTET_AUDIT_DATABASE_URL", PG)
    monkeypatch.delenv("MOTET_AUDIT_READ_DATABASE_URL", raising=False)
    return f"cost-it-{uuid.uuid4().hex[:10]}"


def _track(tenant: str, conversation_id: str, root: str, principal: str = "u1", *,
           key_source: str = "platform", priced: bool = True) -> None:
    from motet.core.cost.cost_tracking_service import CostTrackingService
    from motet.core.types import LLMUsage

    CostTrackingService(cost_calculator=_Calc(priced)).track_model_usage(
        usage=LLMUsage(prompt_tokens=10, output_tokens=5, total_tokens=15),
        execution_provenance={"provider": "openai", "model_name": "gpt-4o-mini"},
        tenant_id=tenant, conversation_id=conversation_id, principal_id=principal, root_conversation_id=root,
        key_source=key_source,
    )


def _ingest(*tenants: str) -> Dict[str, Any]:
    from motet.core.audit.ingest import ingest_once

    return ingest_once(tenants=list(tenants), consumer="it")


def _stream_length(tenant: str) -> int:
    from motet.core.cost.usage_record import cost_stream_logical
    from motet.core.distributed.redis_manager import get_sync_redis_client
    from motet.core.distributed.tenant_keys import tenant_key

    return get_sync_redis_client("cost_it").xlen(tenant_key(tenant, cost_stream_logical(tenant)))


def test_priced_calls_are_ingested_once_and_read_back(tenant: str) -> None:
    from motet.core.cost.cost_tracking_service import CostTrackingService

    _track(tenant, "root-1", "root-1")
    _track(tenant, "child-1", "root-1", principal="u2")
    _track(tenant, "other", "other")
    report = _ingest(tenant)
    assert report["written"] == {"cost": 3} and not report["failed"]
    assert _stream_length(tenant) == 0
    assert _ingest(tenant)["written"] == {}  # nothing left to write

    service = CostTrackingService(cost_calculator=_Calc())
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    daily = service.get_daily_summary(tenant, today)
    assert daily["total_requests"] == 3 and daily["total_cost_usd"] == pytest.approx(0.75)
    assert daily["total_tokens"] == 45 and daily["cache_savings_usd"] == pytest.approx(0.15)
    assert service.get_daily_summary_by_principal(tenant, today)["by_principal"] == {
        "u1": pytest.approx(0.5), "u2": pytest.approx(0.25)}

    events = service.get_cost_events(tenant, count=2)
    assert len(events) == 2 and events[0]["timestamp"] >= events[1]["timestamp"]
    older = service.get_cost_events(tenant, count=5, before=datetime.fromisoformat(events[-1]["timestamp"]))
    assert {e["event_id"] for e in older}.isdisjoint({e["event_id"] for e in events[:-1]})

    rolled = service.get_conversation_cost_summary(tenant, "root-1", include_children=True)
    assert rolled["event_count"] == 2 and rolled["child_conversation_ids"] == ["child-1"]
    assert service.get_conversation_cost_summary(tenant, "root-1")["event_count"] == 1


def test_a_conversation_counts_calls_not_yet_ingested(tenant: str) -> None:
    from motet.core.cost.cost_tracking_service import CostTrackingService

    _track(tenant, "c1", "c1")
    _ingest(tenant)
    _track(tenant, "c1", "c1")  # still in the stream
    summary = CostTrackingService(cost_calculator=_Calc()).get_conversation_cost_summary(tenant, "c1")
    assert summary["event_count"] == 2 and summary["cost_usd"] == pytest.approx(0.5)


def _login_url(login: str, password: str) -> str:
    from urllib.parse import quote, urlsplit, urlunsplit

    parts = urlsplit(PG)
    netloc = f"{quote(login)}:{quote(password)}@{parts.hostname}" + (f":{parts.port}" if parts.port else "")
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


def test_the_api_login_reads_only_the_tenant_it_asks_for(tenant: str, monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.audit.migrate import provision_logins
    from motet.core.cost.cost_tracking_service import CostTrackingService

    other = f"{tenant}-other"
    _track(tenant, "mine", "mine")
    _track(other, "theirs", "theirs")
    _ingest(tenant, other)
    password = uuid.uuid4().hex
    monkeypatch.setenv("MOTET_AUDIT_API_DB_PASSWORD", password)
    monkeypatch.setenv("MOTET_AUDIT_INGEST_DB_PASSWORD", uuid.uuid4().hex)
    provision_logins(PG)
    monkeypatch.setenv("MOTET_AUDIT_READ_DATABASE_URL", _login_url("motet_audit_api", password))

    from motet.core.cost.usage_record import read_connection

    with read_connection(tenant) as cur:
        cur.execute("SELECT DISTINCT tenant_id FROM audit.model_usage WHERE tenant_id IN (%s, %s)", (tenant, other))
        assert [r[0] for r in cur.fetchall()] == [tenant]
    assert CostTrackingService(cost_calculator=_Calc()).get_cost_events(other, count=5)[0]["conversation_id"] == "theirs"
    with read_connection(None, admin=True) as cur:
        cur.execute("SELECT count(DISTINCT tenant_id) FROM audit.model_usage WHERE tenant_id IN (%s, %s)",
                    (tenant, other))
        assert cur.fetchone()[0] == 2


def test_a_past_days_usage_summary_reads_the_record(tenant: str) -> None:
    """Budget counters expire after a week; the usage summary for an older day comes from the record."""
    from motet.core.cost.cost_tracking_service import CostTrackingService
    from motet.core.cost.usage_record import cost_stream_logical
    from motet.core.distributed.redis_manager import get_sync_redis_client
    from motet.core.distributed.tenant_keys import tenant_key

    stream = tenant_key(tenant, cost_stream_logical(tenant))
    client = get_sync_redis_client("cost_it")
    for stamp, cost in (("2026-08-03T10:00:00+00:00", "2"), ("2026-08-14T09:00:00+00:00", "0.5"),
                        ("2026-08-14T23:59:00+00:00", "0.25"), ("2026-08-20T00:00:00+00:00", "7")):
        client.xadd(stream, {"tenant_id": tenant, "conversation_id": "c", "cost_usd": cost,
                             "total_tokens": "10", "timestamp": stamp})
    assert _ingest(tenant)["written"] == {"cost": 4}
    summary = CostTrackingService(cost_calculator=_Calc()).get_usage_summary(tenant, "2026-08-14")
    daily, monthly = summary["daily"], summary["monthly"]
    assert (daily["cost_usd"], daily["requests"], daily["tokens"]) == (pytest.approx(0.75), 2, 20)
    assert (monthly["cost_usd"], monthly["requests"], monthly["tokens"]) == (pytest.approx(2.75), 3, 30)


def test_spend_is_split_by_whose_key_paid_and_unpriced_calls_are_rows(tenant: str) -> None:
    from motet.core.cost.cost_tracking_service import CostTrackingService

    _track(tenant, "c1", "c1", key_source="platform")
    _track(tenant, "c1", "c1", key_source="tenant")
    _track(tenant, "c1", "c1", key_source="tenant", priced=False)
    assert _ingest(tenant)["written"] == {"cost": 3}

    with psycopg.connect(PG) as conn, conn.cursor() as cur:
        cur.execute("SELECT key_source, cost_usd, billed_usd FROM audit.model_usage WHERE tenant_id = %s "
                    "ORDER BY created_at", (tenant,))
        rows = [(source, None if cost is None else float(cost), None if billed is None else float(billed))
                for source, cost, billed in cur.fetchall()]
    assert rows == [("platform", 0.25, 0.25), ("tenant", 0.25, 0.0), ("tenant", None, 0.0)]

    service = CostTrackingService(cost_calculator=_Calc())
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    daily = service.get_usage_summary(tenant, today)["daily"]
    assert daily["requests"] == 3 and daily["cost_usd"] == pytest.approx(0.5)
    assert (daily["cost_tenant_usd"], daily["cost_platform_usd"]) == (pytest.approx(0.25), pytest.approx(0.25))
    assert (daily["requests_tenant"], daily["requests_platform"], daily["unpriced_requests"]) == (2, 1, 1)
    assert daily["billed_usd"] == pytest.approx(0.25)
    events = service.get_cost_events(tenant, count=5)
    assert {(e["key_source"], e["cost_usd"]) for e in events} == {("platform", 0.25), ("tenant", 0.25), ("tenant", None)}
    conversation = service.get_conversation_cost_summary(tenant, "c1")
    assert conversation["event_count"] == 3 and conversation["priced_event_count"] == 2


def test_a_person_whose_calls_are_all_unpriced_spent_nothing(tenant: str) -> None:
    """Local stack, 2026-12-10: the mock model has no price, so every call's cost was NULL and the per-person
    summary failed on ``float(None)`` (a 500 from ``GET /api/v1/cost/summary/by_principal``)."""
    from motet.core.cost.cost_tracking_service import CostTrackingService

    _track(tenant, "c1", "c1", priced=False)
    _track(tenant, "c1", "c1", priced=False)
    assert _ingest(tenant)["written"] == {"cost": 2}
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    summary = CostTrackingService(cost_calculator=_Calc()).get_daily_summary_by_principal(tenant, today)
    assert list(summary["by_principal"].values()) == [0.0]


def test_retention_drops_cost_partitions_past_the_cost_retention(tenant: str, monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.audit.migrate import provision_logins
    from motet.core.audit.retention import run_retention
    from motet.core.cost.usage_record import cost_stream_logical
    from motet.core.distributed.redis_manager import get_sync_redis_client
    from motet.core.distributed.tenant_keys import tenant_key

    get_sync_redis_client("cost_it").xadd(tenant_key(tenant, cost_stream_logical(tenant)), {
        "tenant_id": tenant, "conversation_id": "old", "cost_usd": "1", "timestamp": "2019-05-15T00:00:00+00:00"})
    assert _ingest(tenant)["written"] == {"cost": 1}
    password = uuid.uuid4().hex
    monkeypatch.setenv("MOTET_AUDIT_RETENTION_DB_PASSWORD", password)
    provision_logins(PG)
    report = run_retention(url=_login_url("motet_audit_retainer", password), tenant_days={})
    assert report["status"] == "success" and "model_usage_y2019m05" in report["cost_dropped"]
    assert any(name.startswith("model_usage_y") for name in report["partitions"])


def test_budget_limits_are_recorded_and_counters_rebuilt(tenant: str) -> None:
    from motet.core.cost import budget_record
    from motet.core.cost.usage_record import read_connection
    from motet.core.distributed.redis_manager import get_sync_redis_client

    record = budget_record.PostgresBudgetRecord()
    record.put(tenant, {"daily_limit_usd": "5.0", "monthly_limit_usd": "", "alert_threshold_pct": "80.0"})
    record.put(tenant, {"daily_limit_usd": "6.0", "monthly_limit_usd": "", "alert_threshold_pct": "80.0"})
    assert record.snapshot(tenant) == (2, {"daily_limit_usd": "6.0", "monthly_limit_usd": "",
                                           "alert_threshold_pct": "80.0"})
    assert (tenant, 2) in record.revisions()
    redis = get_sync_redis_client("cost_it")
    assert budget_record.project_budget(redis, record, tenant)
    assert redis.hget(budget_record.config_key(tenant), "daily_limit_usd") in ("6.0", b"6.0")

    _track(tenant, "c1", "c1")
    _track(tenant, "c1", "c1", principal="u2")
    _ingest(tenant)
    now = datetime.now(timezone.utc)
    with read_connection(tenant) as cur:
        assert budget_record.rebuild_budget_counters(redis, cur, tenant, now=now) is True
    daily = {k.decode() if isinstance(k, bytes) else k: v.decode() if isinstance(v, bytes) else v
             for k, v in redis.hgetall(budget_record.counter_keys(tenant, now)["daily"]).items()}
    assert float(daily["cost_usd"]) == pytest.approx(0.5) and daily["requests"] == "2" and daily["tokens"] == "30"
    with read_connection(tenant) as cur:
        assert budget_record.rebuild_budget_counters(redis, cur, tenant, now=now + timedelta(seconds=1)) is False
