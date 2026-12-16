"""
Motet - Cost API Cross-Tenant Aggregation Tests (ADR-0126)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-08

Description:
    Tests the all-tenants sentinel on /api/v1/cost. "All Tenants" sums the
    catalog; ``platform`` is the platform's own bucket only. The admin is
    ``motet-admin`` in ``operator``. These tests pin both
    the arithmetic and the rule that the sentinel can never widen a
    caller's access beyond their own tenant.

Dependencies:
    - fastapi.testclient: exercises the router without Redis
    - motet.interfaces.api.v1.cost: router under test
    - motet.core.tenancy: patched catalog used to expand the sentinel

Usage:
    pytest tests/unit/interfaces/api/test_cost_tenant_aggregation.py -q
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, Iterator, List, Optional, Tuple
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from motet.core.tenancy import ALL_TENANTS
from motet.core.types import Principal
from motet.interfaces.api.shared.auth import get_authenticated_principal
from motet.interfaces.api.v1.cost import router


ADMIN = Principal(id="admin-user", roles=["motet-admin"], tenant_id="operator")
ACME_USER = Principal(id="acme-user", roles=["user"], tenant_id="acme")

# Per-tenant fixtures: acme and globex have activity, platform holds the
# platform bucket. A correct aggregate must include all three.
DAILY: Dict[str, Dict[str, Any]] = {
    "acme": {
        "tenant_id": "acme",
        "date": "2026-07-28",
        "total_cost_usd": 1.50,
        "model_costs_usd": 1.50,
        "total_requests": 10,
        "total_prompt_tokens": 1000,
        "total_output_tokens": 200,
        "total_cache_read_tokens": 50,
        "total_cache_creation_tokens": 25,
        "total_reasoning_tokens": 5,
        "cache_savings_usd": 0.25,
    },
    "globex": {
        "tenant_id": "globex",
        "date": "2026-07-28",
        "total_cost_usd": 2.00,
        "model_costs_usd": 2.00,
        "total_requests": 4,
        "total_prompt_tokens": 400,
        "total_output_tokens": 80,
        "total_cache_read_tokens": 10,
        "total_cache_creation_tokens": 5,
        "total_reasoning_tokens": 1,
        "cache_savings_usd": 0.10,
    },
    "platform": {
        "tenant_id": "platform",
        "date": "2026-07-28",
        "total_cost_usd": 0.50,
        "model_costs_usd": 0.50,
        "total_requests": 2,
        "total_prompt_tokens": 100,
        "total_output_tokens": 20,
        "total_cache_read_tokens": 0,
        "total_cache_creation_tokens": 0,
        "total_reasoning_tokens": 0,
        "cache_savings_usd": 0.0,
    },
}

BY_PRINCIPAL: Dict[str, Dict[str, float]] = {
    "acme": {"user-a": 1.0, "shared-svc": 0.5},
    "globex": {"user-b": 1.5, "shared-svc": 0.5},
    "platform": {"ops": 0.5},
}

EVENTS: Dict[str, List[Tuple[str, Dict[str, Any]]]] = {
    "acme": [
        ("1-0", {"timestamp": "2026-07-28T10:00:00Z", "model": "acme-old"}),
        ("2-0", {"timestamp": "2026-07-28T12:00:00Z", "model": "acme-new"}),
    ],
    "globex": [("3-0", {"timestamp": "2026-07-28T11:00:00Z", "model": "globex-mid"})],
    "platform": [
        ("4-0", {"timestamp": "2026-07-28T13:00:00Z", "model": "platform-newest"})
    ],
}

USAGE: Dict[str, Dict[str, Any]] = {
    "acme": {
        "date": "2026-07-28",
        "daily": {"cost_usd": 1.50, "requests": 10},
        "monthly": {"cost_usd": 20.0, "requests": 100},
        "limits": {"daily_limit_usd": 10.0, "alert_threshold_pct": 80.0},
    },
    "globex": {
        "date": "2026-07-28",
        "daily": {"cost_usd": 2.0, "requests": 4},
        "monthly": {"cost_usd": 5.0, "requests": 25},
        "limits": {"daily_limit_usd": 4.0, "alert_threshold_pct": 80.0},
    },
    "platform": {
        "date": "2026-07-28",
        "daily": {"cost_usd": 0.5, "requests": 2},
        "monthly": {"cost_usd": 1.0, "requests": 8},
        "limits": {},
    },
}


SEATS: Dict[str, List[Dict[str, Any]]] = {
    "acme": [
        {"date": "2026-07-28", "tenant_id": "acme", "role": "worker", "seat_hours": 2.0, "seat_gib_hours": 4.0,
         "seat_wakes": 5, "seat_cold_wakes": 1},
        {"date": "2026-07-27", "tenant_id": "acme", "role": "manager", "seat_hours": 1.0, "seat_gib_hours": 1.0,
         "seat_wakes": 2, "seat_cold_wakes": 0},
    ],
    "platform": [
        {"date": "2026-07-28", "tenant_id": "platform", "role": "worker", "seat_hours": 0.5, "seat_gib_hours": 1.0,
         "seat_wakes": 3, "seat_cold_wakes": 3},
    ],
}
SEAT_CALLS: List[Tuple[str, str, int]] = []


class _FakeCostService:
    def get_daily_summary(
        self, tenant_id: str, date_key: Optional[str] = None
    ) -> Dict[str, Any]:
        return DAILY.get(tenant_id, {"tenant_id": tenant_id, "date": "2026-07-28"})

    def get_daily_summary_by_principal(
        self, tenant_id: str, date_key: Optional[str] = None
    ) -> Dict[str, Any]:
        return {
            "tenant_id": tenant_id,
            "date": "2026-07-28",
            "by_principal": BY_PRINCIPAL.get(tenant_id, {}),
        }

    def get_usage_summary(
        self, tenant_id: str, date_key: Optional[str] = None
    ) -> Dict[str, Any]:
        usage = USAGE.get(tenant_id, {"date": "2026-07-28"})
        return {k: v for k, v in usage.items() if k != "limits"}

    def get_cost_events(
        self, tenant_id: str, count: int = 100, before: Optional[datetime] = None
    ) -> List[Dict[str, Any]]:
        return [{"event_id": eid, **fields} for eid, fields in EVENTS.get(tenant_id, [])]

    def get_seat_usage(self, tenant_id: str, start_date: str, days: int) -> List[Dict[str, Any]]:
        SEAT_CALLS.append((tenant_id, start_date, days))
        return [dict(row) for row in SEATS.get(tenant_id, [])]

    def get_workspace_storage(self, tenant_id: str, start_date: str, days: int) -> List[Dict[str, Any]]:
        held = {"acme": 1.5, "globex": 0.25}
        return [{"date": start_date, "tenant_id": tenant_id, "gib_days": held[tenant_id]}] if tenant_id in held else []

    def get_seat_packages(self, tenant_id: str, start_date: str, days: int) -> List[Dict[str, Any]]:
        hours = {"acme": 2.0, "globex": 4.0}
        if tenant_id not in hours:
            return []
        return [{"tenant_id": tenant_id, "role": "bundle", "package": f"{tenant_id}-crm", "size_class": "medium",
                 "seat_hours": hours[tenant_id], "seat_gib_hours": hours[tenant_id], "runs": 2, "measured_runs": 1,
                 "peak_mib": 600, "oom_kills": 0}]


class _FakeBudgetEnforcer:
    def get_limits(self, tenant_id: str) -> Dict[str, Any]:
        return dict(USAGE.get(tenant_id, {}).get("limits", {}))


class _FakeTenantRecord:
    def __init__(self, tenant_id: str) -> None:
        self.id = tenant_id


class _FakeTenantRegistry:
    def list_tenants(self, **_kwargs: Any) -> List[_FakeTenantRecord]:
        return [_FakeTenantRecord(t) for t in ("acme", "globex", "platform")]


class _BrokenTenantRegistry:
    def __init__(self) -> None:
        raise ConnectionError("catalog Redis unavailable")


def _client(principal: Principal) -> TestClient:
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_authenticated_principal] = lambda: principal
    return TestClient(app)


@pytest.fixture(autouse=True)
def cost_backends() -> Iterator[None]:
    """Patch cost services and the tenant catalog used to expand the sentinel."""
    with (
        patch(
            "motet.core.cost.get_cost_tracking_service",
            return_value=_FakeCostService(),
        ),
        patch(
            "motet.core.cost.get_budget_enforcer",
            return_value=_FakeBudgetEnforcer(),
        ),
        patch("motet.core.tenancy.TenantRegistry", _FakeTenantRegistry),
    ):
        yield


def test_all_tenants_sums_the_catalog() -> None:
    """The headline number covers every tenant, not just the platform bucket."""
    response = _client(ADMIN).get(
        "/api/v1/cost/summary", params={"tenant_id": ALL_TENANTS}
    )

    assert response.status_code == 200, response.text
    body = response.json()
    # 1.50 (acme) + 2.00 (globex) + 0.50 (platform) — the old behavior reported
    # only the 0.50 platform bucket under an "All Tenants" label.
    assert body["total_cost_usd"] == pytest.approx(4.00)
    assert body["total_requests"] == 16
    assert body["total_prompt_tokens"] == 1500
    assert body["cache_savings_usd"] == pytest.approx(0.35)
    assert body["tenant_id"] == ALL_TENANTS
    assert body["aggregated_tenant_ids"] == ["acme", "globex", "platform"]


def test_platform_tenant_is_just_one_tenant() -> None:
    """Selecting platform returns only the platform bucket."""
    body = _client(ADMIN).get(
        "/api/v1/cost/summary", params={"tenant_id": "platform"}
    ).json()

    assert body["total_cost_usd"] == pytest.approx(0.50)
    assert body["tenant_id"] == "platform"
    assert body["aggregated_tenant_ids"] is None


def test_single_tenant_query_is_unchanged() -> None:
    """An explicit tenant still reports only that tenant."""
    body = _client(ADMIN).get("/api/v1/cost/summary", params={"tenant_id": "acme"}).json()

    assert body["total_cost_usd"] == pytest.approx(1.50)
    assert body["tenant_id"] == "acme"


def test_sentinel_does_not_widen_access_for_non_admin() -> None:
    """A tenant-scoped caller passing the sentinel sees only their own tenant."""
    body = _client(ACME_USER).get(
        "/api/v1/cost/summary", params={"tenant_id": ALL_TENANTS}
    ).json()

    assert body["total_cost_usd"] == pytest.approx(1.50)
    assert body["tenant_id"] == "acme"
    assert body["aggregated_tenant_ids"] is None


def test_omitted_tenant_defaults_to_own_tenant() -> None:
    """No tenant_id keeps the pre-existing default rather than aggregating."""
    body = _client(ACME_USER).get("/api/v1/cost/summary").json()

    assert body["tenant_id"] == "acme"
    assert body["aggregated_tenant_ids"] is None


def test_by_principal_merges_principals_across_tenants() -> None:
    """A principal active in two tenants is summed into one row."""
    body = _client(ADMIN).get(
        "/api/v1/cost/summary/by_principal", params={"tenant_id": ALL_TENANTS}
    ).json()

    assert body["by_principal"]["shared-svc"] == pytest.approx(1.0)
    assert body["by_principal"]["user-a"] == pytest.approx(1.0)
    assert body["by_principal"]["ops"] == pytest.approx(0.5)
    assert body["aggregated_tenant_ids"] == ["acme", "globex", "platform"]


def test_events_merge_and_sort_newest_first() -> None:
    """Per-tenant streams are interleaved by timestamp, not concatenated."""
    body = _client(ADMIN).get(
        "/api/v1/cost/events", params={"tenant_id": ALL_TENANTS}
    ).json()

    assert [e["model"] for e in body["events"]] == [
        "platform-newest",
        "acme-new",
        "globex-mid",
        "acme-old",
    ]
    assert body["aggregated_tenant_ids"] == ["acme", "globex", "platform"]


def test_usage_aggregate_reports_no_budget() -> None:
    """Budgets are per tenant, so an aggregate must not invent a combined limit."""
    body = _client(ADMIN).get(
        "/api/v1/cost/usage", params={"tenant_id": ALL_TENANTS}
    ).json()

    assert body["daily"]["cost_usd"] == pytest.approx(4.0)
    assert body["monthly"]["cost_usd"] == pytest.approx(26.0)
    assert body["limits"] == {}
    assert body["budget_status"] == "not_applicable"


def test_usage_single_tenant_still_reports_budget_status() -> None:
    """Single-tenant budget evaluation is untouched by aggregation support."""
    body = _client(ADMIN).get("/api/v1/cost/usage", params={"tenant_id": "globex"}).json()

    # 2.00 spent against a 4.00 daily limit is 50%, below the 80% threshold.
    assert body["budget_status"] == "ok"
    assert body["limits"]["daily_limit_usd"] == pytest.approx(4.0)


def test_seat_time_per_day_and_role_merges_tenants_oldest_first() -> None:
    SEAT_CALLS.clear()
    body = _client(ADMIN).get("/api/v1/cost/seats", params={"tenant_id": ALL_TENANTS, "start": "2026-07-27",
                                                            "days": 2}).json()
    assert [(r["date"], r["tenant_id"], r["role"]) for r in body["rows"]] == [
        ("2026-07-27", "acme", "manager"), ("2026-07-28", "acme", "worker"), ("2026-07-28", "platform", "worker")]
    assert body["totals"] == {"seat_hours": 3.5, "seat_gib_hours": 6.0, "seat_wakes": 10, "seat_cold_wakes": 4,
                              "workspace_gib_days": 1.75}
    assert body["storage"] == [{"date": "2026-07-27", "tenant_id": "acme", "gib_days": 1.5},
                               {"date": "2026-07-27", "tenant_id": "globex", "gib_days": 0.25}]
    assert body["aggregated_tenant_ids"] == ["acme", "globex", "platform"]
    assert [(p["package"], p["seat_gib_hours"], p["peak_mib"]) for p in body["packages"]] == [
        ("globex-crm", 4.0, 600), ("acme-crm", 2.0, 600)]
    assert SEAT_CALLS == [("acme", "2026-07-27", 2), ("globex", "2026-07-27", 2), ("platform", "2026-07-27", 2)]


def test_seat_time_defaults_to_the_last_days_and_refuses_a_bad_start() -> None:
    SEAT_CALLS.clear()
    body = _client(ACME_USER).get("/api/v1/cost/seats", params={"days": 3}).json()
    today = datetime.now(timezone.utc).date()
    assert body["tenant_id"] == "acme" and body["days"] == 3 and len(SEAT_CALLS) == 1
    assert (today - datetime.strptime(body["start"], "%Y-%m-%d").date()).days == 2
    assert _client(ACME_USER).get("/api/v1/cost/seats", params={"start": "07/27/2026"}).status_code == 400


@pytest.mark.parametrize(
    "path",
    (
        "/api/v1/cost/summary",
        "/api/v1/cost/summary/by_principal",
        "/api/v1/cost/usage",
        "/api/v1/cost/events",
        "/api/v1/cost/seats",
    ),
)
def test_non_admin_cannot_name_another_tenant(path: str) -> None:
    """Issue #143: an explicit foreign tenant_id is 403, not a silent leak."""
    response = _client(ACME_USER).get(path, params={"tenant_id": "globex"})

    assert response.status_code == 403, response.text
    assert "another tenant" in response.json()["detail"]


