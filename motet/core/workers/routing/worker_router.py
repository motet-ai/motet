"""
Motet - Unified Worker Router

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-08

Description:
    Central routing engine: reads the workers of a command's scope, keeps
    those that serve the command's component (or implement it, when the
    command is pinned), applies the placement filters, then picks one
    routing strategy from the routing context
    (specific_worker, seat_spread, fastest_response, geographic_proximity,
    cost_optimized, or the default least_loaded) to select the worker. An
    unpinned command that carries a tenant (or names a hosted bundle's
    component) takes seat_spread, so a tenant's several worker, media or
    bundle seats share its work.

Dependencies:
    - asyncio: Asynchronous I/O
    - os: Environment guardrails for lifecycle routing
    - pydantic: Data validation and serialization
    - Routing strategies and filters
    - Worker communication and coordination

Usage:
    from motet.core.workers.routing.worker_router import WorkerRouter
    
    # Create router
    router = WorkerRouter()
    
    # Route command
    worker = await router.route_command(command, context)

Notes:
    - Provides unified routing engine
    - Includes pluggable routing strategies
    - Supports tenant routing and worker targeting
    - Lifecycle worker is excluded from product-tenant commands, except a
      tenant's own seat request (wake, MCP server or workspace seat) pinned
      to it; work of the ``platform`` tenant and no-tenant work may use it
    - Each route reads the workers of the command's scope through
      ``readiness_service.routing_workers(tenant_id)``: the tenant's, the
      platform's and the shared published roster groups, re-read only when
      a group's version moves. A pinned command routes on its target's
      live row (a blank seat being claimed is in no group; a roster copy can
      lag what a seat changed about itself).
    - A command of the platform component goes to the platform role (its
      lane streams), whoever sent it; the tenant rule decides whether it may.
    - A command addressed to the platform role is refused at once when no
      member runs, or when every live member's status row reports that
      command missing from its registry (the error names each member's
      boot id and registry size).
    - A seat leaving routing (``terminating``) that finishes its own work
      (``own_work``) is offered the commands routed from its own process
      when no other worker passes: during a release it is often its
      tenant's only worker, and its children must not wait on a wake.
    - Integrates with distributed architecture
"""

from motet.core.distributed.tenant_keys import normalize_tenant_id
import time
from typing import Dict, List, Optional, Any, Tuple
from pydantic import BaseModel, Field

import structlog

from .strategies.base import RoutingStrategy, RoutingContext, RoutingPriority
from .strategies import get_strategy, list_strategies
from ..worker_utils import PLATFORM_TARGET
from ..components import CORE, PLATFORM, bundle_of_component
from .filters import ComponentFilter, ReadinessFilter
from .filters.circuit_breaker import CircuitBreakerFilter
from .filters.tenant import TenantDomainFilter
from motet.core.distributed.tenant_keys import is_platform_tenant_id
from .filter_trace import FilterTrace

logger = structlog.get_logger(__name__)


def lifecycle_worker_allowed_for_command(
    tenant_id: Optional[str],
    *,
    target_worker_id: Optional[str] = None,
    command_type: Optional[str] = None,
) -> bool:
    """True when a platform worker may take this command.

    Work of the ``platform`` tenant and no-tenant system work may use it.
    Product-tenant traffic does not, whatever it names: a
    platform worker holds the Docker socket, the host token and the vault
    key, and its deploy commands check no caller of their own. The one
    exception is a tenant's own seat request (``SEAT_REQUEST_COMMANDS``)
    addressed to the platform role: those commands run only for the
    envelope's tenant and check it.
    """
    tid = normalize_tenant_id(tenant_id)
    if not tid or is_platform_tenant_id(tid):
        return True
    from motet.core.workers.routing.filters.tenant import is_platform_seat_request

    return is_platform_seat_request(command_type, target_worker_id)


class RoutingDecision(BaseModel):
    """Result of a routing decision"""
    selected_worker: Optional[Dict[str, Any]]
    strategy_used: str
    decision_time_ms: float
    available_workers: int
    filtered_workers: int
    selection_reason: str
    fallback_used: bool = False
    error: Optional[str] = None
    metadata: Dict[str, Any] = Field(default_factory=dict)


