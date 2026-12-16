"""
Motet - Manager Status Registry

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    Redis-based status registry for instance managers (local inference).
    Provides a consistent pattern for publishing and querying manager health,
    metrics, and lifecycle state. A manager's status hash is
    ``{tenant}:manager:{manager_id}:status:{type}`` under the tenant it serves
    (the platform tenant's for a manager no tenant owns), and each tenant's
    ``{tenant}:manager:registered`` set lists its managers' hashes, so a
    listing reads sets and hashes, never the keyspace.

Dependencies:
    - pydantic: Data validation and model definitions
    - enum: Manager type enumeration
    - time: Timestamp management
    - json: Data serialization
    - Redis manager for distributed state storage
    - structlog: Structured logs for hash parse and membership prune

Usage:
    from motet.core.distributed.manager_status import ManagerStatusRegistry, ManagerType

    registry = ManagerStatusRegistry()
    registry.publish_status(
        worker_id="local-inference",
        manager_type=ManagerType.LOCAL_INFERENCE,
        status="running",
        manager_id="local-inference-default",
        tenant_id="acme",
        metadata={"models": ["qwen2.5-7b"]},
    )
    statuses = registry.get_all_statuses()                 # every tenant's
    statuses = registry.get_all_statuses(["acme"])         # one tenant's
    pairs = registry.get_statuses_by_tenant()              # (tenant, status), every tenant's

Notes:
    - Uses Redis hash storage for efficient updates and queries
    - The local inference manager is the one publisher
    - Status hashes expire after 30s; ``is_stale`` flags rows the API should mark stale
    - Lists managers with ``SMEMBERS {tenant}:manager:registered`` per tenant
      (the platform tenant and the tenant index) then a pipelined ``HGETALL``
    - Status hashes expire in 30s; empty members are skipped and dropped from their set
    - Thread-safe and works across all worker pool types
    - Integrates seamlessly with ops dashboard
"""

import time
import json
from enum import Enum
from typing import Any, Dict, Iterable, List, Optional, Tuple, cast
from pydantic import BaseModel, Field

import redis
import structlog

from .plane_router import TenantValkeyAsleepReply, pipelined_by_valkey
from .redis_manager import get_sync_redis_client
from .tenant_keys import manager_key, manager_registered_key
from ..utils.redis_decode import redis_text

logger = structlog.get_logger(__name__)


class ManagerType(Enum):
    """Manager types"""
    LOCAL_INFERENCE = "local_inference"


class ManagerStatus(BaseModel):
    """Manager status information stored in Redis.

    Identity decoupling:
    - ``manager_id`` is the canonical identity of the manager process: the
      local inference manager publishes its ``MOTET_LOCAL_INFERENCE_MANAGER_ID``.
      A publish that names none gets one synthesized from the type and ``worker_id``.
    - ``served_workers`` enumerates the workers the manager currently serves.
    - ``worker_id`` is the bootstrap-attribution tag (which worker brought the
      manager up). Treat ``manager_id`` as authoritative.
    """

    worker_id: str
    manager_type: ManagerType
    status: str  # "starting", "running", "stopping", "stopped", "error"
    last_update: float
    pid: Optional[int] = None

    # ADR-0105 §R3: canonical manager identity (additive in M1.5; populated
    # by env injection once the sibling deployment lands in M1+M4).
    manager_id: str = ""
    served_workers: List[str] = Field(default_factory=list)

    # Health metrics
    instances_total: int = 0
    instances_healthy: int = 0
    instances_unhealthy: int = 0

    # Stats
    total_requests: int = 0
    active_requests: int = 0
    errors: int = 0
    start_time: Optional[float] = None
    uptime_seconds: float = 0.0

    # Resource usage
    memory_mb: float = 0.0
    cpu_percent: float = 0.0

    # Additional metadata
    metadata: Dict[str, Any] = Field(default_factory=dict)
    
    def to_dict(self) -> Dict[str, Any]:
        """Convert to dictionary for Redis storage"""
        data = self.model_dump(mode='json')
        # Convert enum to string for Redis
        data['manager_type'] = self.manager_type.value
        return data
    
    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> 'ManagerStatus':
        """Create from dictionary loaded from Redis"""
        # Convert string back to enum
        if 'manager_type' in data and isinstance(data['manager_type'], str):
            data['manager_type'] = ManagerType(data['manager_type'])
        return cls(**data)


