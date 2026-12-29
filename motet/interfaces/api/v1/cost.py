"""
Motet - Cost Tracking API

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-28

Description:
    REST API endpoints for cost tracking, budget management, and usage analytics.

    Spend is read from the cost record (one row per priced model call,
    reaching it within about 30 seconds); budget usage comes from the
    counters seats keep in Valkey. Endpoints:
    - Cost summary endpoints (daily, by principal, per conversation)
    - Spend per person over a range of UTC days (``/people``), narrowed to
      one identity provider's people or one person, paged: what an
      application's backend reads to see what each of its users cost
    - Usage summary with seat time and held workspace storage beside
      tokens; seat time per day and role, and the storage parked
      workspaces held per day (``/seats``), from the seat usage and
      workspace storage records, with seat time and peak memory per
      package
    - Budget configuration management
    - Priced calls, newest first, paged with ``before`` (includes cache read + creation tokens)
    - Cost analytics
    - True cross-tenant aggregation via the all-tenants sentinel
      (``__all__``). ``platform`` is the platform's own tenant, not a fleet total.

Dependencies:
    - fastapi: API framework
    - motet.core.cost: Cost tracking services
    - motet.core.tenancy: Tenant catalog used to expand the all-tenants sentinel
    - motet.interfaces.api.shared.auth: Authentication and cross-tenant scope
    - motet.interfaces.api.shared.principals: principal names and emails from the directory

Usage:
    # Get daily cost summary
    GET /api/v1/cost/summary
    
    # Get budget configuration
    GET /api/v1/cost/budget
    
    # Set budget limits
    PUT /api/v1/cost/budget

    # Seat-hours and GiB-hours per day and role, last 7 days
    GET /api/v1/cost/seats?days=7

    # What each person an identity provider signed in cost in December
    GET /api/v1/cost/people?from=2026-12-01&to=2026-12-31&provider=portal

Notes:
    - All endpoints require authentication
    - Costs are scoped to tenant from JWT
    - An explicit tenant_id other than the caller's own is 403 unless
      the caller is a platform admin (issue #143)
    - Budget limits are set by ``tenant-admin`` of the tenant (a platform
      admin for any): the organization's daily and monthly limits and one
      daily and one monthly limit for each person (people and
      service-account tokens alike). A field left out of the PUT keeps its
      value; 0 clears a limit
    - The all-tenants sentinel only widens results for a platform admin;
      everyone else collapses to their own tenant
    - Days and months are UTC (00:00 to 24:00 UTC), the same days the
      budget limits are enforced on; event timestamps are UTC
    - Budget status is the worse of the daily and monthly status, and
      ``no_limit`` when the tenant has set neither limit
    - Responses that name principals by id carry ``principals``: the name
      and email the principal directory holds for each
    - ``/people`` reads one organization, at most 31 days a call, ordered
      by person id; ``next_cursor`` is the last id of a full page. A
      service account with the scope ``cost`` reaches the reads here and
      nothing else
"""

import base64
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
import structlog

from ..shared.auth import get_authenticated_principal, is_platform_admin, require_tenant_access, require_tenant_admin
from ..shared.records_changed import publishes
from ..shared.models import PrincipalLabel
from ..shared.principals import resolve_principals
from ....core.tenancy import ALL_TENANTS
from ....core.types import Principal

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/api/v1/cost", tags=["cost"])

_TENANT_ID_DESCRIPTION = (
    "Tenant ID to query (defaults to the authenticated user's tenant). "
    f"Pass '{ALL_TENANTS}' to aggregate across every tenant in the catalog; "
    "callers other than a platform admin fall back to their own tenant. Pass "
    "'platform' for the platform's own tenant only."
)


def _resolve_cost_tenants(
    tenant_id: Optional[str], principal: Principal
) -> tuple[List[str], bool]:
    """Resolve the tenant ids a cost query should cover.

    The ALL_TENANTS sentinel expands to the whole catalog, but only for callers
    who are platform admins; everyone else silently collapses to their own tenant so
    the sentinel can never widen access.

    Args:
        tenant_id: Raw tenant_id query parameter, if any
        principal: Authenticated principal issuing the request

    Returns:
        Tuple of (tenant ids to query, whether the result is an aggregate)
    """
    fallback = require_tenant_access(principal, None)
    if tenant_id != ALL_TENANTS:
        # Issue #143: an explicit tenant other than the caller's own is a
        # cross-tenant read. Reject with 403 rather than silently substituting
        # so misconfigured clients fail loudly.
        authorized = require_tenant_access(principal, tenant_id, fallback=fallback)
        return [authorized], False
    if not is_platform_admin(principal):
        return [fallback], False

    try:
        from ....core.tenancy import TenantRegistry

        catalog_ids = [record.id for record in TenantRegistry().list_tenants()]
    except Exception as e:
        # An unreachable catalog must not fail the cost page; degrade to the
        # caller's own tenant and make the degradation visible in logs.
        logger.warning(
            "cost_tenant_catalog_unavailable",
            error=str(e),
            error_type=type(e).__name__,
            principal_id=principal.id,
        )
        return [fallback], False

    if not catalog_ids:
        return [fallback], False
    return catalog_ids, True


def _aggregate_label(tenant_ids: List[str], aggregated: bool) -> str:
    """Return the tenant_id value to echo back in a response."""
    return ALL_TENANTS if aggregated else tenant_ids[0]


# =============================================================================
# Request/Response Models
# =============================================================================

class DailyCostSummary(BaseModel):
    """Daily cost summary response."""
    
    tenant_id: str = Field(..., description="Tenant identifier")
    date: str = Field(..., description="UTC day (YYYY-MM-DD): calls from 00:00 to 24:00 UTC")
    total_cost_usd: float = Field(..., description="Total cost in USD")
    model_costs_usd: float = Field(0.0, description="Model inference costs in USD")
    total_requests: int = Field(0, description="Total number of requests")
    total_prompt_tokens: int = Field(0, description="Total prompt/input tokens")
    total_output_tokens: int = Field(0, description="Total output/completion tokens")
    total_cache_read_tokens: int = Field(0, description="Tokens read from provider prompt cache")
    total_cache_creation_tokens: int = Field(
        0,
        description="Tokens written to provider prompt cache (cache creation / writes)",
    )
    total_reasoning_tokens: int = Field(0, description="Reasoning/thinking tokens")
    cache_savings_usd: float = Field(0.0, description="Cost savings from caching")
    aggregated_tenant_ids: Optional[List[str]] = Field(
        None,
        description=(
            "Tenants summed into this response when tenant_id is the all-tenants "
            "sentinel; null for a single-tenant query"
        ),
        json_schema_extra={"example": ["acme", "demo", "platform"]},
    )


