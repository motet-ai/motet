"""
Motet - Budget Enforcer

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-07

Description:
    Budget enforcement for an organization's model spend.

    Implements budget enforcement with:
    - Pre-execution budget checking (block/throttle/warn), naming the limit
    - Post-execution usage recording, in total and per principal
    - The organization's daily and monthly limits, and a daily and a monthly
      limit for each principal (a person or a service-account token)
    - A daily and a monthly limit for each of the organization's identity
      providers: what all the people that provider signed in spend together
    - Usage counters in Valkey, one pipeline per priced call

    Uses canonical LLMUsage for cost estimation.

Dependencies:
    - motet.core.types: Canonical LLMUsage type
    - motet.core.cost.cost_calculator: CostCalculator for cost estimation
    - motet.core.distributed.redis_manager: the Valkey client for counters and limits
    - motet.core.cost.budget_record: the limits' record and every budget key name

Usage:
    from motet.core.cost.budget_enforcer import (
        BudgetEnforcer,
        get_budget_enforcer,
        EnforcementAction,
    )
    
    # Check if request should proceed
    enforcer = get_budget_enforcer()
    decision = enforcer.check_budget("tenant-123", principal_id="user:alice")

    if decision.action == EnforcementAction.BLOCK:
        message = budget_refusal_message(decision.limit_type, decision.limit_usd)
    
    # After successful request, record usage
    enforcer.record_usage(
        tenant_id="tenant-123",
        usage=response.usage,
        provider="openai",
        model="gpt-4o-mini",
    )

Notes:
    - Budget limits are a catalog record (``budget_record``) the API writes
      and the platform projects to ``{tenant}:budget:config:{tenant}``,
      which this reads; the usage counters are Valkey, incremented on each
      call and rebuilt from the cost record after Valkey loses them. They
      exist for enforcement only (today and this month); usage reports
      read the cost record (``CostTrackingService.get_usage_summary``)
    - Every limit set is checked; the decision is the worst (block, then
      throttle at 95%, then warn at the alert threshold) and names its limit
    - A principal's spend is the ``by_principal`` counter, keyed
      ``principal_field`` (no colons); a call with no principal meets only
      the organization's limits
    - A provider's spend is the ``by_provider`` counter, keyed by the
      provider id its people's principal ids carry; its limits are fields
      of the projected config (``provider_limit_field``). A block on one
      stops that provider's people only
    - ``budget_refusal_message`` is the text a person sees, and
      ``BUDGET_REFUSAL_RE`` finds it in a failure's text
    - Redis reads/writes on the inference path go through the portal-aware
      client facade (get_portal_redis_client): async client on a command
      portal, sync client off-portal
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Dict, Optional, cast
import structlog

from ..types import LLMUsage
from ..distributed.redis_manager import (
    PortalRedisClient,
    get_portal_redis_client,
    get_sync_redis_client,
)
from ..distributed.tenant_keys import hgetall_or_empty
from ..utils.redis_decode import redis_text
from .budget_record import (
    DAILY_TTL_SECONDS, MONTHLY_TTL_SECONDS, config_key, counter_keys, get_budget_record, project_budget,
    provider_limit_field,
)
from ..security.provider_principals import provider_id_of
from .cost_calculator import get_cost_calculator

logger = structlog.get_logger(__name__)


class EnforcementAction(str, Enum):
    """Budget enforcement actions."""
    ALLOW = "allow"      # Proceed normally
    WARN = "warn"        # Proceed but log warning (approaching limit)
    THROTTLE = "throttle"  # Proceed but rate-limit (near limit)
    BLOCK = "block"      # Block request (limit exceeded)


class BudgetExceededError(Exception):
    """Raised when a model call would pass a budget limit; the message is the one the person sees."""

    def __init__(
        self,
        message: str,
        tenant_id: str,
        current_usage: float,
        limit: float,
        limit_type: str,
    ):
        super().__init__(message)
        self.tenant_id = tenant_id
        self.current_usage = current_usage
        self.limit = limit
        self.limit_type = limit_type


# Each limit a budget can set, with the record field that holds it. ``person_*``
# limits cap each principal (a person or a service-account token) on its own.
LIMIT_FIELDS: tuple = (
    ("daily", "daily_limit_usd"),
    ("monthly", "monthly_limit_usd"),
    ("person_daily", "person_daily_limit_usd"),
    ("person_monthly", "person_monthly_limit_usd"),
)
# An identity provider's own limits cap what all its people spend together.
PROVIDER_PERIODS: tuple = ("daily", "monthly")


def limits_for(principal_id: Optional[str]) -> tuple:
    """Every (limit type, config field) a call by ``principal_id`` is checked against."""
    provider_id = provider_id_of(principal_id)
    if not provider_id:
        return LIMIT_FIELDS
    return LIMIT_FIELDS + tuple(
        (f"provider_{period}", provider_limit_field(period, provider_id)) for period in PROVIDER_PERIODS)


_ACTION_RANK = (EnforcementAction.ALLOW, EnforcementAction.WARN, EnforcementAction.THROTTLE, EnforcementAction.BLOCK)


@dataclass(frozen=True)
class BudgetDecision:
    """What a budget check decided, and the limit that decided it (``None`` when allowed)."""

    action: EnforcementAction
    limit_type: Optional[str] = None
    limit_usd: float = 0.0
    spent_usd: float = 0.0


def budget_refusal_message(limit_type: str, limit_usd: float) -> str:
    """What a person sees when ``limit_type`` refuses their model call."""
    period = "monthly" if limit_type.endswith("monthly") else "daily"
    resets = "on the 1st at 00:00 UTC" if period == "monthly" else "at 00:00 UTC"
    if limit_type.startswith("person_"):
        reached = f"You've reached your {period} spending limit in this organization"
    elif limit_type.startswith("provider_"):
        reached = f"This application has reached its {period} spending limit"
    else:
        reached = f"This organization has reached its {period} spending limit"
    return f"{reached} (${limit_usd:,.2f}). It resets {resets}; an admin can raise it."


# Finds a refusal message in a failure's text (it crosses workers as text).
BUDGET_REFUSAL_RE = re.compile(
    r"(?:You've reached your|This (?:organization|application) has reached its) (?:daily|monthly) spending limit"
    r"[^.]*\(\$[\d,]+\.\d{2}\)\. It resets [^;]+; an admin can raise it\."
)


def principal_field(principal_id: Optional[str]) -> str:
    """The hash field a principal's spend is counted under (no colons)."""
    return (principal_id or "anonymous").replace(":", "_") or "anonymous"


