"""
Motet - Cost Tracking Service

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-28

Description:
    Cost tracking on the canonical protocol. Each priced model call is
    priced (``CostCalculator``) and appended as one event to the tenant's
    cost stream, ``{tenant}:cost:model_usage:{tenant}``, with its root
    conversation resolved from the conversation's lineage. The platform
    worker ingests the stream into the record (``audit.model_usage``,
    ``motet.core.cost.usage_record``); the read methods (daily summary,
    usage summary, spend by principal, events, a conversation's spend with its children)
    query the record, and a conversation's spend also counts its calls
    still in the stream. The usage summary (a day and its month to date,
    for any day) is the record's too, with seat time beside tokens; the
    budget counters only enforce. Seat time per day and role comes from
    ``audit.seat_usage`` (``motet.core.cost.seat_usage_record``).

Dependencies:
    - motet.core.types: Canonical LLMUsage type
    - motet.core.cost.cost_calculator: CostCalculator for cost calculation
    - motet.core.cost.usage_record: the stream key and the record's queries
    - motet.core.cost.seat_usage_record: seat time per day, tenant and role, and per package with its peak memory
    - motet.core.distributed.redis_manager: the portal-aware Valkey client

Usage:
    from motet.core.cost.cost_tracking_service import get_cost_tracking_service

    service = get_cost_tracking_service()
    cost_usd = service.track_model_usage(
        usage=response.usage,
        execution_provenance={"provider": "openai", "model_name": "gpt-6-luna", ...},
        tenant_id="acme",
        task_id="task-123",
    )
    summary = service.get_conversation_cost_summary("acme", conversation_id, include_children=True)

Notes:
    - Recording never raises: a failed append is logged, and the call's
      cost is still returned.
    - The reads need the record: the API (its read login) or the platform
      worker (its audit login); seats only append.
    - All Valkey I/O goes through the portal-aware client facade
      (get_portal_redis_client).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, cast
import structlog

from ..types import LLMUsage
from ..distributed.redis_manager import (
    PortalRedisClient,
    get_portal_redis_client,
    get_sync_redis_client,
)
from ..distributed.tenant_keys import tenant_key
from .cost_calculator import get_cost_calculator, CostCalculator
from .usage_record import (
    conversation_rows,
    cost_stream_logical,
    daily_by_principal,
    people_spend,
    people_spend_totals,
    daily_totals,
    day_bounds,
    pending_conversation_rows,
    read_connection,
    recent_events,
    usage_summary,
)

logger = structlog.get_logger(__name__)

#: The cost stream is a buffer the platform drains every 30 s; the cap only
#: bounds a backlog while the platform is down.
STREAM_MAXLEN = 100000


class CostTrackingService:
    """
    Centralized cost tracking using canonical protocol (ADR-0064).
    
    Receives canonical LLMUsage from provider adapters and records
    cost events with full execution provenance.
    
    Uses get_sync_redis_client() from UnifiedRedisManager for all Redis
    operations per AGENTS.md to ensure consistent connection pooling.
    """
    
    def __init__(
        self,
        cost_calculator: Optional[CostCalculator] = None,
        client_id: str = "cost_tracking",
    ):
        """
        Initialize CostTrackingService.
        
        Args:
            cost_calculator: Optional cost calculator (uses singleton if not provided)
            client_id: Redis client identifier for connection pooling
        """
        self.cost_calculator = cost_calculator or get_cost_calculator()
        self.client_id = client_id

    def _portal_client(self) -> PortalRedisClient:
        """Portal-aware Redis client pinned to this service's sync client."""
        return get_portal_redis_client(
            self.client_id, sync_client=get_sync_redis_client(self.client_id)
        )
    
    def track_model_usage(
        self,
        usage: LLMUsage,
        execution_provenance: Dict[str, Any],
        tenant_id: str,
        conversation_id: Optional[str] = None,
        command_id: Optional[str] = None,
        task_id: Optional[str] = None,
        principal_id: Optional[str] = None,
        root_conversation_id: Optional[str] = None,
        key_source: str = "platform",
        tenant_price: Optional[Any] = None,
    ) -> Optional[float]:
        """
        Track model usage cost from canonical LLMUsage.
        
        Priced at the tenant's own price for the model when its provider key
        sets one (``tenant_price``), else the catalog's; a call with neither
        is recorded with a null cost and returns None (unknown, not free).
        
        Args:
            usage: Canonical LLMUsage from LLMResponse
            execution_provenance: ADR-0064 provenance metadata (adapter, selection source, backend)
            tenant_id: Tenant identifier for cost attribution
            conversation_id: Optional conversation context
            command_id: Optional command context
            task_id: Optional task context
            principal_id: Optional principal (user) who invoked the model command
            key_source: Whose provider key paid ("principal", "tenant" or "platform")
            tenant_price: The tenant's own ModelPrice for this model, if its key sets one
            
        Returns:
            Calculated cost in USD, or None when the call has no price
        """
        provider = execution_provenance.get("provider", "unknown")
        model = execution_provenance.get("model_name", "unknown")
        
        # Log entry with correlation IDs for distributed tracing
        logger.debug(
            "cost_tracking_started",
            operation="track_model_usage",
            tenant_id=tenant_id,
            task_id=task_id,
            command_id=command_id,
            principal_id=principal_id,
            provider=provider,
            model=model,
            prompt_tokens=usage.prompt_tokens,
            output_tokens=usage.output_tokens,
        )
        
        try:
            priced = self.cost_calculator.price_call(
                provider=provider,
                model=model,
                usage=usage,
                tenant_id=tenant_id,
                tenant_price=tenant_price,
            )
            cost_usd, full_cost_usd = priced if priced is not None else (None, None)
            from .billing import billed_usd as _billed

            billed_usd = _billed(tenant_id=tenant_id, provider=provider, key_source=key_source, cost_usd=cost_usd)
            
            # The root is resolved now, so the record can roll children up.
            if conversation_id and not (root_conversation_id or "").strip():
                from ..conversations.lineage import root_conversation_id_of

                root_conversation_id = root_conversation_id_of(conversation_id, tenant_id=tenant_id) or ""

            # Build event data
            event_data = self._build_event_data(
                usage=usage,
                execution_provenance=execution_provenance,
                tenant_id=tenant_id,
                conversation_id=conversation_id,
                command_id=command_id,
                task_id=task_id,
                principal_id=principal_id,
                cost_usd=cost_usd,
                full_cost_usd=full_cost_usd,
                root_conversation_id=root_conversation_id,
                key_source=key_source,
                billed_usd=billed_usd,
            )
            
            # Append to the tenant's cost stream; the platform ingests it into the record.
            stream_key = tenant_key(tenant_id, cost_stream_logical(tenant_id))
            try:
                event_str = {k: ("" if v is None else str(v)) for k, v in event_data.items()}
                self._portal_client().xadd(stream_key, cast(Any, event_str), maxlen=STREAM_MAXLEN)
            except Exception as redis_error:
                # The call's cost still stands for the caller; this event is missing from the record.
                logger.error("cost_event_append_failed", stream_key=stream_key, tenant_id=tenant_id, task_id=task_id,
                             error=str(redis_error), error_type=type(redis_error).__name__)
            
            # Log success with correlation IDs
            logger.info(
                "cost_event_recorded",
                tenant_id=tenant_id,
                provider=provider,
                model=model,
                cost_usd=cost_usd,
                billed_usd=billed_usd,
                key_source=key_source,
                cache_savings_usd=(full_cost_usd - cost_usd) if cost_usd is not None else None,
                task_id=task_id,
            )
            
            return cost_usd
            
        except Exception as e:
            # Non-critical path - log; the cost is unknown
            logger.error(
                "cost_tracking_failed",
                operation="track_model_usage",
                tenant_id=tenant_id,
                task_id=task_id,
                command_id=command_id,
                provider=provider,
                model=model,
                error=str(e),
                error_type=type(e).__name__,
                exc_info=True,
            )
            return None
    
    def _build_event_data(
        self,
        usage: LLMUsage,
        execution_provenance: Dict[str, Any],
        tenant_id: str,
        conversation_id: Optional[str],
        command_id: Optional[str],
        task_id: Optional[str],
        principal_id: Optional[str],
        cost_usd: Optional[float],
        full_cost_usd: Optional[float],
        root_conversation_id: Optional[str] = None,
        key_source: str = "platform",
        billed_usd: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Build event data dictionary for Redis stream."""
        return {
            # Identity
            "tenant_id": tenant_id,
            "principal_id": principal_id or "",
            "conversation_id": conversation_id or "",
            "root_conversation_id": (root_conversation_id or "").strip(),
            "command_id": command_id or "",
            "task_id": task_id or "",
            
            # ADR-0064 Execution Provenance (REQUIRED)
            "provider": execution_provenance.get("provider", "unknown"),
            "model": execution_provenance.get("model_name", "unknown"),
            "adapter": execution_provenance.get("adapter", "unknown"),
            "adapter_selection_source": execution_provenance.get("adapter_selection_source", "unknown"),
            "inference_backend": execution_provenance.get("inference_backend", "unknown"),
            
            # ADR-0064 Canonical Usage (LLMUsage)
            "prompt_tokens": usage.prompt_tokens or 0,
            "output_tokens": usage.output_tokens or 0,
            "cache_read_tokens": usage.cache_read_tokens or 0,
            "cache_creation_tokens": usage.cache_creation_tokens or 0,
            "reasoning_tokens": usage.reasoning_tokens or 0,
            "total_tokens": usage.total_tokens or 0,
            "tool_time_ms": usage.tool_time_ms or 0,
            
            # Cost calculations (None for a call with no price)
            "cost_usd": cost_usd,
            "full_cost_usd": full_cost_usd,
            "cache_savings_usd": (full_cost_usd - cost_usd) if cost_usd is not None and full_cost_usd is not None else None,
            "key_source": key_source,
            "billed_usd": billed_usd,
            
            # Tool usage (ADR-0064 built-in tools)
            "tools_enabled": execution_provenance.get("tools_enabled", False),
            "builtin_tools": ",".join(execution_provenance.get("tools", [])),
            
            # Timestamp
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
    
    # --- reads: the record, for the API and the platform ---

    def get_daily_summary(self, tenant_id: str, date_key: Optional[str] = None) -> Dict[str, Any]:
        """The day's spend for a tenant (today when ``date_key`` is left out); ingested calls only."""
        date_key = date_key or datetime.now(timezone.utc).strftime("%Y-%m-%d")
        with read_connection(tenant_id) as cur:
            return daily_totals(cur, tenant_id, date_key)

    def get_usage_summary(self, tenant_id: str, date_key: Optional[str] = None) -> Dict[str, Any]:
        """A day's spend, requests and tokens (today when left out), and its month's to the end of that day; ingested calls only."""
        date_key = date_key or datetime.now(timezone.utc).strftime("%Y-%m-%d")
        with read_connection(tenant_id) as cur:
            return usage_summary(cur, tenant_id, date_key)

    def get_seat_usage(self, tenant_id: str, start_date: str, days: int) -> List[Dict[str, Any]]:
        """Seat time per UTC day and role for ``days`` days from ``start_date`` (YYYY-MM-DD); ingested runs only."""
        from .seat_usage_record import seat_days

        start, _ = day_bounds(start_date)
        with read_connection(tenant_id) as cur:
            return seat_days(cur, [tenant_id], start, days)

    def get_seat_packages(self, tenant_id: str, start_date: str, days: int) -> List[Dict[str, Any]]:
        """Seat time and what it used per role and package over ``days`` days from ``start_date`` (YYYY-MM-DD)."""
        from .seat_usage_record import seat_packages

        start, _ = day_bounds(start_date)
        with read_connection(tenant_id) as cur:
            return seat_packages(cur, [tenant_id], start, start + timedelta(days=days))

    def get_workspace_storage(self, tenant_id: str, start_date: str, days: int) -> List[Dict[str, Any]]:
        """Held workspace storage in GiB-days per UTC day for ``days`` days from ``start_date`` (YYYY-MM-DD)."""
        from .workspace_storage_record import storage_days

        start, _ = day_bounds(start_date)
        with read_connection(tenant_id) as cur:
            return storage_days(cur, [tenant_id], start.date(), days)

    def get_daily_summary_by_principal(self, tenant_id: str, date_key: Optional[str] = None) -> Dict[str, Any]:
        """The day's spend per principal who called the model."""
        date_key = date_key or datetime.now(timezone.utc).strftime("%Y-%m-%d")
        with read_connection(tenant_id) as cur:
            return {"tenant_id": tenant_id, "date": date_key, "by_principal": daily_by_principal(cur, tenant_id, date_key)}

    def get_people_spend(self, tenant_id: str, start_date: str, end_date: str, *, provider: Optional[str] = None,
                         principal_id: Optional[str] = None, after: Optional[str] = None,
                         limit: int = 100) -> Dict[str, Any]:
        """Spend per person from ``start_date`` to ``end_date`` (UTC days, both included), and the range's totals."""
        start, _ = day_bounds(start_date)
        _, end = day_bounds(end_date)
        with read_connection(tenant_id) as cur:
            return {
                "people": people_spend(cur, tenant_id, start, end, provider=provider, principal_id=principal_id,
                                       after=after, limit=limit),
                "totals": people_spend_totals(cur, tenant_id, start, end, provider=provider,
                                              principal_id=principal_id),
            }

    def get_cost_events(self, tenant_id: str, count: int = 100,
                        before: Optional[datetime] = None) -> List[Dict[str, Any]]:
        """The tenant's priced calls, newest first (older than ``before`` when given)."""
        with read_connection(tenant_id) as cur:
            return recent_events(cur, tenant_id, count=count, before=before)

    def get_conversation_cost_summary(
        self,
        tenant_id: str,
        conversation_id: str,
        *,
        include_children: bool = False,
    ) -> Dict[str, Any]:
        """A conversation's spend (with its child conversations when asked): the record plus calls not yet ingested."""
        cid = (conversation_id or "").strip()
        summary: Dict[str, Any] = {
            "conversation_id": cid or None,
            "event_count": 0,
            "priced_event_count": 0,
            "cost_usd": 0.0,
            "full_cost_usd": 0.0,
            "prompt_tokens": 0,
            "output_tokens": 0,
            "total_tokens": 0,
            "models": [],
            "providers": [],
            "include_children": include_children,
            "child_conversation_ids": [],
        }
        if not cid:
            return summary
        with read_connection(tenant_id) as cur:
            rows = conversation_rows(cur, tenant_id, cid, include_children=include_children)
        rows += pending_conversation_rows(self._portal_client(), tenant_id, cid, include_children=include_children,
                                          recorded=(r["event_id"] for r in rows))
        cost = full = 0.0
        priced = 0
        children: List[str] = []
        for row in rows:
            if row.get("cost_usd") is not None:
                priced += 1
            cost += float(row["cost_usd"] or 0)
            full += float(row["full_cost_usd"] or 0)
            for name in ("prompt_tokens", "output_tokens", "total_tokens"):
                summary[name] += int(row[name] or 0)
            for field, values in (("model", summary["models"]), ("provider", summary["providers"])):
                if row.get(field) and row[field] not in values:
                    values.append(row[field])
            child = row.get("conversation_id") or ""
            if child and child != cid and child not in children:
                children.append(child)
        summary.update({"event_count": len(rows), "priced_event_count": priced, "cost_usd": round(cost, 6),
                        "full_cost_usd": round(full, 6), "child_conversation_ids": sorted(children)})
        return summary


# =============================================================================
# Singleton Instance
# =============================================================================

_cost_tracking_service_instance: Optional[CostTrackingService] = None


def get_cost_tracking_service() -> CostTrackingService:
    """
    Get the singleton CostTrackingService instance.
    
    Returns:
        CostTrackingService singleton instance
    """
    global _cost_tracking_service_instance
    if _cost_tracking_service_instance is None:
        _cost_tracking_service_instance = CostTrackingService()
    return _cost_tracking_service_instance


__all__ = [
    "CostTrackingService",
    "get_cost_tracking_service",
]


# --- snapshot hygiene (ADR-0154 obligation 4) ---
from motet.core.distributed.snapshot_state import register_snapshot_unsafe  # noqa: E402


def _drop_for_snapshot() -> bool:
    global _cost_tracking_service_instance
    service, _cost_tracking_service_instance = _cost_tracking_service_instance, None
    return service is not None


register_snapshot_unsafe("cost_tracking_service", _drop_for_snapshot)