class DailyCostSummaryByPrincipal(BaseModel):
    """Daily cost summary broken down by principal (user who called the model)."""
    
    tenant_id: str = Field(..., description="Tenant identifier")
    date: str = Field(..., description="UTC day (YYYY-MM-DD): calls from 00:00 to 24:00 UTC")
    by_principal: Dict[str, float] = Field(
        ...,
        description="Principal ID (or 'anonymous') to cost in USD for the day",
        json_schema_extra={"example": {"user-123": 0.05, "anonymous": 0.02}},
    )
    principals: Dict[str, PrincipalLabel] = Field(
        default_factory=dict,
        description="Name and email of each principal in by_principal that the directory knows, by principal id",
    )
    aggregated_tenant_ids: Optional[List[str]] = Field(
        None,
        description=(
            "Tenants summed into this response when tenant_id is the all-tenants "
            "sentinel; null for a single-tenant query"
        ),
        json_schema_extra={"example": ["acme", "demo", "platform"]},
    )


class PersonCost(BaseModel):
    """What one person's model calls cost over the days asked for."""

    principal_id: str = Field(..., description="The person's id; 'anonymous' sums calls made without one",
                              json_schema_extra={"example": "idp:portal:user-8841"})
    cost_usd: float = Field(..., description="Estimated USD of their priced calls",
                            json_schema_extra={"example": 1.42})
    requests: int = Field(..., description="Model calls they caused", json_schema_extra={"example": 37})
    unpriced_requests: int = Field(..., description="Of those, calls with no price: counted, not in cost_usd",
                                   json_schema_extra={"example": 0})
    total_tokens: int = Field(..., description="Tokens of their calls, prompt and output",
                              json_schema_extra={"example": 182340})


class PeopleCostResponse(BaseModel):
    """Spend per person over a range of UTC days, one page of people and the totals of everyone matched."""

    tenant_id: str = Field(..., description="The organization", json_schema_extra={"example": "acme"})
    from_date: str = Field(..., alias="from", description="First UTC day counted (YYYY-MM-DD)",
                           json_schema_extra={"example": "2026-12-01"})
    to_date: str = Field(..., alias="to", description="Last UTC day counted (YYYY-MM-DD), to 24:00 UTC",
                         json_schema_extra={"example": "2026-12-31"})
    people: List[PersonCost] = Field(..., description="This page's people, by id")
    total_people: int = Field(..., description="People matched, on every page", json_schema_extra={"example": 212})
    total_cost_usd: float = Field(..., description="Their cost together", json_schema_extra={"example": 96.4})
    total_requests: int = Field(..., description="Their model calls together", json_schema_extra={"example": 5210})
    total_tokens: int = Field(..., description="Their tokens together", json_schema_extra={"example": 20114000})
    next_cursor: Optional[str] = Field(None, description="Pass as cursor for the next page; null on the last page",
                                       json_schema_extra={"example": "aWRwOnBvcnRhbDp1c2VyLTg4NDE"})

    model_config = {"populate_by_name": True}


MAX_PEOPLE_COST_DAYS = 31
MAX_PEOPLE_COST_PAGE = 500


def _utc_day(value: Optional[str], name: str, default: str) -> str:
    """``value`` as a YYYY-MM-DD day (``default`` when left out); 400 when it is not one."""
    if not value:
        return default
    try:
        return datetime.strptime(value, "%Y-%m-%d").strftime("%Y-%m-%d")
    except ValueError:
        raise HTTPException(status_code=400, detail=f"{name} must be a day as YYYY-MM-DD")


def _people_cursor(principal_id: str) -> str:
    return base64.urlsafe_b64encode(principal_id.encode()).decode().rstrip("=")


def _people_position(cursor: Optional[str]) -> Optional[str]:
    """The person id a cursor stands for; 400 when it is not one this route gave."""
    if not cursor:
        return None
    try:
        return base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode()
    except ValueError:
        raise HTTPException(status_code=400, detail="cursor is not one this route returned")


class BudgetConfig(BaseModel):
    """Budget configuration."""
    
    tenant_id: str = Field(..., description="Tenant identifier")
    daily_limit_usd: Optional[float] = Field(
        None,
        description="Daily spending limit in USD (null = unlimited)",
        json_schema_extra={"example": 100.0},
    )
    monthly_limit_usd: Optional[float] = Field(
        None,
        description="Monthly spending limit in USD (null = unlimited)",
        json_schema_extra={"example": 1000.0},
    )
    alert_threshold_pct: float = Field(
        80.0,
        description="Percentage of limit to trigger warning (0-100)",
        json_schema_extra={"example": 80.0},
    )
    person_daily_limit_usd: Optional[float] = Field(
        None,
        description=(
            "Each person's daily spending limit in USD in this organization, for people and service-account "
            "tokens alike (null = none). A person who reaches it is refused model calls until 00:00 UTC."
        ),
        json_schema_extra={"example": 5.0},
    )
    person_monthly_limit_usd: Optional[float] = Field(
        None,
        description=(
            "Each person's monthly spending limit in USD in this organization (null = none). A person who "
            "reaches it is refused model calls until the 1st of the next month, 00:00 UTC."
        ),
        json_schema_extra={"example": 50.0},
    )


class BudgetConfigUpdate(BaseModel):
    """Budget configuration update request."""
    
    daily_limit_usd: Optional[float] = Field(
        None,
        description="Daily spending limit in USD (null = unlimited)",
        json_schema_extra={"example": 100.0},
    )
    monthly_limit_usd: Optional[float] = Field(
        None,
        description="Monthly spending limit in USD (null = unlimited)",
        json_schema_extra={"example": 1000.0},
    )
    alert_threshold_pct: Optional[float] = Field(
        None,
        description="Percentage of limit to trigger warning (0-100)",
        json_schema_extra={"example": 80.0},
    )
    person_daily_limit_usd: Optional[float] = Field(
        None,
        description="Each person's daily spending limit in USD (omit to keep, 0 = none)",
        json_schema_extra={"example": 5.0},
    )
    person_monthly_limit_usd: Optional[float] = Field(
        None,
        description="Each person's monthly spending limit in USD (omit to keep, 0 = none)",
        json_schema_extra={"example": 50.0},
    )