class ManagerStatusRegistry:
    """
    Redis-based registry for manager status tracking.
    
    Provides a centralized way to publish and query manager health and metrics
    without requiring HTTP endpoints or port management.
    """
    
    STATUS_TTL = 30  # seconds - if not updated, considered stale
    
    def __init__(self):
        """Initialize the registry with Redis connection"""
        self.redis = cast(redis.Redis, get_sync_redis_client("manager_status_registry"))
    
    def _get_redis_key(self, tenant_id: Optional[str], manager_id: str, manager_type: ManagerType) -> str:
        """A manager's status hash: ``{tenant}:manager:{manager_id}:status:{type}``.

        Keyed by ``manager_id`` (the canonical manager identity), not
        ``worker_id``, so two managers sharing a bootstrap worker tag do not
        overwrite each other's heartbeat.
        """
        return manager_key(tenant_id, manager_id, f"status:{manager_type.value}")
    
    def publish_status(
        self,
        worker_id: str,
        manager_type: ManagerType,
        status: str,
        pid: Optional[int] = None,
        instances_total: int = 0,
        instances_healthy: int = 0,
        instances_unhealthy: int = 0,
        total_requests: int = 0,
        active_requests: int = 0,
        errors: int = 0,
        start_time: Optional[float] = None,
        memory_mb: float = 0.0,
        cpu_percent: float = 0.0,
        metadata: Optional[Dict[str, Any]] = None,
        manager_id: Optional[str] = None,
        served_workers: Optional[List[str]] = None,
        tenant_id: Optional[str] = None,
    ) -> None:
        """
        Publish manager status to Redis, under the tenant the manager serves.

        Args:
            worker_id: Worker identifier (bootstrap-attribution; see ADR-0105 §R3).
            manager_type: Type of manager (local inference)
            status: Current status (starting, running, stopping, stopped, error)
            pid: Process ID
            instances_total: Total number of managed instances
            instances_healthy: Number of healthy instances
            instances_unhealthy: Number of unhealthy instances
            total_requests: Total requests processed
            active_requests: Currently active requests
            errors: Total error count
            start_time: Manager start timestamp
            memory_mb: Memory usage in MB
            cpu_percent: CPU usage percentage
            metadata: Additional metadata dictionary
            manager_id: Canonical manager identity (ADR-0105 §R3): the local
                inference manager passes its ``MOTET_LOCAL_INFERENCE_MANAGER_ID``.
                When none is given it is synthesized from the type and
                ``worker_id``.
            served_workers: Workers this manager currently serves. Defaults
                to ``[]``: the served set is computed by /managers/status
                from worker->manager bindings (ADR-0105 §R3, ADR-0153); a
                manager never reports itself as a served worker.
            tenant_id: The tenant the manager serves; ``None`` is the platform tenant.
        """
        # Calculate uptime
        uptime_seconds = 0.0
        if start_time:
            uptime_seconds = time.time() - start_time

        resolved_manager_id = manager_id or f"{manager_type.value}-{worker_id}"
        resolved_served_workers = list(served_workers) if served_workers is not None else []

        manager_status = ManagerStatus(
            worker_id=worker_id,
            manager_type=manager_type,
            status=status,
            last_update=time.time(),
            pid=pid,
            manager_id=resolved_manager_id,
            served_workers=resolved_served_workers,
            instances_total=instances_total,
            instances_healthy=instances_healthy,
            instances_unhealthy=instances_unhealthy,
            total_requests=total_requests,
            active_requests=active_requests,
            errors=errors,
            start_time=start_time,
            uptime_seconds=uptime_seconds,
            memory_mb=memory_mb,
            cpu_percent=cpu_percent,
            metadata=metadata or {}
        )
        
        # Store in Redis with TTL — keyed by manager_id (ADR-0105 §R3) so
        # multiple managers with the same observability worker_id tag
        # (e.g. two manager services on different deployments
        # sharing one Valkey) do not stomp on each other.
        key = self._get_redis_key(tenant_id, resolved_manager_id, manager_type)
        self.redis.hset(key, mapping={
            k: json.dumps(v) if isinstance(v, (dict, list)) else str(v)
            for k, v in manager_status.to_dict().items()
        })
        self.redis.expire(key, self.STATUS_TTL)
        self.redis.sadd(manager_registered_key(tenant_id), key)
    
    def get_status(
        self,
        manager_id: str,
        manager_type: ManagerType,
        tenant_id: Optional[str] = None,
    ) -> Optional[ManagerStatus]:
        """
        Get status for a specific manager.

        Args:
            manager_id: Canonical manager identity (ADR-0105 §R3): the local
                inference manager's ``MOTET_LOCAL_INFERENCE_MANAGER_ID``, or the
                synthesized ``local_inference-{worker_id}`` value.
            manager_type: Type of manager
            tenant_id: The tenant the manager serves; ``None`` is the platform tenant.

        Returns:
            ManagerStatus object or None if not found
        """
        key = self._get_redis_key(tenant_id, manager_id, manager_type)
        data = cast(Dict[Any, Any], cast(Any, self.redis).hgetall(key))
        return self._parse_status_hash(data)

    def get_all_statuses(self, tenant_ids: Optional[Iterable[str]] = None) -> List[ManagerStatus]:
        """The statuses of every tenant's managers, the platform's included; only ``tenant_ids``' when given."""
        return [status for _tenant, status in self.get_statuses_by_tenant(tenant_ids)]

    def get_statuses_by_tenant(self, tenant_ids: Optional[Iterable[str]] = None) -> List[Tuple[str, ManagerStatus]]:
        """``(tenant, status)`` for every tenant's managers, the platform tenant's included; only ``tenant_ids``' when given.

        Lists each tenant's ``{tenant}:manager:registered`` (full status-hash
        keys) then ``HGETALL`` each, one pipeline per Valkey. Empty hashes
        are skipped and dropped from their set. Does not scan the keyspace.
        """
        from motet.core.distributed.tenant_valkey_sleep import sweeping
        from motet.core.tenancy.tenant_projection import for_each_tenant

        only = None if tenant_ids is None else set(tenant_ids)
        owned: List[Tuple[str, str]] = []
        tenant_of: Dict[str, str] = {}
        # Every tenant in turn: a sweep, which passes over a tenant whose Valkey sleeps (no manager runs there).
        with sweeping():
            for tenant_id in for_each_tenant(self.redis, platform=True):
                if only is not None and tenant_id not in only:
                    continue
                registered = manager_registered_key(tenant_id)
                tenant_of[registered] = tenant_id
                owned.extend((registered, redis_text(member))
                             for member in (cast(Any, self.redis).smembers(registered) or []))
            hashes = self._hgetall_many([key for _set, key in owned])

        statuses: List[Tuple[str, ManagerStatus]] = []
        stale: Dict[str, List[str]] = {}
        for (registered, key), data in zip(owned, hashes):
            if isinstance(data, TenantValkeyAsleepReply):
                continue  # its tenant's Valkey fell asleep under the pass: not read, and not stale
            if not data:
                stale.setdefault(registered, []).append(key)
                continue
            try:
                status = self._parse_status_hash(data)
            except Exception as e:
                logger.warning(
                    "manager_status_load_failed",
                    redis_key=key,
                    error=str(e),
                    exc_info=True,
                )
                continue
            if status is not None:
                statuses.append((tenant_of[registered], status))

        for registered, keys in stale.items():
            self.redis.srem(registered, *keys)

        return statuses
    
    def is_stale(self, status: ManagerStatus) -> bool:
        """
        Check if a manager status is stale (hasn't updated recently).
        
        Args:
            status: ManagerStatus object
            
        Returns:
            True if stale, False otherwise
        """
        age = time.time() - status.last_update
        return age > self.STATUS_TTL

    def _hgetall_many(self, keys: List[str]) -> List[Any]:
        """Fetch many hashes, one non-transactional pipeline per Valkey (a tenant's keys are on its own)."""
        if not keys:
            return []
        return pipelined_by_valkey(self.redis, keys, lambda pipe, key: pipe.hgetall(key))

    def _parse_status_hash(self, data: Dict[Any, Any]) -> Optional[ManagerStatus]:
        """Build a ManagerStatus from a Redis hash, or None if empty."""
        if not data:
            return None

        parsed_data: Dict[str, Any] = {}
        for k_str, v_str in data.items():
            if k_str in ["metadata"]:
                try:
                    parsed_data[k_str] = json.loads(v_str)
                except (json.JSONDecodeError, ValueError, TypeError):
                    parsed_data[k_str] = v_str
            elif k_str == "served_workers":
                try:
                    parsed_data[k_str] = json.loads(v_str)
                except (json.JSONDecodeError, ValueError, TypeError):
                    parsed_data[k_str] = []
            elif k_str in [
                "last_update",
                "start_time",
                "uptime_seconds",
                "memory_mb",
                "cpu_percent",
            ]:
                try:
                    parsed_data[k_str] = float(v_str) if v_str != "None" else None
                except (ValueError, TypeError):
                    parsed_data[k_str] = 0.0
            elif k_str in [
                "pid",
                "instances_total",
                "instances_healthy",
                "instances_unhealthy",
                "total_requests",
                "active_requests",
                "errors",
            ]:
                try:
                    parsed_data[k_str] = int(v_str) if v_str != "None" else None
                except (ValueError, TypeError):
                    parsed_data[k_str] = 0
            else:
                parsed_data[k_str] = v_str

        return ManagerStatus.from_dict(parsed_data)