class WorkerRouter:
    """
    Unified routing engine that consolidates all routing logic.
    
    This router provides:
    - All sophisticated routing strategies from the unused CommandRouter
    - Worker readiness filtering and health checks
    - Tenant-based routing for multi-tenant deployments
    - Specific worker targeting with proper validation
    - Dramatic scaling capabilities with optimized selection
    - Clean, pluggable architecture without monkey patching
    """
    
    def __init__(self,
                 readiness_service,
                 default_strategy: str = "least_loaded"):
        """
        Initialize the unified worker router.

        Args:
            readiness_service: Worker readiness service for health checks
            default_strategy: Default routing strategy name (a ``STRATEGY_REGISTRY`` key)

        Raises:
            ValueError: ``default_strategy`` is not a registered strategy.
        """
        if default_strategy not in list_strategies():
            raise ValueError(
                f"Unknown default routing strategy: {default_strategy}. Available: {list_strategies()}"
            )
        self.readiness_service = readiness_service
        self.default_strategy = default_strategy
        
        # Initialize filters
        self.readiness_filter = ReadinessFilter(readiness_service)
        self.component_filter = ComponentFilter()
        self.circuit_breaker_filter = CircuitBreakerFilter()
        # ADR-0151: fail-closed tenant compute domains. Tenants with a
        # provisioned domain route only to their assigned workers.
        self.tenant_domain_filter = TenantDomainFilter()
        
        # Initialize state registry for state-aware routing
        self.state_registry = None
        try:
            from ...distributed.state_registry import get_state_registry
            self.state_registry = get_state_registry()
            if self.state_registry:
                logger.info("worker_router_state_registry_enabled")
            else:
                logger.info("worker_router_state_registry_unavailable")
        except Exception as e:
            logger.warning(
                "worker_router_state_registry_init_failed",
                error=str(e),
                exc_info=True,
            )
        
        # Strategy instances (created on demand)
        self._strategy_instances: Dict[str, RoutingStrategy] = {}
        
        # Routing statistics
        self.routing_stats: Dict[str, Any] = {
            'total_requests': 0,
            'successful_routes': 0,
            'failed_routes': 0,
            'avg_decision_time_ms': 0.0,
            'strategy_usage': {},
            'tenant_usage': {},
        }
    
    def route_command(self, 
                          command: Any, 
                          target_worker_id: Optional[str] = None,
                          strategy_override: Optional[str] = None) -> RoutingDecision:
        """
        Main routing method - routes commands to optimal workers.
        
        This is the unified entry point that handles:
        - Normal strategy-based routing
        - Specific worker targeting
        - Tenant-based routing
        - Readiness and component validation
        
        Args:
            command: Command to route
            target_worker_id: Optional specific worker to target
            strategy_override: Optional strategy override
            
        Returns:
            RoutingDecision with selected worker and metadata
        """
        start_time = time.time()
        self.routing_stats['total_requests'] += 1
        
        try:
            # Create routing context from command
            context = RoutingContext.from_command(command)
            if target_worker_id:
                context.target_worker_id = target_worker_id
                context.require_specific_worker = True
            elif context.target_worker_id:
                # Use target worker from command context
                context.require_specific_worker = True
            if context.target_worker_id == PLATFORM_TARGET or (
                context.component == PLATFORM and not context.target_worker_id
            ):
                # Platform work goes to the platform role; the pin is what
                # its tenant rule and the member's receipt check read.
                context.target_worker_id = PLATFORM_TARGET
                context.require_specific_worker = True
                return self._route_to_platform_role(context, start_time)
            
            # The workers of the command's scope (its tenant's and the platform's),
            # plus a pinned target outside it (a blank seat being claimed is in no group).
            all_workers = self._get_all_workers(context)
            if context.require_specific_worker and context.target_worker_id:
                # A pin reaches one worker, so it routes on that worker's live row.
                live = self._target_worker_rows(context.target_worker_id, all_workers)
                all_workers = [w for w in all_workers if w.get("worker_id") != context.target_worker_id] + live
            if not all_workers:
                return self._create_error_decision(
                    start_time, "No workers available", 0, 0
                )
            
            # Apply filters
            filtered_workers, filter_trace = self._apply_filters(all_workers, context)
            if not filtered_workers and not context.require_specific_worker:
                filtered_workers = self._own_leaving_seat(all_workers, context)
            if not filtered_workers:
                # Include trace summary in error message
                killer = filter_trace.get_killer_filter()
                error_msg = (
                    f"No workers passed filtering (killer: {killer}; "
                    f"component {context.component} for {context.tenant_id or 'no tenant'})"
                    if killer else "No workers passed filtering"
                )
                return self._create_error_decision(
                    start_time, error_msg, len(all_workers), 0
                )
            
            # Select routing strategy
            original_strategy_name = strategy_override or self._determine_strategy(context)
            strategy, strategy_name = self._get_strategy_instance(original_strategy_name, context)
            fallback_used = strategy_name != original_strategy_name
            
            # Route using strategy
            selected_worker = strategy.select_worker(filtered_workers, context)
            
            # A pinned command reaches its worker or fails; it is never rerouted.
            if not selected_worker and context.require_specific_worker:
                return self._create_error_decision(
                    start_time,
                    f"Target worker {context.target_worker_id} is not available; a pinned command is not rerouted",
                    len(all_workers), len(filtered_workers),
                )

            # If strategy failed and we're not using default, try fallback
            if not selected_worker and strategy_name != self.default_strategy:
                logger.warning(
                    "worker_router_strategy_failed_fallback_default",
                    strategy=strategy_name,
                    default_strategy=self.default_strategy,
                )
                fallback_strategy, _ = self._get_strategy_instance(self.default_strategy, context)
                selected_worker = fallback_strategy.select_worker(filtered_workers, context)
                if selected_worker:
                    strategy_name = self.default_strategy
                    fallback_used = True
            
            decision_time = (time.time() - start_time) * 1000
            
            if selected_worker:
                # Success
                self.routing_stats['successful_routes'] += 1
                self._update_strategy_stats(strategy_name)
                self._update_tenant_stats(context.tenant_id)
                
                return RoutingDecision(
                    selected_worker=selected_worker,
                    strategy_used=strategy_name,
                    decision_time_ms=decision_time,
                    available_workers=len(all_workers),
                    filtered_workers=len(filtered_workers),
                    selection_reason=selected_worker.get('selection_reason', f'Selected by {strategy_name}'),
                    fallback_used=fallback_used,
                    metadata={
                        'context': context.__dict__,
                        'strategy_metadata': strategy.get_strategy_metadata()
                    }
                )
            else:
                # All strategies failed to select worker
                return self._create_error_decision(
                    start_time, f"All strategies failed to select worker (tried {strategy_name})", 
                    len(all_workers), len(filtered_workers)
                )
                
        except Exception as e:
            # A roster that cannot be read (or a strategy that raised) is not
            # "no worker": the caller reports it as a communication error and
            # never wakes a tenant for it.
            self.routing_stats['failed_routes'] += 1
            logger.error("worker_router_route_failed", error=str(e), error_type=type(e).__name__, exc_info=True)
            raise
    
    def get_available_workers(self,
                                  component: str = CORE,
                                  tenant_id: Optional[str] = None,
                                  include_readiness_check: bool = True) -> List[Dict[str, Any]]:
        """
        Get list of available workers with optional filtering.
        
        Args:
            component: The component the workers must serve (default ``core``)
            tenant_id: Optional tenant filtering
            include_readiness_check: Whether to check worker readiness
            
        Returns:
            List of available workers
        """
        all_workers = self._get_all_workers(tenant_id=tenant_id)

        if not include_readiness_check:
            return all_workers
        
        # Create mock context for filtering
        context = RoutingContext(
            command_type="query",
            component=component,
            priority=RoutingPriority.NORMAL,
            timeout_seconds=60,
            tenant_id=tenant_id
        )
        
        # Return only the filtered workers (discard trace for this public API)
        filtered_workers, _ = self._apply_filters(all_workers, context)
        return filtered_workers

    def get_routing_stats(self) -> Dict[str, Any]:
        """Get comprehensive routing statistics"""
        readiness_stats = self.readiness_service.get_readiness_stats()
        circuit_breaker_stats = self.circuit_breaker_filter.get_circuit_breaker_stats()
        
        return {
            **self.routing_stats,
            'readiness_stats': readiness_stats,
            'circuit_breaker_stats': circuit_breaker_stats,
            'available_strategies': list_strategies(),
        }
    
    def get_tenant_routing_info(self, tenant_id: str) -> Dict[str, Any]:
        """Get routing information for a specific tenant"""
        # Get tenant-specific workers
        available_workers = self.get_available_workers(tenant_id=tenant_id)
        
        # Get tenant usage stats
        tenant_stats = self.routing_stats['tenant_usage'].get(tenant_id, {
            'total_routes': 0,
            'successful_routes': 0,
            'failed_routes': 0
        })
        
        return {
            'tenant_id': tenant_id,
            'available_workers': len(available_workers),
            'worker_details': available_workers,
            'usage_stats': tenant_stats
        }
    
    # Private methods
    
    def _get_all_workers(
        self, context: Optional[RoutingContext] = None, *, tenant_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """The routable workers of the command's scope, as router rows.

        ``readiness_service.routing_workers`` reads the published roster
        groups (re-read only when their version moves); a service without it
        (a test double) serves its full roster.
        """
        if context is not None:
            tenant_id = context.tenant_id
        routing_workers = getattr(self.readiness_service, "routing_workers", None)
        if callable(routing_workers):
            all_workers_info, trusted = routing_workers(tenant_id)
        else:
            all_workers_info, trusted = self.readiness_service.get_all_workers(), False
        logger.debug(
            "worker_router_get_all_workers_result",
            workers_count=len(all_workers_info),
            worker_ids=list(all_workers_info.keys())[:50],
        )
        return self._rows(all_workers_info, trusted=trusted)

    def _own_leaving_seat(self, all_workers: List[Dict[str, Any]], context: RoutingContext) -> List[Dict[str, Any]]:
        """This seat's own row, when it is leaving and no other worker passed.

        A seat leaving routing (``terminating``) keeps reading its stream
        until no command runs in it (``own_work``), so a command its own
        work sends may come back to it: during a release it is often the
        tenant's only worker, and a child that asked for a wake would wait
        on the seat lock the release holds. The row must pass every other
        filter. Only a process that finishes its own work when it leaves
        (the Firecracker worker seat) offers itself.
        """
        from motet.core.distributed.worker_readiness import WorkerState
        from motet.core.workers import own_work
        from motet.core.workers.worker_utils import get_worker_id

        if not own_work.finishes_own_work():
            return []
        own_id = get_worker_id()
        own = [w for w in all_workers
               if w.get("worker_id") == own_id and w.get("state") == WorkerState.TERMINATING.value]
        if not own:
            return []
        # Judged by every other filter as if it were still in routing.
        passed, _ = self._apply_filters([{**own[0], "state": WorkerState.READY.value}], context)
        if passed:
            logger.info("worker_router_own_leaving_seat", worker_id=own_id, tenant_id=context.tenant_id,
                        command_type=getattr(context, "command_type", None))
        return passed

    def _target_worker_rows(self, target_worker_id: Optional[str], scoped: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """The pinned target's row, read live; the scoped copy only if the read fails.

        A fleet process reads the registration (a blank seat being claimed is
        in no roster group); a seat reads another worker only through its
        tenant's roster (``get_worker_info``). No row: the pin fails.
        """
        if not target_worker_id:
            return []
        try:
            info = self.readiness_service.get_worker_info(target_worker_id)
        except Exception as e:
            logger.warning("worker_router_target_read_failed", worker_id=target_worker_id, error=str(e))
            return [row for row in scoped if row.get("worker_id") == target_worker_id]
        return self._rows({target_worker_id: info}, trusted=False) if info is not None else []

    def _rows(self, all_workers_info: Dict[str, Any], *, trusted: bool) -> List[Dict[str, Any]]:
        """Router rows from WorkerInfo; the registry's tenants applied unless ``trusted`` says they are."""
        current_time = time.time()
        workers = []
        for worker_id, worker_info in all_workers_info.items():
            worker_dict = {
                'worker_id': worker_id,
                'state': worker_info.state.value,
                'serves': list(worker_info.serves or []),
                'implements': list(worker_info.implements or []),
                'pool_type': worker_info.pool_type,  # ADR-0033: Include pool type
                'current_load': worker_info.active_commands / worker_info.max_concurrency if worker_info.max_concurrency > 0 else 0,
                'active_commands': worker_info.active_commands,
                'max_concurrency': worker_info.max_concurrency,
                'tool_count': worker_info.tool_count,
                'mcp_tool_count': worker_info.mcp_tool_count,
                'warmup_completed': worker_info.warmup_completed,
                'last_heartbeat': worker_info.last_heartbeat,
                'uptime_seconds': current_time - worker_info.startup_time if worker_info.startup_time > 0 else 0,
                # Tenant compute domain assignment (ADR-0151) — consumed by
                # TenantDomainFilter for fail-closed tenant routing.
                'assigned_tenant_id': worker_info.assigned_tenant_id,
            }
            workers.append(worker_dict)

        if not trusted:
            # A roster row is the worker's own claim: routing uses the seat
            # registry's tenant. The published rosters carry it already.
            from motet.core.distributed.worker_tenancy import apply_trusted_identity

            apply_trusted_identity(workers)
        return workers

    def _apply_filters(self, 
                           workers: List[Dict[str, Any]], 
                           context: RoutingContext) -> Tuple[List[Dict[str, Any]], FilterTrace]:
        """
        Apply all filters to worker list with detailed tracing.
        
        Returns:
            Tuple of (filtered_workers, filter_trace)
        """
        # Create trace for debugging
        trace = FilterTrace(len(workers))
        logger.debug("worker_router_filter_start", workers_count=len(workers))
        
        # Apply readiness filter (now sync)
        ready_workers = self.readiness_filter.filter_workers(workers, context)
        filtered_ids = [w['worker_id'] for w in workers if w not in ready_workers]
        trace.add_step(
            "ReadinessFilter",
            len(workers),
            len(ready_workers),
            reason="Required: state='ready' or 'accepting', warmup_completed=True",
            filtered_workers=filtered_ids[:5]  # Limit to 5 for readability
        )
        logger.debug("worker_router_filter_after_readiness", workers_count=len(ready_workers))
        if not ready_workers:
            logger.debug("worker_router_filter_trace", trace=trace.to_string())
            return [], trace
        
        # The component: served for unpinned work, implemented for pinned work.
        capable_workers = self.component_filter.filter_workers(ready_workers, context)
        filtered_ids = [w['worker_id'] for w in ready_workers if w not in capable_workers]
        pinned = bool(context.require_specific_worker and context.target_worker_id)
        trace.add_step(
            "ComponentFilter",
            len(ready_workers),
            len(capable_workers),
            reason=f"{'Implements' if pinned else 'Serves'}: {context.component}",
            filtered_workers=filtered_ids[:5]
        )
        if not capable_workers:
            logger.debug("worker_router_filter_trace", trace=trace.to_string())
            return [], trace

        # ADR-0151: fail-closed tenant compute domains. A tenant with a
        # provisioned domain routes only to its assigned workers; blank
        # checkout-pool workers are never selected; platform workers never
        # take product traffic.
        domain_workers = self.tenant_domain_filter.filter_workers(capable_workers, context)
        filtered_ids = [w['worker_id'] for w in capable_workers if w not in domain_workers]
        trace.add_step(
            "TenantDomainFilter",
            len(capable_workers),
            len(domain_workers),
            reason=(
                f"Tenant compute domain isolation (tenant: {context.tenant_id})"
                if context.tenant_id
                else "Tenant compute domain isolation (no tenant on command)"
            ),
            filtered_workers=filtered_ids[:5]
        )
        logger.debug("worker_router_filter_after_tenant_domain", workers_count=len(domain_workers))
        if not domain_workers:
            logger.debug("worker_router_filter_trace", trace=trace.to_string())
            return [], trace

        # Keep platform workers out of product-tenant traffic unless the
        # command may run there. ``platform``-tenant / no-tenant work may use them.
        target_worker_id = getattr(context, "target_worker_id", None)
        if lifecycle_worker_allowed_for_command(
            getattr(context, "tenant_id", None),
            target_worker_id=target_worker_id,
            command_type=getattr(context, "command_type", None),
        ):
            lifecycle_filtered_workers = domain_workers
            lifecycle_filtered_ids = []
        else:
            lifecycle_filtered_workers = [
                worker for worker in domain_workers
                if str(worker.get('assigned_tenant_id') or "") != PLATFORM_TARGET
                and PLATFORM not in set(worker.get('serves') or [])
            ]
            lifecycle_filtered_ids = [
                str(worker.get('worker_id')) for worker in domain_workers
                if worker not in lifecycle_filtered_workers and worker.get('worker_id') is not None
            ]
        trace.add_step(
            "LifecycleWorkerFilter",
            len(domain_workers),
            len(lifecycle_filtered_workers),
            reason="Lifecycle worker excluded unless explicitly required",
            filtered_workers=lifecycle_filtered_ids[:5]
        )
        logger.debug("worker_router_filter_after_lifecycle", workers_count=len(lifecycle_filtered_workers))
        if not lifecycle_filtered_workers:
            logger.debug("worker_router_filter_trace", trace=trace.to_string())
            return [], trace
        
        # Apply circuit breaker filter (ADR-0008 Phase 4) (now sync)
        circuit_breaker_workers = self.circuit_breaker_filter.filter_workers(
            lifecycle_filtered_workers, context
        )
        filtered_ids = [w['worker_id'] for w in lifecycle_filtered_workers if w not in circuit_breaker_workers]
        trace.add_step(
            "CircuitBreakerFilter",
            len(lifecycle_filtered_workers),
            len(circuit_breaker_workers),
            reason="Workers with open circuit breakers filtered",
            filtered_workers=filtered_ids[:5]
        )
        logger.debug("worker_router_filter_after_circuit_breaker", workers_count=len(circuit_breaker_workers))
        
        # Apply pool type preference (ADR-0033) - BEFORE targeting filters
        # This is a soft preference, not a hard filter (workers are reordered, not removed)
        pool_type_preferred_workers = self._apply_pool_type_preference(circuit_breaker_workers, context)
        trace.add_step(
            "PoolTypePreference",
            len(circuit_breaker_workers),
            len(pool_type_preferred_workers),
            reason="Pool type preference applied (soft filter)",
            filtered_workers=[]  # No workers are actually filtered out
        )
        logger.debug("worker_router_filter_after_pool_preference", workers_count=len(pool_type_preferred_workers))
        
        # Apply worker targeting filters (ADR-0025)
        targeted_workers = self._apply_worker_targeting_filters(pool_type_preferred_workers, context)
        filtered_ids = [w['worker_id'] for w in pool_type_preferred_workers if w not in targeted_workers]
        
        # Build targeting reason
        targeting_reason = None
        if context.target_worker_id:
            targeting_reason = f"Target worker: {context.target_worker_id}"
        elif context.require_specific_worker:
            targeting_reason = "Specific worker required"
        
        trace.add_step(
            "WorkerTargetingFilter",
            len(pool_type_preferred_workers),
            len(targeted_workers),
            reason=targeting_reason or "No specific targeting",
            filtered_workers=filtered_ids[:5]
        )
        logger.debug("worker_router_filter_after_targeting", workers_count=len(targeted_workers))
        
        # Show trace if no workers survived all filters
        if not targeted_workers:
            logger.debug("worker_router_filter_trace", trace=trace.to_string())
        
        return targeted_workers, trace

    def _determine_strategy(self, context: RoutingContext) -> str:
        """Determine which strategy to use based on context"""
        # Specific worker request
        if context.require_specific_worker or context.target_worker_id:
            return "specific_worker"

        # A tenant's work (its worker, media and bundle seats): spread over the
        # seats that passed the filters, which hold only that tenant's.
        if context.tenant_id or bundle_of_component(context.component or ""):
            return "seat_spread"
        
        # High priority commands
        if context.priority == RoutingPriority.CRITICAL:
            return "fastest_response"
        
        # Geographic preference
        if context.preferred_region:
            return "geographic_proximity"
        
        # Cost optimization
        if context.max_cost is not None:
            return "cost_optimized"
        
        # Default strategy
        return self.default_strategy
    
    def _get_strategy_instance(self, 
                                   strategy_name: str, 
                                   context: RoutingContext) -> tuple[RoutingStrategy, str]:
        """Get or create strategy instance, returns (strategy, actual_strategy_name)"""
        # specific_worker must be keyed by target_worker_id so each target gets correct routing
        cache_key = strategy_name
        if strategy_name == "specific_worker" and context.target_worker_id:
            cache_key = f"{strategy_name}:{context.target_worker_id}"
        if cache_key in self._strategy_instances:
            return self._strategy_instances[cache_key], strategy_name

        # Create new strategy instance
        try:
            strategy: RoutingStrategy
            if strategy_name == "specific_worker" and context.target_worker_id:
                from .strategies.specific import SpecificWorkerStrategy
                strategy = SpecificWorkerStrategy(context.target_worker_id)
            else:
                strategy = get_strategy(strategy_name)

            # Cache for reuse (use cache_key so specific_worker per target is cached)
            self._strategy_instances[cache_key] = strategy
            return strategy, strategy_name
            
        except Exception as e:
            logger.warning(
                "worker_router_strategy_create_failed",
                strategy=strategy_name,
                error=str(e),
                exc_info=True,
            )
            # Fallback to default
            fallback_strategy = get_strategy(self.default_strategy)
            self._strategy_instances[strategy_name] = fallback_strategy
            return fallback_strategy, self.default_strategy
    
    def _route_to_platform_role(self, context: Any, start_time: float) -> RoutingDecision:
        """A command addressed to the platform role goes on the role's lane stream; no member is chosen.

        The tenant rule still holds: a product tenant may address the role
        only with its own seat requests. The members read the role's
        streams in one consumer group, so any live member takes the entry,
        and one a lost member held is reclaimed; a role with no member row
        in the last minute (``platform_status`` down: no platform runs) is
        refused at once, as a pool with no worker is, and so is a command
        every live member reports missing from its registry
        (``platform_members_lacking``). A seat sends its own seat requests
        without that check: the members' rows are a platform key no seat
        may read (``plane_router.resolves_tenants`` is false in a seat).
        """
        from motet.core.workers.routing.filters.tenant import explicit_target_exempt

        tenant = normalize_tenant_id(getattr(context, "tenant_id", None))
        if tenant and not is_platform_tenant_id(tenant) and not explicit_target_exempt(context):
            return self._create_error_decision(
                start_time,
                f"tenant {tenant!r} may address the platform role only with its own seat requests "
                f"(not {getattr(context, 'command_type', '')!r})",
                0, 0,
            )
        command_type = str(getattr(context, "command_type", "") or "")
        from motet.core.distributed.plane_router import resolves_tenants

        status: Optional[str] = "unknown"
        lacking: Optional[List[Dict[str, Any]]] = None
        try:
            if resolves_tenants():
                from motet.core.workers.platform_member import platform_members_lacking, platform_status

                full_status = platform_status()
                status = full_status.get("status")
                lacking = platform_members_lacking(command_type, full_status) if command_type else None
        except Exception as exc:
            status = "unknown"
            lacking = None
            logger.warning("worker_router_platform_status_failed", error=str(exc))
        if status == "down":
            logger.warning("worker_router_platform_role_down", command_type=command_type or None)
            return self._create_error_decision(
                start_time, "No platform member is running (no member row in motet:platform:members)", 0, 0,
            )
        if lacking:
            # Every live member would answer "Unknown command type"; say why now instead.
            members = [{"worker_id": m.get("worker_id"), "boot_id": m.get("boot_id"),
                        "registry_size": m.get("registry_size")} for m in lacking]
            logger.error("worker_router_platform_command_missing", command_type=command_type, members=members)
            described = ", ".join(
                f"{m['worker_id']} boot {m['boot_id']} with {m['registry_size']} command types" for m in members
            )
            return self._create_error_decision(
                start_time,
                f"Every platform member is missing the command {command_type!r} (members: {described}); "
                "restart the platform worker",
                len(lacking), 0,
            )
        self.routing_stats['successful_routes'] += 1
        return RoutingDecision(
            selected_worker={"worker_id": PLATFORM_TARGET, "selection_reason": "platform role"},
            strategy_used="platform_role",
            decision_time_ms=(time.time() - start_time) * 1000,
            available_workers=1,
            filtered_workers=1,
            selection_reason="platform role",
            metadata={"platform_status": status},
        )

    def _create_error_decision(self, 
                             start_time: float, 
                             error: str, 
                             available_workers: int, 
                             filtered_workers: int) -> RoutingDecision:
        """Create error routing decision"""
        self.routing_stats['failed_routes'] += 1
        
        return RoutingDecision(
            selected_worker=None,
            strategy_used="none",
            decision_time_ms=(time.time() - start_time) * 1000,
            available_workers=available_workers,
            filtered_workers=filtered_workers,
            selection_reason="",
            fallback_used=False,
            error=error
        )
    
    def _update_strategy_stats(self, strategy_name: str):
        """Update strategy usage statistics"""
        if strategy_name not in self.routing_stats['strategy_usage']:
            self.routing_stats['strategy_usage'][strategy_name] = 0
        self.routing_stats['strategy_usage'][strategy_name] += 1
    
    def _update_tenant_stats(self, tenant_id: Optional[str]):
        """Update tenant usage statistics"""
        if not tenant_id:
            return
        
        if tenant_id not in self.routing_stats['tenant_usage']:
            self.routing_stats['tenant_usage'][tenant_id] = {
                'total_routes': 0,
                'successful_routes': 0,
                'failed_routes': 0
            }
        
        stats = self.routing_stats['tenant_usage'][tenant_id]
        stats['total_routes'] += 1
        stats['successful_routes'] += 1
    
    def _apply_pool_type_preference(self,
                                    workers: List[Dict[str, Any]],
                                    context: RoutingContext) -> List[Dict[str, Any]]:
        """
        Apply pool type preference without filtering workers (ADR-0033).
        
        This is a SOFT preference mechanism that reorders workers to prefer matching
        pool types but NEVER removes workers. This ensures commands never fail due
        to pool type mismatch - they just perform better on preferred pools.
        
        Pool type mapping:
        - "high_concurrency" matches: asyncio, threads
        - "process" matches: fork
        - None (no preference): no reordering
        
        Args:
            workers: List of available workers
            context: Routing context with preferred_pool_type field
            
        Returns:
            Same workers list, potentially reordered with preferred pool types first
        """
        if not workers:
            return workers
        
        # Get preferred pool type from context (already extracted from command.distributed_context)
        preferred_pool_type = context.preferred_pool_type
        
        # If no preference, return workers as-is
        if not preferred_pool_type:
            return workers
        
        # Separate workers by pool type match
        preferred_workers = []
        other_workers = []
        
        for worker in workers:
            worker_pool_type = worker.get('pool_type', 'unknown')
            matches = False
            
            if preferred_pool_type == "high_concurrency":
                matches = worker_pool_type in ("asyncio", "threads")
            elif preferred_pool_type == "process":
                # Process isolation pool: fork
                matches = worker_pool_type == 'fork'
            
            if matches:
                preferred_workers.append(worker)
            else:
                other_workers.append(worker)
        
        # Log preference application
        if preferred_workers:
            logger.debug(
                "worker_router_pool_type_preference_applied",
                preferred_pool_type=preferred_pool_type,
                preferred_workers_count=len(preferred_workers),
                fallback_workers_count=len(other_workers),
            )
        
        # Return preferred workers first, then others (all workers included!)
        return preferred_workers + other_workers
    
    def _apply_worker_targeting_filters(self, 
                                       workers: List[Dict[str, Any]], 
                                       context: RoutingContext) -> List[Dict[str, Any]]:
        """
        Apply worker targeting filters based on ADR-0025 worker targeting fields.
        
        This method handles:
        - preferred_worker_ids: Prefer workers from this list
        - avoid_worker_ids: Exclude workers from this list
        - worker_affinity: Use consistent worker selection based on affinity key
        
        Args:
            workers: List of available workers
            context: Routing context with worker targeting preferences
            
        Returns:
            Filtered list of workers respecting targeting preferences
        """
        if not workers:
            return workers
        
        filtered_workers = workers.copy()
        
        # Apply avoid_worker_ids filter (exclude these workers)
        if context.avoid_worker_ids:
            original_count = len(filtered_workers)
            filtered_workers = [
                worker for worker in filtered_workers 
                if worker.get('worker_id') not in context.avoid_worker_ids
            ]
            excluded_count = original_count - len(filtered_workers)
            if excluded_count > 0:
                logger.debug(
                    "worker_router_avoid_worker_ids_excluded",
                    excluded_count=excluded_count,
                )
        
        # Apply preferred_worker_ids filter (prefer these workers)
        if context.preferred_worker_ids and filtered_workers:
            # Separate preferred and non-preferred workers
            preferred_workers = []
            other_workers = []
            
            for worker in filtered_workers:
                worker_id = worker.get('worker_id')
                if worker_id in context.preferred_worker_ids:
                    preferred_workers.append(worker)
                else:
                    other_workers.append(worker)
            
            # Return preferred workers first, then others
            if preferred_workers:
                logger.debug(
                    "worker_router_preferred_workers_found",
                    preferred_workers_count=len(preferred_workers),
                )
                filtered_workers = preferred_workers + other_workers
        
        # Apply worker_affinity (consistent worker selection)
        if context.worker_affinity and filtered_workers:
            # Use hash of affinity key to consistently select the same worker
            import hashlib
            affinity_hash = int(hashlib.md5(context.worker_affinity.encode()).hexdigest(), 16)
            selected_index = affinity_hash % len(filtered_workers)
            selected_worker = filtered_workers[selected_index]
            
            logger.debug(
                "worker_router_worker_affinity_selected",
                worker_id=selected_worker.get("worker_id"),
            )
            filtered_workers = [selected_worker]
        
        return filtered_workers