_STATUS_RANK = ("ok", "warning", "critical", "exceeded")


def budget_status(limits: Dict[str, Any], daily_cost: float, monthly_cost: float) -> str:
    """The worse of the daily and monthly status; ``no_limit`` when neither limit is set."""
    threshold = float(limits.get("alert_threshold_pct") or 80.0)
    statuses = []
    for spent, limit in ((daily_cost, limits.get("daily_limit_usd")), (monthly_cost, limits.get("monthly_limit_usd"))):
        if not limit or float(limit) <= 0:
            continue
        pct = float(spent or 0) / float(limit) * 100
        statuses.append("exceeded" if pct >= 100 else "critical" if pct >= 95 else "warning" if pct >= threshold
                        else "ok")
    if not statuses:
        return "no_limit"
    return max(statuses, key=_STATUS_RANK.index)


def _maybe_float(value: Any) -> Optional[float]:
    """A number from the record, or None when it has none (an unpriced call)."""
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


class UsageSummary(BaseModel):
    """Usage summary with budget status."""
    
    tenant_id: str = Field(..., description="Tenant identifier")
    date: str = Field(..., description="UTC day (YYYY-MM-DD); the month is that day's UTC month up to its end")
    daily: Dict[str, Any] = Field(
        ...,
        description="Daily usage stats: cost_usd, requests, tokens; split by whose key paid (cost_tenant_usd, "
                    "cost_platform_usd, cost_principal_usd, requests_tenant, requests_platform, requests_principal); "
                    "billed_usd; unpriced_requests (calls with no price, not in cost_usd); seat time; "
                    "workspace_gib_days (parked workspaces' held storage, GiB-days)",
        json_schema_extra={"example": {"cost_usd": 1.25, "requests": 40, "cost_tenant_usd": 1.0,
                                       "cost_platform_usd": 0.25, "billed_usd": 0.25, "unpriced_requests": 2}},
    )
    monthly: Dict[str, Any] = Field(..., description="Monthly usage stats, the same fields as daily")
    limits: Dict[str, Any] = Field(..., description="Budget limits")
    budget_status: str = Field(
        "ok",
        description=(
            "Budget status against the daily and monthly limits, the worse of the two: ok, warning (at the alert "
            "threshold), critical (95%), exceeded; no_limit when neither limit is set; not_applicable for aggregate "
            "queries (budgets are configured per tenant). Days and months are UTC, as the limits are enforced."
        ),
    )
    aggregated_tenant_ids: Optional[List[str]] = Field(
        None,
        description=(
            "Tenants summed into this response when tenant_id is the all-tenants "
            "sentinel; null for a single-tenant query"
        ),
        json_schema_extra={"example": ["acme", "demo", "platform"]},
    )


class SeatUsageDay(BaseModel):
    """One tenant's seat time on one UTC day for one seat role."""

    date: str = Field(..., description="UTC day (YYYY-MM-DD)", json_schema_extra={"example": "2026-10-07"})
    tenant_id: str = Field(..., description="Tenant the seats served", json_schema_extra={"example": "acme"})
    role: str = Field(..., description="Seat role (worker, manager, mcp_server, workspace, bundle)",
                      json_schema_extra={"example": "worker"})
    seat_hours: float = Field(..., description="Hours seats of this role ran for the tenant that day",
                              json_schema_extra={"example": 3.25})
    seat_gib_hours: float = Field(..., description="Committed memory over that time, in GiB-hours (each seat's "
                                  "size class times its hours)", json_schema_extra={"example": 6.5})
    seat_wakes: int = Field(..., description="Runs that began that day (starts and claims)",
                            json_schema_extra={"example": 12})
    seat_cold_wakes: int = Field(..., description="Of those, wakes from a golden rather than the tenant's own version",
                                 json_schema_extra={"example": 1})


class SeatUsagePackage(BaseModel):
    """One package's seat time over the window, and what its runs used."""

    tenant_id: str = Field(..., description="Tenant the seats served", json_schema_extra={"example": "acme"})
    role: str = Field(..., description="Seat role (bundle, mcp_server, workspace)", json_schema_extra={"example": "bundle"})
    package: str = Field(..., description="The package: a bundle id, or an MCP server's service id",
                         json_schema_extra={"example": "acme-crm"})
    size_class: str = Field(..., description="Size class of the package's latest run", json_schema_extra={"example": "medium"})
    seat_hours: float = Field(..., description="Hours the package's seats ran in the window", json_schema_extra={"example": 4.5})
    seat_gib_hours: float = Field(..., description="Committed memory over that time, in GiB-hours",
                                  json_schema_extra={"example": 4.5})
    runs: int = Field(..., description="Runs of the package's seats in the window", json_schema_extra={"example": 9})
    measured_runs: int = Field(..., description="Of those, runs that reported their peak memory (they quiesced)",
                               json_schema_extra={"example": 7})
    peak_mib: Optional[int] = Field(
        None, description="The largest peak memory any measured run reported, in MiB; null when none was measured",
        json_schema_extra={"example": 610})
    oom_kills: int = Field(..., description="Out-of-memory kills its runs reported", json_schema_extra={"example": 0})
    peak_percent: Optional[int] = Field(
        None, description="The peak against what the seat's code may use (a bundle seat's process limit, the class "
                          "otherwise), in percent; null when none was measured", json_schema_extra={"example": 92})
    suggestion: Optional[Dict[str, Any]] = Field(
        None, description="When its seats need a larger class: reason (out_of_memory or near_limit), raise_to (the "
                          "next class, empty at the largest), percent and oom_kills; null when they fit",
        json_schema_extra={"example": {"reason": "near_limit", "raise_to": "large", "percent": 92, "oom_kills": 0}})


class WorkspaceStorageDay(BaseModel):
    """One tenant's held workspace storage on one UTC day."""

    date: str = Field(..., description="UTC day (YYYY-MM-DD)", json_schema_extra={"example": "2026-10-07"})
    tenant_id: str = Field(..., description="Tenant whose parked workspaces held it", json_schema_extra={"example": "acme"})
    gib_days: float = Field(..., description="Storage its parked workspaces' volumes held that day, in GiB-days",
                            json_schema_extra={"example": 2.75})