class BudgetEnforcer:
    """
    Real-time budget enforcement and usage tracking (ADR-0018).
    
    Uses Redis for persistent budget tracking with:
    - Daily and monthly budget limits
    - Alert threshold configuration
    - Usage recording for budget tracking
    
    All Redis operations use get_sync_redis_client() per AGENTS.md.
    """
    
    def __init__(self, client_id: str = "budget_enforcer"):
        """
        Initialize BudgetEnforcer.
        
        Args:
            client_id: Redis client identifier for connection pooling
        """
        self.client_id = client_id
        self.cost_calculator = get_cost_calculator()

    def _portal_client(self) -> PortalRedisClient:
        """Portal-aware Redis client pinned to this service's sync client."""
        return get_portal_redis_client(
            self.client_id, sync_client=get_sync_redis_client(self.client_id)
        )

    def check_budget(
        self,
        tenant_id: str,
        estimated_usage: Optional[LLMUsage] = None,
        provider: str = "openai",
        model: str = "gpt-4o-mini",
        principal_id: Optional[str] = None,
    ) -> BudgetDecision:
        """
        Check a model call against the tenant's budget limits.

        Every limit set is checked: the organization's daily and monthly
        totals and, for a call made for ``principal_id``, that principal's
        daily and monthly spend and, when an identity provider signed them
        in, that provider's. Today's spend plus the call's estimate at
        100% of a limit blocks, at 95% throttles, at the alert threshold
        warns; the decision is the worst of them, naming its limit. A call
        with no principal is checked against the organization's limits only.
        A store that cannot be read allows the call and raises an alarm.
        """
        try:
            limit_fields = limits_for(principal_id)
            budget_config = self._get_budget_config(tenant_id, limit_fields)
            if not budget_config:
                return BudgetDecision(EnforcementAction.ALLOW)

            spent = self.current_usage(tenant_id, principal_id=principal_id)
            estimated_cost = 0.0
            if estimated_usage:
                # Pre-call estimate: suppress cost_calculated so the log stream
                # keeps one line per actual LLM call (see CostCalculator).
                estimated_cost = self.cost_calculator.calculate_cost_canonical(
                    provider=provider,
                    model=model,
                    usage=estimated_usage,
                    tenant_id=tenant_id,
                    log_event=False,
                )
            alert_threshold = float(budget_config.get("alert_threshold_pct", 80.0))

            worst = BudgetDecision(EnforcementAction.ALLOW)
            for limit_type, field_name in limit_fields:
                limit = budget_config.get(field_name)
                current = spent.get(f"{limit_type}_cost_usd")
                if not limit or current is None:
                    continue
                pct = (current + estimated_cost) / limit * 100
                action = (EnforcementAction.BLOCK if pct >= 100 else EnforcementAction.THROTTLE if pct >= 95
                          else EnforcementAction.WARN if pct >= alert_threshold else EnforcementAction.ALLOW)
                if _ACTION_RANK.index(action) > _ACTION_RANK.index(worst.action):
                    worst = BudgetDecision(action, limit_type, float(limit), current)
            if worst.action is not EnforcementAction.ALLOW:
                logger.warning(
                    f"budget_{worst.limit_type}_{worst.action.value}",
                    tenant_id=tenant_id,
                    principal_id=principal_id if (worst.limit_type or "").startswith("person_") else None,
                    spent_usd=worst.spent_usd,
                    estimated_usd=estimated_cost,
                    limit=worst.limit_usd,
                )
            return worst

        except Exception as e:
            # The call goes through unmetered (fail-open): an alarm, so the open guard is seen.
            from motet.core.distributed.alarms import BUDGET_CHECK_FAILED_OPEN, raise_alarm

            raise_alarm(BUDGET_CHECK_FAILED_OPEN, tenant_id, error=str(e), error_type=type(e).__name__)
            return BudgetDecision(EnforcementAction.ALLOW)
    
    def record_usage(
        self,
        tenant_id: str,
        usage: LLMUsage,
        provider: str,
        model: str,
        task_id: Optional[str] = None,
        command_id: Optional[str] = None,
        principal_id: Optional[str] = None,
        cost_usd: Optional[float] = None,
    ) -> float:
        """
        Record usage against tenant budget using canonical LLMUsage.
        
        Called after successful LLM calls to update budget tracking.
        When principal_id is provided, usage is also attributed to that principal.
        
        Args:
            tenant_id: Tenant identifier
            usage: Canonical LLMUsage from LLMResponse
            provider: Provider name
            model: Model name
            task_id: Optional task ID for correlation
            command_id: Optional command ID for correlation
            principal_id: Optional principal (user) who invoked the model command
            cost_usd: The call's recorded cost, when the caller priced it (a
                tenant's own price, say); else the catalog price, 0 when none
            
        Returns:
            Cost in USD that was recorded
        """
        try:
            if cost_usd is None:
                # Recomputation for budget attribution; CostTrackingService already
                # logged cost_calculated for this call.
                cost_usd = self.cost_calculator.calculate_cost_canonical(
                    provider=provider,
                    model=model,
                    usage=usage,
                    tenant_id=tenant_id,
                    log_event=False,
                )
            
            redis = self._portal_client()
            principal = principal_field(principal_id)
            keys = counter_keys(tenant_id, datetime.now(timezone.utc))
            daily_key, daily_by_principal_key = keys["daily"], keys["daily_by_principal"]
            monthly_key, monthly_by_principal_key = keys["monthly"], keys["monthly_by_principal"]

            # One pipeline, portal-aware so the post-inference rollup never
            # blocks the Taskiq loop.
            pipe = redis.pipeline()

            # Update daily usage in Redis (tenant-level)
            pipe.hincrbyfloat(daily_key, "cost_usd", cost_usd)
            pipe.hincrby(daily_key, "requests", 1)
            pipe.hincrby(daily_key, "tokens", usage.total_tokens or 0)
            pipe.expire(daily_key, DAILY_TTL_SECONDS)

            # Per-principal daily usage (cost by principal who called the model)
            pipe.hincrbyfloat(daily_by_principal_key, principal, cost_usd)
            pipe.expire(daily_by_principal_key, DAILY_TTL_SECONDS)

            # Update monthly usage (tenant-level)
            pipe.hincrbyfloat(monthly_key, "cost_usd", cost_usd)
            pipe.hincrby(monthly_key, "requests", 1)
            pipe.hincrby(monthly_key, "tokens", usage.total_tokens or 0)
            pipe.expire(monthly_key, MONTHLY_TTL_SECONDS)

            # Per-principal monthly usage
            pipe.hincrbyfloat(monthly_by_principal_key, principal, cost_usd)
            pipe.expire(monthly_by_principal_key, MONTHLY_TTL_SECONDS)

            # What the person's identity provider's people spend together
            provider_id = provider_id_of(principal_id)
            if provider_id:
                for period, ttl in (("daily", DAILY_TTL_SECONDS), ("monthly", MONTHLY_TTL_SECONDS)):
                    pipe.hincrbyfloat(keys[f"{period}_by_provider"], provider_id, cost_usd)
                    pipe.expire(keys[f"{period}_by_provider"], ttl)

            pipe.execute()
            
            logger.debug(
                "budget_usage_recorded",
                tenant_id=tenant_id,
                principal_id=principal_id,
                provider=provider,
                model=model,
                cost_usd=cost_usd,
                task_id=task_id,
                command_id=command_id,
            )
            
            return cost_usd
            
        except Exception as e:
            # Log but don't fail on usage recording
            logger.error(
                "budget_usage_record_failed",
                tenant_id=tenant_id,
                provider=provider,
                model=model,
                error=str(e),
                error_type=type(e).__name__,
                exc_info=True,
            )
            return 0.0
    
    def get_limits(self, tenant_id: str) -> Dict[str, Any]:
        """The tenant's budget limits (None when unset) and alert threshold, from the projected config."""
        config = self._get_budget_config(tenant_id) or {}
        limits: Dict[str, Any] = {field_name: config.get(field_name) for _, field_name in LIMIT_FIELDS}
        limits["alert_threshold_pct"] = config.get("alert_threshold_pct", 80.0)
        return limits

    def set_budget_config(
        self,
        tenant_id: str,
        daily_limit_usd: Optional[float] = None,
        monthly_limit_usd: Optional[float] = None,
        alert_threshold_pct: float = 80.0,
        person_daily_limit_usd: Optional[float] = None,
        person_monthly_limit_usd: Optional[float] = None,
    ) -> None:
        """
        Set budget configuration for a tenant.
        
        Args:
            tenant_id: Tenant identifier
            daily_limit_usd: Daily spending limit in USD (None or 0 = unlimited)
            monthly_limit_usd: Monthly spending limit in USD (None or 0 = unlimited)
            alert_threshold_pct: Percentage of limit to trigger warning (default 80%)
            person_daily_limit_usd: Each principal's daily limit in USD (None or 0 = none)
            person_monthly_limit_usd: Each principal's monthly limit in USD (None or 0 = none)
        """
        try:
            limits = {
                "daily_limit_usd": daily_limit_usd,
                "monthly_limit_usd": monthly_limit_usd,
                "person_daily_limit_usd": person_daily_limit_usd,
                "person_monthly_limit_usd": person_monthly_limit_usd,
            }
            config = {
                **{field_name: str(value) if value else "" for field_name, value in limits.items()},
                "alert_threshold_pct": str(alert_threshold_pct),
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
            record = get_budget_record()
            record.put(tenant_id, config)
            # Seats read the projection; the platform's reconcile repairs a failed one.
            project_budget(get_sync_redis_client(self.client_id), record, tenant_id)

            logger.info(
                "budget_config_set",
                tenant_id=tenant_id,
                **limits,
                alert_threshold_pct=alert_threshold_pct,
            )

        except Exception as e:
            logger.error(
                "budget_config_set_failed",
                tenant_id=tenant_id,
                error=str(e),
                exc_info=True,
            )
            raise

    def _get_budget_config(self, tenant_id: str, limit_fields: tuple = LIMIT_FIELDS) -> Optional[Dict[str, Any]]:
        """The tenant's projected limits: each of ``limit_fields`` that is set, and the alert threshold."""
        try:
            data = cast(Dict[str, str], hgetall_or_empty(self._portal_client(), config_key(tenant_id)))
            
            if not data:
                return None
            
            # Parse config values
            config: Dict[str, Any] = {
                field_name: float(data[field_name]) for _, field_name in limit_fields if data.get(field_name)
            }
            config["alert_threshold_pct"] = float(data.get("alert_threshold_pct", 80.0))
            
            return config
            
        except Exception as e:
            # A store failure is not "no budget": the caller decides (check_budget raises its fail-open alarm).
            logger.error("budget_config_get_failed", tenant_id=tenant_id, error=str(e), error_type=type(e).__name__)
            raise
    
    def current_usage(self, tenant_id: str, principal_id: Optional[str] = None) -> Dict[str, float]:
        """Today's and this month's spend from the enforcement counters (not the record).

        With ``principal_id``, also that principal's (``person_daily_cost_usd``,
        ``person_monthly_cost_usd``) and, when an identity provider signed
        them in, that provider's (``provider_daily_cost_usd``,
        ``provider_monthly_cost_usd``).
        """
        try:
            redis = self._portal_client()
            keys = counter_keys(tenant_id, datetime.now(timezone.utc))
            daily_data = hgetall_or_empty(redis, keys["daily"])
            monthly_data = hgetall_or_empty(redis, keys["monthly"])
            usage = {
                "daily_cost_usd": float((daily_data or {}).get("cost_usd") or 0),
                "monthly_cost_usd": float((monthly_data or {}).get("cost_usd") or 0),
            }
            if principal_id:
                field_name = principal_field(principal_id)
                pipe = redis.pipeline(transaction=False)
                pipe.hget(keys["daily_by_principal"], field_name)
                pipe.hget(keys["monthly_by_principal"], field_name)
                daily_own, monthly_own = pipe.execute()
                usage["person_daily_cost_usd"] = float(redis_text(daily_own) if daily_own is not None else 0)
                usage["person_monthly_cost_usd"] = float(redis_text(monthly_own) if monthly_own is not None else 0)
                provider_id = provider_id_of(principal_id)
                if provider_id:
                    pipe = redis.pipeline(transaction=False)
                    for period in PROVIDER_PERIODS:
                        pipe.hget(keys[f"{period}_by_provider"], provider_id)
                    for period, held in zip(PROVIDER_PERIODS, pipe.execute()):
                        usage[f"provider_{period}_cost_usd"] = float(redis_text(held) if held is not None else 0)
            return usage
            
        except Exception as e:
            # A store failure is not zero spend: the caller decides (check_budget raises its fail-open alarm).
            logger.error("budget_current_usage_failed", tenant_id=tenant_id, error=str(e), error_type=type(e).__name__)
            raise


# =============================================================================
# Singleton Instance
# =============================================================================

_budget_enforcer_instance: Optional[BudgetEnforcer] = None


def get_budget_enforcer() -> BudgetEnforcer:
    """
    Get the singleton BudgetEnforcer instance.
    
    Returns:
        BudgetEnforcer singleton instance
    """
    global _budget_enforcer_instance
    if _budget_enforcer_instance is None:
        _budget_enforcer_instance = BudgetEnforcer()
    return _budget_enforcer_instance


__all__ = [
    "EnforcementAction",
    "BudgetExceededError",
    "BudgetEnforcer",
    "get_budget_enforcer",
]


# --- snapshot hygiene (ADR-0154 obligation 4) ---
from motet.core.distributed.snapshot_state import register_snapshot_unsafe  # noqa: E402


def _drop_for_snapshot() -> bool:
    global _budget_enforcer_instance
    enforcer, _budget_enforcer_instance = _budget_enforcer_instance, None
    return enforcer is not None


register_snapshot_unsafe("budget_enforcer", _drop_for_snapshot)