def test_non_admin_may_name_own_tenant() -> None:
    """Naming the caller's own tenant is not a cross-tenant request."""
    response = _client(ACME_USER).get(
        "/api/v1/cost/summary", params={"tenant_id": "acme"}
    )

    assert response.status_code == 200, response.text
    assert response.json()["tenant_id"] == "acme"
    assert response.json()["total_cost_usd"] == pytest.approx(1.50)


def test_admin_may_name_another_tenant() -> None:
    """Admins retain explicit cross-tenant access."""
    response = _client(ADMIN).get(
        "/api/v1/cost/summary", params={"tenant_id": "globex"}
    )

    assert response.status_code == 200, response.text
    assert response.json()["tenant_id"] == "globex"
    assert response.json()["total_cost_usd"] == pytest.approx(2.00)


def test_a_global_scope_claim_does_not_name_another_tenant() -> None:
    """Only a platform admin reads another tenant's spend; a ``tenant_scope`` claim grants nothing."""
    scoped = Principal(
        id="platform-reader",
        roles=["user"],
        tenant_id="platform",
        claims={"tenant_scope": "global"},
    )
    response = _client(scoped).get(
        "/api/v1/cost/summary", params={"tenant_id": "globex"}
    )

    assert response.status_code == 403, response.text


def test_unavailable_catalog_falls_back_to_own_tenant() -> None:
    """A broken catalog degrades to the caller's tenant instead of erroring."""
    with patch("motet.core.tenancy.TenantRegistry", _BrokenTenantRegistry):
        response = _client(ADMIN).get(
            "/api/v1/cost/summary", params={"tenant_id": ALL_TENANTS}
        )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["tenant_id"] == "operator"
    assert body["aggregated_tenant_ids"] is None