class SeatUsageResponse(BaseModel):
    """Seat time per day and role from the seat usage record."""

    tenant_id: str = Field(..., description="Tenant queried, or the all-tenants sentinel",
                           json_schema_extra={"example": "acme"})
    start: str = Field(..., description="First UTC day (YYYY-MM-DD)", json_schema_extra={"example": "2026-10-01"})
    days: int = Field(..., description="Number of days covered", json_schema_extra={"example": 7})
    rows: List[SeatUsageDay] = Field(default_factory=list, description="Seat time per day, tenant and role, oldest first")
    storage: List[WorkspaceStorageDay] = Field(
        default_factory=list, description="Parked workspaces' held storage per day and tenant, oldest first")
    packages: List[SeatUsagePackage] = Field(
        default_factory=list,
        description="Seat time and peak memory per tenant, role and package over the window, most GiB-hours first")
    totals: Dict[str, float] = Field(
        default_factory=dict,
        description="Sums over every row: seat_hours, seat_gib_hours, seat_wakes, seat_cold_wakes, workspace_gib_days",
        json_schema_extra={"example": {"seat_hours": 21.5, "seat_gib_hours": 40.0, "seat_wakes": 80, "seat_cold_wakes": 3}},
    )
    aggregated_tenant_ids: Optional[List[str]] = Field(
        None,
        description="Tenants included when tenant_id is the all-tenants sentinel; null for a single-tenant query",
        json_schema_extra={"example": ["acme", "platform"]},
    )


class CostEvent(BaseModel):
    """One model call from the cost record."""
    
    event_id: str = Field(..., description="The call's event id")
    timestamp: str = Field(..., description="Event timestamp (ISO8601)")
    provider: str = Field(..., description="LLM provider")
    model: str = Field(..., description="Model name")
    cost_usd: Optional[float] = Field(
        None,
        description="Cost in USD; null when the model has no price (unknown, not free)",
        json_schema_extra={"example": 0.0042},
    )
    key_source: str = Field(
        "platform",
        description="Whose provider key paid: 'tenant' (the organization's own), 'principal' or 'platform'",
        json_schema_extra={"example": "tenant"},
    )
    billed_usd: Optional[float] = Field(
        None,
        description="What to bill the organization for the call: 0 on its own key; on the platform's key the cost "
                    "plus the markup, less any allowance; null when the cost is unknown",
        json_schema_extra={"example": 0.0},
    )
    cache_savings_usd: Optional[float] = Field(
        0,
        description="USD saved vs full price due to prompt-cache hits (full_cost - cost); null when unpriced",
        json_schema_extra={"example": 0.0012},
    )
    prompt_tokens: int = Field(0, description="Prompt tokens")
    output_tokens: int = Field(0, description="Output tokens")
    reasoning_tokens: int = Field(
        0,
        description="Reasoning / thinking tokens reported by the provider",
        json_schema_extra={"example": 1200},
    )
    cache_read_tokens: int = Field(0, description="Tokens read from provider prompt cache")
    cache_creation_tokens: int = Field(
        0,
        description="Tokens written to provider prompt cache (cache creation / writes)",
    )
    tenant_id: Optional[str] = Field(
        None,
        description="Tenant that incurred this model-usage cost",
        json_schema_extra={"example": "platform"},
    )
    task_id: Optional[str] = Field(None, description="Task ID")
    command_id: Optional[str] = Field(
        None,
        description="Model command ID that produced this usage event",
        json_schema_extra={"example": "a1b2c3d4-e5f6-7890-abcd-ef1234567890"},
    )
    conversation_id: Optional[str] = Field(None, description="Conversation ID")
    principal_id: Optional[str] = Field(
        None,
        description="Principal (user) who invoked the model command for this event",
    )


class ConversationCostResponse(BaseModel):
    """Priced rollup for one conversation (and isolated child conversations)."""

    conversation_id: str = Field(
        ...,
        description="Conversation ID",
        json_schema_extra={"example": "conv-123"},
    )
    event_count: int = Field(
        0,
        description="Number of priced usage events recorded for this conversation",
        json_schema_extra={"example": 4},
    )
    cost_usd: Optional[float] = Field(
        None,
        description=(
            "Estimated USD when priced model calls were recorded. "
            "Omitted when unknown; never means free."
        ),
        json_schema_extra={"example": 0.0412},
    )
    include_children: bool = Field(
        True,
        description="Whether isolated child conversation ids are included in the rollup",
    )


class CostEventsResponse(BaseModel):
    """Response for cost events list."""
    
    events: List[CostEvent] = Field(..., description="List of cost events")
    count: int = Field(..., description="Number of events returned")
    has_more: bool = Field(False, description="Whether more events are available")
    principals: Dict[str, PrincipalLabel] = Field(
        default_factory=dict,
        description="Name and email of each principal on these events that the directory knows, by principal id",
    )
    aggregated_tenant_ids: Optional[List[str]] = Field(
        None,
        description=(
            "Tenants merged into this response when tenant_id is the all-tenants "
            "sentinel; null for a single-tenant query"
        ),
        json_schema_extra={"example": ["acme", "demo", "platform"]},
    )


# =============================================================================
# Endpoints
# =============================================================================

@router.get(
    "/summary",
    response_model=DailyCostSummary,
    summary="Get daily cost summary",
    description="Returns cost summary for the current day or specified date.",
    responses={
        200: {"description": "Cost summary returned successfully"},
        401: {"description": "Not authenticated"},
        403: {"description": "Not authorized to read another tenant's costs"},
        500: {"description": "Internal server error"},
    },
)
async def get_cost_summary(
    date: Optional[str] = Query(
        None,
        description="UTC day in YYYY-MM-DD format (defaults to today in UTC)",
        json_schema_extra={"example": "2026-01-28"},
    ),
    tenant_id: Optional[str] = Query(
        None,
        description=_TENANT_ID_DESCRIPTION,
        json_schema_extra={"example": "platform"},
    ),
    principal: Principal = Depends(get_authenticated_principal),
) -> DailyCostSummary:
    """
    Get daily cost summary for the authenticated tenant.
    
    Returns aggregated cost metrics including:
    - Total cost in USD
    - Token usage breakdown
    - Cache savings
    - Request counts
    
    Use tenant_id to query one tenant ('platform' is the platform's own tenant), or
    the all-tenants sentinel to sum every tenant the caller may see.
    """
    # Resolve before try so exception logging always has a tenant (e.g. import failure).
    tenant_ids, aggregated = _resolve_cost_tenants(tenant_id, principal)
    effective_tenant_id = _aggregate_label(tenant_ids, aggregated)
    try:
        from ....core.cost import get_cost_tracking_service
        
        service = get_cost_tracking_service()
        summaries = [
            service.get_daily_summary(tid, date_key=date) for tid in tenant_ids
        ]

        def _total(field: str, default: Any = 0) -> Any:
            return sum(s.get(field, default) or default for s in summaries)

        default_date = date or datetime.now(timezone.utc).strftime("%Y-%m-%d")
        return DailyCostSummary(
            tenant_id=effective_tenant_id,
            date=summaries[0].get("date", default_date) if summaries else default_date,
            total_cost_usd=_total("total_cost_usd", 0.0),
            model_costs_usd=_total("model_costs_usd", 0.0),
            total_requests=_total("total_requests"),
            total_prompt_tokens=_total("total_prompt_tokens"),
            total_output_tokens=_total("total_output_tokens"),
            total_cache_read_tokens=_total("total_cache_read_tokens"),
            total_cache_creation_tokens=_total("total_cache_creation_tokens"),
            total_reasoning_tokens=_total("total_reasoning_tokens"),
            cache_savings_usd=_total("cache_savings_usd", 0.0),
            aggregated_tenant_ids=tenant_ids if aggregated else None,
        )
        
    except Exception as e:
        logger.error(
            "cost_summary_endpoint_failed",
            error=str(e),
            tenant_id=effective_tenant_id,
        )
        raise HTTPException(status_code=500, detail=f"Failed to get cost summary: {str(e)}")


@router.get(
    "/summary/by_principal",
    response_model=DailyCostSummaryByPrincipal,
    summary="Get daily cost summary by principal",
    description="Returns cost for the day broken down by principal (user who called the model).",
    responses={
        200: {"description": "Cost by principal returned successfully"},
        401: {"description": "Not authenticated"},
        403: {"description": "Not authorized to read another tenant's costs"},
        500: {"description": "Internal server error"},
    },
)
async def get_cost_summary_by_principal(
    date: Optional[str] = Query(
        None,
        description="UTC day in YYYY-MM-DD format (defaults to today in UTC)",
        json_schema_extra={"example": "2026-02-03"},
    ),
    tenant_id: Optional[str] = Query(
        None,
        description=_TENANT_ID_DESCRIPTION,
        json_schema_extra={"example": "platform"},
    ),
    principal: Principal = Depends(get_authenticated_principal),
) -> DailyCostSummaryByPrincipal:
    """
    Get daily cost summary per principal (who invoked the model command).
    
    Use tenant_id to query one tenant ('platform' is the platform's own tenant), or
    the all-tenants sentinel to sum every tenant the caller may see. A principal
    active in several tenants is summed into a single row.
    """
    tenant_ids, aggregated = _resolve_cost_tenants(tenant_id, principal)
    effective_tenant_id = _aggregate_label(tenant_ids, aggregated)
    try:
        from ....core.cost import get_cost_tracking_service

        service = get_cost_tracking_service()
        default_date = date or datetime.now(timezone.utc).strftime("%Y-%m-%d")
        by_principal: Dict[str, float] = {}
        resolved_date = default_date
        for tid in tenant_ids:
            summary = service.get_daily_summary_by_principal(tid, date_key=date)
            resolved_date = summary.get("date", default_date)
            for principal_id, cost in (summary.get("by_principal") or {}).items():
                by_principal[principal_id] = by_principal.get(principal_id, 0.0) + cost

        return DailyCostSummaryByPrincipal(
            tenant_id=effective_tenant_id,
            date=resolved_date,
            by_principal=by_principal,
            principals=await resolve_principals(tenant_ids, by_principal),
            aggregated_tenant_ids=tenant_ids if aggregated else None,
        )

    except Exception as e:
        logger.error(
            "cost_summary_by_principal_endpoint_failed",
            error=str(e),
            tenant_id=effective_tenant_id,
        )
        raise HTTPException(
            status_code=500,
            detail=f"Failed to get cost summary by principal: {str(e)}",
        )


@router.get(
    "/people",
    response_model=PeopleCostResponse,
    response_model_by_alias=True,
    summary="Get spend per person over a range of days",
    description=(
        "What each person's model calls cost from one UTC day to another (both included, 31 days at most), "
        "for one identity provider's people, one person, or everyone in the organization. Ordered by person "
        "id, paged with cursor; the totals cover everyone matched."
    ),
    responses={
        200: {"description": "A page of people and the totals"},
        400: {"description": "A date, range, provider id or cursor that is not valid"},
        401: {"description": "Not authenticated"},
        403: {"description": "Not authorized to read another tenant's costs"},
        500: {"description": "The cost record could not be read"},
    },
)
async def get_people_cost(
    from_date: Optional[str] = Query(None, alias="from", description="First UTC day (YYYY-MM-DD); today when omitted",
                                     json_schema_extra={"example": "2026-12-01"}),
    to_date: Optional[str] = Query(None, alias="to", description="Last UTC day (YYYY-MM-DD); the first day when omitted",
                                   json_schema_extra={"example": "2026-12-31"}),
    provider: Optional[str] = Query(None, description="Only the people this identity provider signed in",
                                    json_schema_extra={"example": "portal"}),
    principal_id: Optional[str] = Query(None, description="Only this person", max_length=512,
                                        json_schema_extra={"example": "idp:portal:user-8841"}),
    limit: int = Query(100, ge=1, le=MAX_PEOPLE_COST_PAGE, description="People a page"),
    cursor: Optional[str] = Query(None, description="next_cursor of the previous page", max_length=1024),
    tenant_id: Optional[str] = Query(None, description="Organization (defaults to the caller's; another needs the platform role)",
                                     json_schema_extra={"example": "acme"}),
    principal: Principal = Depends(get_authenticated_principal),
) -> PeopleCostResponse:
    """Spend, model calls and tokens per person over a range of UTC days.

    An application's backend reads what each of its users cost with ``provider`` set to its identity provider.
    A person appears once they have made a model call in the range; the record trails a call by a few seconds.
    """
    from ....core.security.identity_providers import PROVIDER_ID_PATTERN

    tid = require_tenant_access(principal, tenant_id)
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    first = _utc_day(from_date, "from", today)
    last = _utc_day(to_date, "to", first)
    days = (datetime.strptime(last, "%Y-%m-%d") - datetime.strptime(first, "%Y-%m-%d")).days + 1
    if days < 1:
        raise HTTPException(status_code=400, detail="to must not be before from")
    if days > MAX_PEOPLE_COST_DAYS:
        raise HTTPException(status_code=400, detail=f"A call covers {MAX_PEOPLE_COST_DAYS} days at most; this one asks for {days}")
    if provider is not None and not PROVIDER_ID_PATTERN.fullmatch(provider):
        raise HTTPException(status_code=400, detail="provider must be an identity provider's id (a-z, 0-9 and '-')")
    after = _people_position(cursor)
    try:
        import asyncio

        from ....core.cost import get_cost_tracking_service

        found = await asyncio.to_thread(
            get_cost_tracking_service().get_people_spend, tid, first, last, provider=provider,
            principal_id=principal_id, after=after, limit=limit + 1)
    except Exception as e:
        logger.error("cost_people_endpoint_failed", tenant_id=tid, error=str(e), error_type=type(e).__name__,
                     exc_info=True)
        raise HTTPException(status_code=500, detail="The cost record could not be read")
    rows, totals = found["people"], found["totals"]
    page = rows[:limit]
    return PeopleCostResponse.model_validate(dict(
        tenant_id=tid,
        from_date=first,
        to_date=last,
        people=[PersonCost(**row) for row in page],
        total_people=totals["people"],
        total_cost_usd=totals["cost_usd"],
        total_requests=totals["requests"],
        total_tokens=totals["total_tokens"],
        next_cursor=_people_cursor(page[-1]["principal_id"]) if len(rows) > limit and page else None,
    ))


@router.get(
    "/usage",
    response_model=UsageSummary,
    summary="Get usage summary with budget status",
    description=(
        "Returns a day's spend, requests, tokens, seat time (seat_hours, seat_gib_hours, seat_wakes, "
        "seat_cold_wakes) and held workspace storage (workspace_gib_days) and its month's up to the end of that "
        "day, from the cost, seat usage and workspace storage records "
        "(calls and runs reach them within about 30 seconds), with the tenant's budget limits and status."
    ),
    responses={
        200: {"description": "Usage summary returned successfully"},
        401: {"description": "Not authenticated"},
        403: {"description": "Not authorized to read another tenant's costs"},
        500: {"description": "Internal server error"},
    },
)
async def get_usage_summary(
    date: Optional[str] = Query(
        None,
        description="UTC day in YYYY-MM-DD format (defaults to today in UTC)",
    ),
    tenant_id: Optional[str] = Query(
        None,
        description=_TENANT_ID_DESCRIPTION,
        json_schema_extra={"example": "platform"},
    ),
    principal: Principal = Depends(get_authenticated_principal),
) -> UsageSummary:
    """
    Get usage summary with budget status for the authenticated tenant.
    
    Returns:
    - Daily and monthly usage stats
    - Budget limits and thresholds
    - Budget status (ok, warning, critical, exceeded)

    Budgets are configured per tenant, so an all-tenants query sums usage but
    returns no limits and a ``not_applicable`` status rather than inventing a
    combined budget.
    """
    tenant_ids, aggregated = _resolve_cost_tenants(tenant_id, principal)
    effective_tenant_id = _aggregate_label(tenant_ids, aggregated)
    try:
        from ....core.cost import get_budget_enforcer, get_cost_tracking_service

        service = get_cost_tracking_service()
        default_date = date or datetime.now(timezone.utc).strftime("%Y-%m-%d")

        if aggregated:
            daily_totals: Dict[str, Any] = {}
            monthly_totals: Dict[str, Any] = {}
            resolved_date = default_date
            for tid in tenant_ids:
                summary = service.get_usage_summary(tid, date_key=default_date)
                resolved_date = summary.get("date", default_date)
                for source, totals in (
                    (summary.get("daily") or {}, daily_totals),
                    (summary.get("monthly") or {}, monthly_totals),
                ):
                    for field, value in source.items():
                        if isinstance(value, (int, float)):
                            totals[field] = totals.get(field, 0) + value

            return UsageSummary(
                tenant_id=effective_tenant_id,
                date=resolved_date,
                daily=daily_totals,
                monthly=monthly_totals,
                limits={},
                budget_status="not_applicable",
                aggregated_tenant_ids=tenant_ids,
            )

        summary = service.get_usage_summary(effective_tenant_id, date_key=default_date)
        limits = get_budget_enforcer().get_limits(effective_tenant_id)

        daily = summary.get("daily", {})
        monthly = summary.get("monthly", {})
        return UsageSummary(
            tenant_id=effective_tenant_id,
            date=summary.get("date", default_date),
            daily=daily,
            monthly=monthly,
            limits=limits,
            budget_status=budget_status(limits, daily.get("cost_usd", 0), monthly.get("cost_usd", 0)),
        )
        
    except Exception as e:
        logger.error(
            "usage_summary_endpoint_failed",
            error=str(e),
            tenant_id=effective_tenant_id,
        )
        raise HTTPException(status_code=500, detail=f"Failed to get usage summary: {str(e)}")


def _with_suggestion(row: Dict[str, Any]) -> Dict[str, Any]:
    """A package row with its peak against its limit and whether it needs a larger class (``size_suggestion``)."""
    from ....core.bundles.seat_settings import size_suggestion
    from ....core.distributed.seats.roles import SIZE_CLASSES, bundle_process_memory_mib

    size = SIZE_CLASSES.get(row.get("size_class") or "")
    limit = (bundle_process_memory_mib(row["size_class"]) if row.get("role") == "bundle" else size.mem_mib) if size else 0
    peak = row.get("peak_mib")
    return {**row, "peak_percent": round(100 * peak / limit) if peak and limit else None,
            "suggestion": size_suggestion(row.get("role") or "", row.get("size_class") or "", peak,
                                          int(row.get("oom_kills") or 0))}


@router.get(
    "/seats",
    response_model=SeatUsageResponse,
    summary="Get seat time per day and role",
    description=(
        "Returns seat-hours, committed GiB-hours, wakes and cold wakes per UTC day, tenant and seat role from the "
        "seat usage record (runs reach it within about 30 seconds; a running seat counts up to now), and the "
        "storage parked workspaces' volumes held per day and tenant in GiB-days (metered every 5 minutes), and seat "
        "time per package with the largest peak memory and the out-of-memory kills its runs reported."
    ),
    responses={
        200: {"description": "Seat usage returned successfully"},
        400: {"description": "Invalid start date"},
        401: {"description": "Not authenticated"},
        403: {"description": "Not authorized to read another tenant's usage"},
        500: {"description": "Internal server error"},
    },
)
async def get_seat_usage(
    start: Optional[str] = Query(
        None,
        description="First UTC day, YYYY-MM-DD (defaults to the last ``days`` days, today included)",
        json_schema_extra={"example": "2026-10-01"},
    ),
    days: int = Query(7, description="Number of days", ge=1, le=92),
    tenant_id: Optional[str] = Query(
        None,
        description=_TENANT_ID_DESCRIPTION,
        json_schema_extra={"example": "platform"},
    ),
    principal: Principal = Depends(get_authenticated_principal),
) -> SeatUsageResponse:
    """
    Get seat time per day and role for the authenticated tenant.

    Each run counts for the part of it inside each day. Wakes are runs that
    began that day; cold wakes restored a golden instead of the tenant's own
    version. Seats not yet claimed by a tenant count under ``platform``.
    ``storage`` is what the tenant's parked workspaces held per day;
    ``packages`` is seat time per package with what its runs used.
    """
    tenant_ids, aggregated = _resolve_cost_tenants(tenant_id, principal)
    effective_tenant_id = _aggregate_label(tenant_ids, aggregated)
    if start:
        try:
            first = datetime.strptime(start, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        except ValueError:
            raise HTTPException(status_code=400, detail="start must be YYYY-MM-DD")
    else:
        today = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
        first = today - timedelta(days=days - 1)
    start_key = first.strftime("%Y-%m-%d")
    try:
        from ....core.cost import get_cost_tracking_service

        service = get_cost_tracking_service()
        rows: List[Dict[str, Any]] = []
        storage: List[Dict[str, Any]] = []
        packages: List[Dict[str, Any]] = []
        for tid in tenant_ids:
            rows.extend(service.get_seat_usage(tid, start_key, days))
            storage.extend(service.get_workspace_storage(tid, start_key, days))
            packages.extend(service.get_seat_packages(tid, start_key, days))
        packages.sort(key=lambda r: (-r["seat_gib_hours"], r["tenant_id"], r["role"], r["package"]))
        rows.sort(key=lambda r: (r["date"], r["tenant_id"], r["role"]))
        storage.sort(key=lambda r: (r["date"], r["tenant_id"]))
        totals: Dict[str, float] = {}
        for row in rows:
            for name in ("seat_hours", "seat_gib_hours", "seat_wakes", "seat_cold_wakes"):
                totals[name] = round(totals.get(name, 0) + row[name], 4)
        totals["workspace_gib_days"] = round(sum(row["gib_days"] for row in storage), 4)
        return SeatUsageResponse(
            tenant_id=effective_tenant_id,
            start=start_key,
            days=days,
            rows=[SeatUsageDay(**row) for row in rows],
            storage=[WorkspaceStorageDay(**row) for row in storage],
            packages=[SeatUsagePackage(**_with_suggestion(row)) for row in packages],
            totals=totals,
            aggregated_tenant_ids=tenant_ids if aggregated else None,
        )
    except Exception as e:
        logger.error("seat_usage_endpoint_failed", error=str(e), tenant_id=effective_tenant_id)
        raise HTTPException(status_code=500, detail=f"Failed to get seat usage: {str(e)}")


@router.get(
    "/budget",
    response_model=BudgetConfig,
    summary="Get budget configuration",
    description="Returns current budget configuration for the tenant.",
    responses={
        200: {"description": "Budget configuration returned successfully"},
        401: {"description": "Not authenticated"},
        500: {"description": "Internal server error"},
    },
)
async def get_budget_config(
    principal: Principal = Depends(get_authenticated_principal),
) -> BudgetConfig:
    """
    Get budget configuration for the authenticated tenant.
    """
    try:
        from ....core.cost import get_budget_enforcer
        
        tenant_id = require_tenant_access(principal, None)
        
        limits = get_budget_enforcer().get_limits(tenant_id)

        return BudgetConfig(tenant_id=tenant_id, **limits)
        
    except Exception as e:
        logger.error(
            "budget_config_endpoint_failed",
            error=str(e),
            tenant_id=principal.tenant_id,
        )
        raise HTTPException(status_code=500, detail=f"Failed to get budget config: {str(e)}")


@router.put(
    "/budget", dependencies=[Depends(publishes("budget", get_authenticated_principal))],
    response_model=BudgetConfig,
    summary="Update budget configuration",
    description="Update budget configuration for the caller's tenant. Needs tenant-admin of the tenant.",
    responses={
        200: {"description": "Budget configuration updated successfully"},
        401: {"description": "Not authenticated"},
        403: {"description": "Not the tenant's admin"},
        500: {"description": "Internal server error"},
    },
)
async def update_budget_config(
    config: BudgetConfigUpdate,
    principal: Principal = Depends(get_authenticated_principal),
) -> BudgetConfig:
    """
    Update budget configuration for the authenticated tenant.

    Needs ``tenant-admin`` of the tenant.
    """
    tenant_id = require_tenant_admin(principal, None)
    try:
        from ....core.cost import get_budget_enforcer
        
        enforcer = get_budget_enforcer()
        
        # A field left out keeps its current value; 0 clears a limit.
        limits = enforcer.get_limits(tenant_id)
        limits.update(config.model_dump(exclude_none=True))
        if limits.get("alert_threshold_pct") is None:
            limits["alert_threshold_pct"] = 80.0

        enforcer.set_budget_config(tenant_id=tenant_id, **limits)
        logger.info("budget_config_updated", tenant_id=tenant_id, updated_by=principal.id, **limits)

        return BudgetConfig(tenant_id=tenant_id, **enforcer.get_limits(tenant_id))
        
    except Exception as e:
        logger.error(
            "budget_config_update_failed",
            error=str(e),
            tenant_id=principal.tenant_id,
        )
        raise HTTPException(status_code=500, detail=f"Failed to update budget config: {str(e)}")


@router.get(
    "/events",
    response_model=CostEventsResponse,
    summary="Get cost events",
    description="Returns recent priced model calls from the cost record, newest first.",
    responses={
        200: {"description": "Cost events returned successfully"},
        401: {"description": "Not authenticated"},
        403: {"description": "Not authorized to read another tenant's costs"},
        500: {"description": "Internal server error"},
    },
)
async def get_cost_events(
    count: int = Query(100, description="Maximum number of events to return", ge=1, le=1000),
    before: Optional[datetime] = Query(
        None,
        description="Only calls older than this time (ISO 8601): the last event's timestamp from the previous page",
        json_schema_extra={"example": "2026-10-03T12:00:00+00:00"},
    ),
    tenant_id: Optional[str] = Query(
        None,
        description=_TENANT_ID_DESCRIPTION,
        json_schema_extra={"example": "platform"},
    ),
    principal: Principal = Depends(get_authenticated_principal),
) -> CostEventsResponse:
    """
    Get recent cost events for the authenticated tenant.

    Returns priced model calls from the cost record, newest first; page with
    ``before``. Calls reach the record within about 30 seconds. An
    all-tenants query merges each tenant's calls and returns the newest
    across all of them.
    """
    tenant_ids, aggregated = _resolve_cost_tenants(tenant_id, principal)
    effective_tenant_id = _aggregate_label(tenant_ids, aggregated)
    try:
        from ....core.cost import get_cost_tracking_service
        
        service = get_cost_tracking_service()
        raw_events: List[Dict[str, Any]] = []
        for tid in tenant_ids:
            raw_events.extend(service.get_cost_events(tenant_id=tid, count=count + 1, before=before))

        if aggregated:
            # Reads are per tenant, so a merged view needs an explicit sort;
            # timestamps are ISO8601 and therefore lexicographically ordered.
            raw_events.sort(key=lambda item: item.get("timestamp", ""), reverse=True)
        
        # Check if there are more events
        has_more = len(raw_events) > count
        if has_more:
            raw_events = raw_events[:count]
        
        events = []
        for data in raw_events:
            events.append(CostEvent(
                event_id=str(data.get("event_id") or ""),
                timestamp=data.get("timestamp", ""),
                provider=data.get("provider", "unknown"),
                model=data.get("model", "unknown"),
                cost_usd=_maybe_float(data.get("cost_usd")),
                key_source=str(data.get("key_source") or "platform"),
                billed_usd=_maybe_float(data.get("billed_usd")),
                cache_savings_usd=_maybe_float(data.get("cache_savings_usd")),
                prompt_tokens=int(data.get("prompt_tokens", 0)),
                output_tokens=int(data.get("output_tokens", 0)),
                reasoning_tokens=int(data.get("reasoning_tokens", 0)),
                cache_read_tokens=int(data.get("cache_read_tokens", 0)),
                cache_creation_tokens=int(data.get("cache_creation_tokens", 0)),
                tenant_id=data.get("tenant_id") or None,
                task_id=data.get("task_id") or None,
                command_id=data.get("command_id") or None,
                conversation_id=data.get("conversation_id") or None,
                principal_id=data.get("principal_id") or None,
            ))
        
        return CostEventsResponse(
            events=events,
            count=len(events),
            has_more=has_more,
            principals=await resolve_principals(tenant_ids, (event.principal_id for event in events)),
            aggregated_tenant_ids=tenant_ids if aggregated else None,
        )
        
    except Exception as e:
        logger.error(
            "cost_events_endpoint_failed",
            error=str(e),
            tenant_id=effective_tenant_id,
        )
        raise HTTPException(status_code=500, detail=f"Failed to get cost events: {str(e)}")


@router.get(
    "/conversation/{conversation_id}",
    response_model=ConversationCostResponse,
    summary="Get conversation cost summary",
    description=(
        "Estimated USD for one conversation. Includes isolated child "
        "conversations. cost_usd is omitted when unknown (not free)."
    ),
    responses={
        200: {"description": "Conversation cost returned"},
        401: {"description": "Not authenticated"},
        403: {"description": "Not authorized to read another tenant's costs"},
    },
)
async def get_conversation_cost(
    conversation_id: str,
    include_children: bool = Query(
        True,
        description="Include isolated child conversation ids in the rollup",
    ),
    tenant_id: Optional[str] = Query(
        None,
        description=_TENANT_ID_DESCRIPTION,
        json_schema_extra={"example": "platform"},
    ),
    principal: Principal = Depends(get_authenticated_principal),
) -> ConversationCostResponse:
    """Return the priced conversation rollup for Chat Explorer and ops clients."""
    tenant_ids, aggregated = _resolve_cost_tenants(tenant_id, principal)
    if aggregated or len(tenant_ids) != 1:
        raise HTTPException(
            status_code=400,
            detail="Conversation cost is scoped to one tenant",
        )
    cid = (conversation_id or "").strip()
    if not cid:
        raise HTTPException(status_code=400, detail="conversation_id is required")
    try:
        from motet.core.conversations.transcript_storage import coerce_cost_usd
        from motet.core.cost import get_cost_tracking_service

        summary = get_cost_tracking_service().get_conversation_cost_summary(
            tenant_ids[0],
            cid,
            include_children=include_children,
        )
        event_count = int(summary.get("event_count") or 0)
        priced_count = int(summary.get("priced_event_count") or 0)
        priced = coerce_cost_usd(summary.get("cost_usd")) if priced_count > 0 else None
        return ConversationCostResponse(
            conversation_id=cid,
            event_count=event_count,
            cost_usd=priced,
            include_children=include_children,
        )
    except Exception as e:
        logger.error(
            "conversation_cost_endpoint_failed",
            error=str(e),
            conversation_id=cid,
            tenant_id=tenant_ids[0],
        )
        raise HTTPException(status_code=500, detail=f"Failed to get conversation cost: {str(e)}")


__all__ = ["router"]
