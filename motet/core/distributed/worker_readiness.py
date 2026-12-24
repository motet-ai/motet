"""
Motet - Worker Readiness Service

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-21

Description:
    Comprehensive worker readiness service for the Motet distributed framework.
    Manages worker lifecycle states, health monitoring, the components each worker serves, and
    readiness queries for intelligent command routing. Includes worker registration,
    heartbeat management, and automatic cleanup of stale workers. Fleet listing
    uses the ``worker:registered`` membership set plus per-id hashes (not a
    keyspace scan). Each registration stamps the worker process Motet product
    version so operators can detect mixed-version fleets. Registration also
    records the worker's tenant assignment (``assigned_tenant_id``: tenant
    slug, "platform", or "unassigned" for the blank pool) so the router can
    enforce tenant compute-domain isolation; ``update_worker_assignment``
    rewrites it when a blank worker is claimed for a tenant. Lifecycle start
    and guest resume stamp ``lifecycle_backend`` / shelf / snapshot / slot so
    Manage can label Firecracker seats without inferring from process env.

Dependencies:
    - pydantic: Data validation and model definitions
    - enum: Worker state enumeration
    - time: Timestamp and duration management
    - json: Data serialization
    - Redis manager for distributed state storage
    - readiness_scripts: the script that moves a row's active command count

Usage:
    from motet.core.distributed.worker_readiness import WorkerReadinessService, WorkerState
    
    service = WorkerReadinessService()
    service.register_worker("worker_id", serves=["core", "mcp"], implements=["core", "mcp", "runtime"])
    ready_workers = service.get_ready_workers()

Notes:
    - Supports multiple worker states (starting, warming, ready, accepting, busy, unhealthy)
    - A row carries ``serves`` and ``implements`` (``motet.core.workers.components``), which the router reads
    - Provides health monitoring with memory and CPU usage tracking
    - Records each worker's pool type (asyncio, threads, fork)
    - Only register writes a whole row. The heartbeat writes
      ``last_heartbeat`` and ``state``, and every updater writes only the
      fields it owns (``_store_worker_info(fields=...)``), so a field another
      writer changed in between (a claim's assignment, the HINCRBY slot
      counter) is never written back from a stale read
    - A command's start and end move ``active_commands`` in one round trip:
      the readiness script (only on an existing row, never below zero) and
      the worker's own id added to its registered set, in one pipeline
    - Includes automatic cleanup of stale and unhealthy workers
    - Integrates with Redis for distributed state management
    - A tenant's seat keeps its rows and sets under its tenant
      (``{tenant}:worker:registration:{id}``, ``{tenant}:worker:tools:{id}``,
      ``{tenant}:worker:registered``, ``{tenant}:worker:ready``); a blank-pool
      seat and a platform member keep the unprefixed names. ``worker_scope`` says which: this process's assignment for its
      own rows; for another worker, the tenant the published roster groups
      put it in, else where its registration is (under the caller's tenant
      or the seat registry's, else unprefixed). A claimed blank moves its
      rows under its tenant (``move_to_tenant``).
    - ``get_tenant_workers`` / ``get_tenant_ready_workers`` list one tenant's
      workers and the platform's from two scopes (unprefixed and the
      tenant's): what a seat start and its roster publish read, so their
      cost does not grow with the number of awake tenants
    - Lists the fleet with ``SMEMBERS`` of each scope's registered set
      (unprefixed, then every tenant in the index) and a pipelined
      ``HGETALL`` per id
    - Stale set prune pipelines ``EXISTS`` for each member (one RTT per set)
    - The ready set is the ready-only set; do not use it as the full roster
    - The hash stores an optional field's None as ``"None"``;
      ``WorkerInfo`` reads it back as None, so a row with no assignment
      routes nowhere, not as a tenant named ``none``
    - Active-command counters move only by HINCRBY when the registration hash
      already exists. Heartbeat and other hash rewrites omit the field so a
      stale snapshot cannot stick Manage Active after a slice ends.
    - Supports tool discovery and MCP tool integration
    - The detailed tool roster lives in ``[{tenant}:]worker:tools:{worker_id}`` (JSON
      string, registration TTL); the registration hash carries only
      ``tool_count`` / ``mcp_tool_count`` so per-dispatch ``get_all_workers``
      stays small. ``get_worker_tools`` reads the roster; an unchanged roster
      write only refreshes the side-key TTL.
    - ``touch_worker_ready`` refreshes heartbeat and ready-set membership
      without rewriting the registration hash (snapshot resume)
    - A seat routes from its tenant's published roster plus its own row once
      it has registered one; until the roster lists
      the seat, its own row is read live, so the wake's steps (register,
      ready, tenant) are seen in order. The group copies are re-read when
      their version moves (``tenant_roster.RosterReader``). The reader and the
      own worker id are process-wide (a router built before a snapshot holds
      its own service) and the snapshot quiesce clears them.
    - ``routing_workers(tenant_id)`` is the router's read: a seat's view, or
      for a fleet process the command's tenant's, the platform's and the
      shared groups; until a publisher has published, the full roster (two
      second copy).
    - A fleet process's roster writes (register, state, assignment, ready
      membership, removal) bump ``motet:roster:changes`` so the publisher
      republishes at once. A seat's writes do not.
    - Stale cleanup treats a registration key with a positive Redis TTL as
      live. Heartbeat ``EXPIRE`` uses Redis server time, so a guest whose
      wall clock lags after snapshot restore is not deleted.
"""


import hashlib
import os
import time
import json
from enum import Enum
from typing import Any, Dict, Iterable, List, Optional, Set
from pydantic import BaseModel, field_validator

import structlog

from ..._version import get_version
from .redis_manager import get_sync_redis_client
from .plane_router import TenantNotRead
from .tenant_keys import seat_key, seat_scope, worker_registration_key, worker_utilization_key
from .tenant_valkey_reach import TenantValkeyUnreachable
from ..workers.concurrency_primitives import worker_sleep
from motet.core.utils.env import parse_flag
from motet.core.utils.redis_decode import decode_bytes, redis_text

logger = structlog.get_logger(__name__)


class WorkerState(Enum):
    """Worker lifecycle states"""
    STARTING = "starting"
    WARMING = "warming"
    READY = "ready"
    ACCEPTING = "accepting"
    BUSY = "busy"
    UNHEALTHY = "unhealthy"
    # Lifecycle-managed states (worker stays in registry for UI visibility)
    STOPPED = "stopped"
    TERMINATING = "terminating"
    RESTARTING = "restarting"


# A registration hash without these is a fragment, not a worker: a field
# write (heartbeat, tool counts) that landed after the row was retired.
REQUIRED_REGISTRATION_FIELDS = ("worker_id", "state", "serves", "implements")


def _is_partial_registration(data: Dict[str, Any]) -> bool:
    return not all(field in data for field in REQUIRED_REGISTRATION_FIELDS)


class WorkerInfo(BaseModel):
    """Worker information stored in registry"""
    worker_id: str
    state: WorkerState
    # The components this worker takes unpinned work for, and those its image implements
    # (``motet.core.workers.components``); the router reads both.
    serves: List[str]
    implements: List[str]
    last_heartbeat: float
    warmup_completed: bool
    active_commands: int = 0
    #: When a command last started or finished on this worker (epoch seconds; 0 for none yet). The idle sweep
    #: reads it, so a command that starts and ends between two sweeps still counts as activity.
    last_command_at: float = 0
    max_concurrency: int = 6
    tool_count: int = 0
    mcp_tool_count: int = 0
    # Detailed tool roster lives in the ``worker:tools:{worker_id}`` side key
    # (see ``get_worker_tools``), NOT in this registration hash: the router
    # HGETALLs every registration on every dispatch and must not pay for a
    # multi-KB roster per worker. This field stays for API shape; it is empty
    # in stored registrations.
    tools: List[Dict[str, Any]] = []
    startup_time: float = 0
    warmup_duration_ms: int = 0
    
    # Worker concurrency model (ADR-0033)
    pool_type: Optional[str] = None  # "asyncio", "threads", or "fork"

    # Tenant compute domain assignment (ADR-0151). A tenant id when the worker
    # serves exactly one tenant's commands; "platform" for lifecycle/admin
    # pools; "unassigned" for blank warm-checkout-pool workers (never
    # routable); None only for a row that names none, which routes nowhere
    # (a worker with no assignment refuses to boot).
    assigned_tenant_id: Optional[str] = None


    # Motet product version of the process that last registered this worker.
    motet_version: Optional[str] = None

    # Host that started this seat (firecracker / docker). Written by
    # SeatLifecycleService after start/restart and by the guest from
    # resume.json (MOTET_SEAT_LIFECYCLE_*). Re-registration must preserve it.
    lifecycle_backend: Optional[str] = None
    lifecycle_shelf: Optional[str] = None
    lifecycle_snapshot_id: Optional[str] = None
    lifecycle_slot: Optional[int] = None

    @field_validator(
        "pool_type",
        "assigned_tenant_id",
        "motet_version",
        "lifecycle_backend",
        "lifecycle_shelf",
        "lifecycle_snapshot_id",
        mode="before",
    )
    @classmethod
    def _coerce_optional_text(cls, value: Any) -> Any:
        # The registration hash stores None as "None" (encode_hash_fields);
        # read back, that is None. A row's missing assigned_tenant_id would
        # otherwise read as a tenant named "none".
        if value is None:
            return None
        text = str(value).strip()
        if not text or text in {"None", "null", "none"}:
            return None
        return text

    @field_validator("lifecycle_slot", mode="before")
    @classmethod
    def _coerce_lifecycle_slot(cls, value: Any) -> Any:
        if value is None or value == "":
            return None
        if isinstance(value, str) and value.strip() in {"None", "null", "none"}:
            return None
        return value
    
    # Health metrics
    memory_usage_mb: float = 0.0
    cpu_usage_percent: float = 0.0
    uptime_seconds: float = 0.0
    
    def to_dict(self) -> Dict[str, Any]:
        """Convert to dictionary for Redis storage using Pydantic's serialization"""
        # Use Pydantic's model_dump with mode='json' for proper serialization
        data = self.model_dump(mode='json')
        return data
    
    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> 'WorkerInfo':
        """Create from dictionary loaded from Redis using Pydantic's validation"""
        # Hash fields hold lists and dicts as JSON strings
        if 'tools' in data and isinstance(data['tools'], str):
            try:
                data['tools'] = json.loads(data['tools'])
            except (json.JSONDecodeError, TypeError):
                data['tools'] = []
        if "lifecycle_slot" in data:
            data["lifecycle_slot"] = _optional_stamp_slot(data.get("lifecycle_slot"))
        for stamp_key in (
            "lifecycle_backend",
            "lifecycle_shelf",
            "lifecycle_snapshot_id",
        ):
            if stamp_key in data:
                data[stamp_key] = _optional_stamp_text(data.get(stamp_key))
        
        # Use Pydantic's model_validate for proper deserialization
        # This handles all type conversions automatically
        return cls.model_validate(data)


def normalize_lifecycle_backend(method: Optional[str]) -> Optional[str]:
    """Collapse backend method tags to the Manage/API backend name."""
    raw = (method or "").strip().lower()
    if not raw or raw in {"none", "null"}:
        return None
    if raw.startswith("docker"):
        return "docker"
    if raw.startswith("firecracker"):
        return "firecracker"
    if raw.startswith("http"):
        return "http"
    return raw


def _optional_stamp_text(value: Any) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip()
    if not text or text in {"None", "null"}:
        return None
    return text


def _optional_stamp_slot(value: Any) -> Optional[int]:
    if value is None or value == "":
        return None
    if isinstance(value, str) and value.strip() in {"None", "null", "none"}:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None



def _seat_lifecycle_from_environ() -> Dict[str, Any]:
    """Guest resume stamps (MOTET_SEAT_LIFECYCLE_*), if this process is a seat."""
    return {
        "lifecycle_backend": normalize_lifecycle_backend(
            os.getenv("MOTET_SEAT_LIFECYCLE_BACKEND")
        ),
        "lifecycle_shelf": _optional_stamp_text(os.getenv("MOTET_SEAT_LIFECYCLE_SHELF")),
        "lifecycle_snapshot_id": _optional_stamp_text(
            os.getenv("MOTET_SEAT_LIFECYCLE_SNAPSHOT_ID")
        ),
        "lifecycle_slot": _optional_stamp_slot(os.getenv("MOTET_SEAT_LIFECYCLE_SLOT")),
    }


class WorkerReadinessService:
    """
    Service for managing worker readiness state and routing decisions.
    
    This service provides:
    - Worker registration and state management
    - Readiness tracking and queries
    - Health monitoring and cleanup
    - Load balancing support
    """
    
    # Key shapes; a tenant's seat's keys carry its tenant first (``seat_key``).
    WORKERS_KEY_PREFIX = "worker:registration:"
    WORKER_TOOLS_KEY_PREFIX = "worker:tools:"
    REGISTERED_WORKERS_SET = "worker:registered"
    READY_WORKERS_SET = "worker:ready"

    @property
    def redis_client(self) -> Any:
        """The readiness client, from the current Redis manager.

        Resolved on each use, not captured: a service a long-lived object
        holds (a router built in a seat's golden) must follow the manager,
        which a snapshot quiesce drops and the wake rebuilds from the seat's
        own URL. Typed Any: redis-py's ResponseT generic otherwise makes
        sync methods look awaitable to the type checker.
        """
        override = getattr(self, "_redis_override", None)
        if override is not None:
            return override
        return get_sync_redis_client("worker_readiness")

    @redis_client.setter
    def redis_client(self, client: Any) -> None:
        self._redis_override = client

    # A seat's view state is the process's, not an instance's: a router built
    # before a snapshot keeps its own service, and must see the registration
    # the wake writes through the current one.
    @property
    def _roster_reader(self) -> Any:
        reader = _SEAT_STATE["reader"]
        if reader is None:
            from .tenant_roster import RosterReader

            reader = _SEAT_STATE["reader"] = RosterReader()
        return reader

    @property
    def _own_worker_id(self) -> Optional[str]:
        """This process's worker id once it has registered or touched its own row.

        None in a process that is not a Taskiq worker.
        """
        own: Optional[str] = _SEAT_STATE["own_worker_id"]
        return own

    @_own_worker_id.setter
    def _own_worker_id(self, value: Optional[str]) -> None:
        _SEAT_STATE["own_worker_id"] = value

    def __init__(self):
        # An injected client (tests); otherwise redis_client resolves from the
        # Redis manager on each use (see the property).
        self._redis_override: Any = None
        self.WORKER_HEARTBEAT_TTL = 120  # 2 minutes
        # Fingerprint of the last tool roster written per worker, so an
        # unchanged roster only refreshes the side key TTL instead of
        # rewriting the payload (the health-check loop republishes every
        # couple of seconds).
        self._tools_fingerprints: Dict[str, str] = {}
    
    def shutdown(self):
        """Shutdown the service and cleanup resources"""
        if self.redis_client:
            self.redis_client.close()

    # --- where a worker's keys are ---

    def scope_of(self, worker_id: str, tenant_id: Optional[str] = None) -> str:
        """The tenant ``worker_id``'s keys are under, "" for the unprefixed ones (``worker_scope``)."""
        return worker_scope(worker_id, tenant_id, redis_client=self.redis_client)

    def registration_key(self, worker_id: str, scope: str) -> str:
        return worker_registration_key(scope, worker_id)

    def tools_key(self, worker_id: str, scope: str) -> str:
        return seat_key(scope, f"{self.WORKER_TOOLS_KEY_PREFIX}{worker_id}")

    def registered_set(self, scope: str) -> str:
        return seat_key(scope, self.REGISTERED_WORKERS_SET)

    def ready_set(self, scope: str) -> str:
        return seat_key(scope, self.READY_WORKERS_SET)

    def fleet_scopes(self) -> List[str]:
        """Every scope a fleet listing reads: the unprefixed keys, then each tenant in the index."""
        from motet.core.tenancy.tenant_projection import fleet_seat_scopes, for_each_tenant

        return fleet_seat_scopes(for_each_tenant(self.redis_client, platform=True))

    def _locate(self, worker_id: str, tenant_id: Optional[str] = None) -> "tuple[str, Optional[WorkerInfo]]":
        """(scope, row) of ``worker_id``: its scope and its registration, read directly."""
        scope = self.scope_of(worker_id, tenant_id)
        return scope, self._read_registration(worker_id, scope)
    
    def register_worker(self, 
                            worker_id: str, 
                            serves: List[str],
                            implements: List[str],
                            max_concurrency: int = 6,
                            pool_type: Optional[str] = None,
                            skip_stale_cleanup: bool = False,
                            tenant_id: Optional[str] = None) -> None:
        """Register a new worker in STARTING state with stale entry cleanup (ADR-0033: added pool_type)

        Preserves out-of-band binding fields
        (the lifecycle seat stamp) when
        an entry already exists, so a later re-registration in the same
        process boot doesn't clobber them. Firecracker guests re-register
        after resume with the same seat stamp.

        ``tenant_id`` is for a row the platform writes for a seat it starts
        (``unassigned`` for a blank): the seat's assignment, not this
        process's. Without it the row is this process's own.
        """
        if not skip_stale_cleanup:
            # Pruning other workers' set entries is fleet maintenance: a
            # tenant or blank worker (a seat) registers without it.
            from motet.core.workers.worker_assignment import serves_whole_fleet

            if serves_whole_fleet():
                self._cleanup_stale_worker_entries()

        # Tenant compute domain assignment (ADR-0151). Resolved once per
        # process from MOTET_WORKER_ASSIGNED_TENANT_ID / MOTET_WORKER_BLANK_POOL
        # (or a later warm-pool claim) and advertised so the router can apply
        # fail-closed tenant filtering.
        assigned_tenant_id: Optional[str] = tenant_id
        try:
            from ..workers.worker_assignment import get_worker_assignment

            if tenant_id is None:
                assigned_tenant_id = get_worker_assignment()
        except Exception as e:
            logger.warning(
                "worker_assignment_resolution_failed",
                worker_id=worker_id,
                error=str(e),
            )

        scope = seat_scope(assigned_tenant_id)
        existing = self._read_registration(worker_id, scope)
        env_stamp = _seat_lifecycle_from_environ()
        stamp_backend = env_stamp["lifecycle_backend"] or _optional_stamp_text(
            getattr(existing, "lifecycle_backend", None) if existing else None
        )
        stamp_shelf = env_stamp["lifecycle_shelf"] or _optional_stamp_text(
            getattr(existing, "lifecycle_shelf", None) if existing else None
        )
        stamp_snapshot = env_stamp["lifecycle_snapshot_id"] or _optional_stamp_text(
            getattr(existing, "lifecycle_snapshot_id", None) if existing else None
        )
        stamp_slot = env_stamp["lifecycle_slot"]
        if stamp_slot is None and existing is not None:
            stamp_slot = _optional_stamp_slot(existing.lifecycle_slot)

        worker_info = WorkerInfo(
            worker_id=worker_id,
            state=WorkerState.STARTING,
            serves=sorted(serves),
            implements=sorted(implements),
            last_heartbeat=time.time(),
            warmup_completed=False,
            max_concurrency=max_concurrency,
            pool_type=pool_type,  # ADR-0033: Track worker concurrency model
            startup_time=time.time(),
            assigned_tenant_id=assigned_tenant_id,
            motet_version=get_version(),
            lifecycle_backend=stamp_backend,
            lifecycle_shelf=stamp_shelf,
            lifecycle_snapshot_id=stamp_snapshot,
            lifecycle_slot=stamp_slot,
        )
        
        self._store_worker_info(worker_info, scope=scope, preserve_active_commands=False)
        self._note_own_row(worker_id)
        logger.info(
            "worker_registered",
            worker_id=worker_id,
            state="starting",
            pool_type=pool_type,
            max_concurrency=max_concurrency,
        )
    
    def update_worker_state(self,
                                worker_id: str,
                                state: WorkerState,
                                tenant_id: Optional[str] = None,
                                **kwargs) -> None:
        """Update worker state and optional additional fields
        
        NOTE: Uses synchronous Redis client to ensure immediate consistency.
        This method is called from both sync (parent process) and async contexts.
        """
        from .redis_manager import get_sync_redis_client

        scope, worker_info = self._locate(worker_id, tenant_id)
        if not worker_info:
            logger.warning("worker_state_update_unknown_worker", worker_id=worker_id)
            return
        
        # Update state and any additional fields
        worker_info.state = state
        worker_info.last_heartbeat = time.time()
        
        changed = {"state", "last_heartbeat"}
        for key, value in kwargs.items():
            if hasattr(worker_info, key):
                setattr(worker_info, key, value)
                changed.add(key)
        
        self._store_worker_info(worker_info, scope=scope, fields=changed)

        # Update ready workers set using SYNCHRONOUS Redis client
        # This ensures the set is updated immediately in all contexts
        sync_redis = get_sync_redis_client("worker_readiness")
        if state == WorkerState.READY:
            sync_redis.sadd(self.ready_set(scope), worker_id)
            logger.info("worker_marked_ready", worker_id=worker_id)
        else:
            sync_redis.srem(self.ready_set(scope), worker_id)
            if state != WorkerState.ACCEPTING:  # ACCEPTING is still ready, just busy
                logger.debug("worker_state_changed", worker_id=worker_id, state=state.value)
        self._own_row_changed()
        self._roster_changed()
    
    def update_worker_tools(self,
                           worker_id: str,
                           tools: List[Dict[str, Any]],
                           tool_count: Optional[int] = None,
                           mcp_tool_count: Optional[int] = None) -> None:
        """
        Update worker tool counts and publish the detailed roster.

        The detailed tool list goes to the ``[{tenant}:]worker:tools:{worker_id}``
        side key; the registration hash carries only ``tool_count`` /
        ``mcp_tool_count``. The routing hot path (``get_all_workers``)
        HGETALLs every registration hash per dispatch and must stay small.
        """
        scope, worker_info = self._locate(worker_id)
        if not worker_info:
            logger.warning("worker_tools_update_unknown_worker", worker_id=worker_id)
            return

        self._store_worker_tools(worker_id, tools, scope)

        # Registration hash stores counts only; the roster is on the side key.
        worker_info.tools = []
        if tool_count is not None:
            worker_info.tool_count = tool_count
        if mcp_tool_count is not None:
            worker_info.mcp_tool_count = mcp_tool_count

        # Update last heartbeat to indicate worker is active
        worker_info.last_heartbeat = time.time()

        self._store_worker_info(
            worker_info, scope=scope, fields=("tools", "tool_count", "mcp_tool_count", "last_heartbeat")
        )
        logger.debug("worker_tools_updated", worker_id=worker_id, tools_count=len(tools))

    def _store_worker_tools(self, worker_id: str, tools: List[Dict[str, Any]], scope: str) -> None:
        """
        Write the detailed tool roster to its side key.

        An unchanged roster (same fingerprint as the last write from this
        process) only refreshes the TTL; the payload is rewritten when the
        roster changed or the key expired.
        """
        key = self.tools_key(worker_id, scope)
        ttl_seconds = self.WORKER_HEARTBEAT_TTL * 5  # match registration TTL
        try:
            payload = json.dumps(tools, default=str, sort_keys=True)
            fingerprint = hashlib.sha256(payload.encode("utf-8")).hexdigest()
            if self._tools_fingerprints.get(worker_id) == fingerprint:
                if self.redis_client.expire(key, ttl_seconds):
                    return  # unchanged roster; TTL refreshed
                # Key expired or was deleted: fall through and rewrite.
            self.redis_client.set(key, payload, ex=ttl_seconds)
            self._tools_fingerprints[worker_id] = fingerprint
        except Exception as e:
            logger.warning(
                "worker_tools_store_failed",
                worker_id=worker_id,
                error=str(e),
                error_type=type(e).__name__,
            )

    def get_worker_tools(self, worker_id: str, tenant_id: Optional[str] = None) -> List[Dict[str, Any]]:
        """Read the detailed tool roster for one worker (empty when absent)."""
        key = self.tools_key(worker_id, self.scope_of(worker_id, tenant_id))
        try:
            raw = self.redis_client.get(key)
            if not raw:
                return []
            text = decode_bytes(raw)
            payload = json.loads(text)
            return payload if isinstance(payload, list) else []
        except Exception as e:
            logger.warning(
                "worker_tools_read_failed",
                worker_id=worker_id,
                error=str(e),
                error_type=type(e).__name__,
            )
            return []
    
    def mark_worker_ready(self, 
                              worker_id: str,
                              tool_count: int = 0,
                              mcp_tool_count: int = 0,
                              warmup_duration_ms: int = 0) -> None:
        """Mark worker as ready after successful warmup"""
        self.update_worker_state(
            worker_id, 
            WorkerState.READY,
            warmup_completed=True,
            tool_count=tool_count,
            mcp_tool_count=mcp_tool_count,
            warmup_duration_ms=warmup_duration_ms
        )

    def touch_worker_ready(self, worker_id: str) -> bool:
        """Refresh ready membership when the registration hash already exists.

        One pipeline: heartbeat + state, TTL, registered set, ready set.
        Returns False when the hash is missing so the caller can republish.
        """
        scope = self.scope_of(worker_id)
        key = self.registration_key(worker_id, scope)
        if not self.redis_client.exists(key):
            return False
        pipe = self.redis_client.pipeline(transaction=False)
        pipe.hset(
            key,
            mapping={
                "state": WorkerState.READY.value,
                "last_heartbeat": str(time.time()),
                "warmup_completed": "true",
            },
        )
        pipe.expire(key, self.WORKER_HEARTBEAT_TTL * 5)
        pipe.sadd(self.registered_set(scope), worker_id)
        pipe.sadd(self.ready_set(scope), worker_id)
        pipe.execute()
        self._note_own_row(worker_id)
        self._own_row_changed()
        self._roster_changed()
        logger.info("worker_ready_touched", worker_id=worker_id)
        return True
    
    def update_worker_lifecycle_stamp(
        self,
        worker_id: str,
        *,
        lifecycle_backend: Optional[str] = None,
        lifecycle_shelf: Optional[str] = None,
        lifecycle_snapshot_id: Optional[str] = None,
        lifecycle_slot: Optional[int] = None,
        tenant_id: Optional[str] = None,
    ) -> bool:
        """Record which host started this seat (Firecracker / Docker / HTTP)."""
        scope, worker_info = self._locate(worker_id, tenant_id)
        if not worker_info:
            logger.warning(
                "worker_lifecycle_stamp_unknown_worker",
                worker_id=worker_id,
                lifecycle_backend=lifecycle_backend,
            )
            return False

        backend = normalize_lifecycle_backend(lifecycle_backend)
        shelf = _optional_stamp_text(lifecycle_shelf)
        snapshot_id = _optional_stamp_text(lifecycle_snapshot_id)
        slot = _optional_stamp_slot(lifecycle_slot)
        if (
            worker_info.lifecycle_backend == backend
            and worker_info.lifecycle_shelf == shelf
            and worker_info.lifecycle_snapshot_id == snapshot_id
            and worker_info.lifecycle_slot == slot
        ):
            return True

        worker_info.lifecycle_backend = backend
        worker_info.lifecycle_shelf = shelf
        worker_info.lifecycle_snapshot_id = snapshot_id
        worker_info.lifecycle_slot = slot
        worker_info.last_heartbeat = time.time()
        self._store_worker_info(
            worker_info,
            scope=scope,
            fields=(
                "lifecycle_backend", "lifecycle_shelf", "lifecycle_snapshot_id", "lifecycle_slot", "last_heartbeat",
            ),
        )
        logger.info(
            "worker_lifecycle_stamp_updated",
            worker_id=worker_id,
            lifecycle_backend=backend,
            lifecycle_shelf=shelf,
            lifecycle_snapshot_id=snapshot_id,
            lifecycle_slot=slot,
        )
        return True

    def update_worker_assignment(
        self,
        worker_id: str,
        assigned_tenant_id: Optional[str],
    ) -> bool:
        """
        Advertise the worker's tenant compute domain assignment (ADR-0151).

        Called at registration (from the resolved process assignment) and by
        the warm-pool claim path when a blank worker is checked out for a
        tenant. The router's TenantDomainFilter reads this field to enforce
        fail-closed tenant routing.
        """
        scope, worker_info = self._locate(worker_id)
        if not worker_info:
            logger.warning(
                "worker_assignment_update_unknown_worker",
                worker_id=worker_id,
                assigned_tenant_id=assigned_tenant_id,
            )
            return False

        if worker_info.assigned_tenant_id == assigned_tenant_id:
            return True  # No-op; avoid spurious Redis writes.

        worker_info.assigned_tenant_id = assigned_tenant_id
        worker_info.last_heartbeat = time.time()
        self._store_worker_info(worker_info, scope=scope, fields=("assigned_tenant_id", "last_heartbeat"))
        logger.info(
            "worker_assignment_updated",
            worker_id=worker_id,
            assigned_tenant_id=assigned_tenant_id,
        )
        return True

    def move_to_tenant(self, worker_id: str, tenant_id: str) -> bool:
        """A claimed blank's rows move from the unprefixed keys to its tenant's; False when it has no row.

        The row, its tool roster, its utilization and its set memberships
        are written under the tenant first, then the unprefixed ones are
        deleted, so a reader that resolves the seat finds a row the whole
        time. Its metric samples are recorded under the tenant from here on;
        its members of the unprefixed metrics index go when their samples
        expire (the metrics read drops a member whose sample is gone).
        """
        scope = seat_scope(tenant_id)
        if not scope:
            raise ValueError(f"move_to_tenant needs a product tenant, not {tenant_id!r}")
        worker_info = self._read_registration(worker_id, "")
        if not worker_info:
            logger.warning("worker_move_to_tenant_no_row", worker_id=worker_id, tenant_id=scope)
            return False
        was_ready = bool(self.redis_client.sismember(self.ready_set(""), worker_id))
        tools_payload = self.redis_client.get(self.tools_key(worker_id, ""))
        utilization = self.redis_client.hgetall(worker_utilization_key("", worker_id))
        worker_info.assigned_tenant_id = scope
        worker_info.last_heartbeat = time.time()
        self._store_worker_info(worker_info, scope=scope, preserve_active_commands=False)
        pipe = self.redis_client.pipeline(transaction=False)
        if tools_payload:
            pipe.set(self.tools_key(worker_id, scope), tools_payload, ex=self.WORKER_HEARTBEAT_TTL * 5)
        if was_ready:
            pipe.sadd(self.ready_set(scope), worker_id)
        if utilization:
            pipe.hset(worker_utilization_key(scope, worker_id), mapping=utilization)
        pipe.delete(self.registration_key(worker_id, ""), self.tools_key(worker_id, ""),
                    worker_utilization_key("", worker_id))
        pipe.srem(self.ready_set(""), worker_id)
        pipe.srem(self.registered_set(""), worker_id)
        pipe.execute()
        self._own_row_changed()
        self._roster_changed()
        logger.info("worker_moved_to_tenant", worker_id=worker_id, tenant_id=scope, ready=was_ready)
        return True


    def update_worker_capacity(self, 
                                worker_id: str,
                                max_concurrency: int) -> None:
        """
        Update the advertised slot ceiling used by routing and Manage.

        Asyncio / threads / greenlet pools publish
        ``MOTET_WORKER_CONCURRENCY`` / ``--max-async-tasks``. Fork
        publishes discovered process count.

        Args:
            worker_id: Worker ID to update
            max_concurrency: Slot ceiling (or fork process count)
        """
        scope, worker_info = self._locate(worker_id)
        if not worker_info:
            logger.warning("worker_capacity_update_unknown_worker", worker_id=worker_id)
            return
        
        # Only update if capacity has changed
        old_capacity = worker_info.max_concurrency
        if old_capacity != max_concurrency:
            worker_info.max_concurrency = max_concurrency
            worker_info.last_heartbeat = time.time()
            
            self._store_worker_info(worker_info, scope=scope, fields=("max_concurrency", "last_heartbeat"))
            
            logger.info(
                "worker_capacity_updated",
                worker_id=worker_id,
                old_capacity=old_capacity,
                max_concurrency=max_concurrency,
            )
        # If capacity hasn't changed, no need to update or log
    
    def worker_heartbeat(self, 
                             worker_id: str,
                             active_commands: int = 0,
                             current_state: Optional[WorkerState] = None,
                             re_register_on_missing: bool = False) -> bool:
        """
        Update worker heartbeat and current status (REAL-TIME updates using UnifiedRedisManager)
        
        Enhanced with:
        - Connection health validation
        - Automatic re-registration if worker key is missing
        - Extended TTL for sleep scenarios
        - Better error handling
        
        Args:
            worker_id: Worker identifier
            active_commands: Ignored. Slot occupancy is HINCRBY-only; a
                caller snapshot here used to overwrite the live counter and
                stick Manage Active at 1 after a slice ended.
            current_state: Optional explicit state override
            re_register_on_missing: If True, attempt to re-register worker if key is missing
            
        Returns:
            True if heartbeat succeeded, False otherwise
        """
        from .redis_manager import (
            retrieve_structured_data_sync, 
            get_sync_redis_client,
            get_redis_manager
        )
        
        try:
            # Check Redis connection health first
            redis_manager = get_redis_manager()
            if not redis_manager.health_check_sync("worker_readiness"):
                logger.warning("worker_heartbeat_redis_unhealthy", worker_id=worker_id)
                return False
            
            # Typed as Any for the same reason as self.redis_client above.
            sync_redis: Any = get_sync_redis_client("worker_readiness")
            
            # Get existing worker info using standardized Redis manager
            scope = self.scope_of(worker_id)
            worker_key = self.registration_key(worker_id, scope)
            worker_data = retrieve_structured_data_sync("worker_readiness", worker_key, format_type="hash")
            
            if worker_data:
                # Update heartbeat and status. Never write active_commands:
                # HINCRBY is the only mutator after register.
                worker_data['last_heartbeat'] = str(time.time())
                worker_data.pop('active_commands', None)
                live_active = self._read_active_commands(sync_redis, worker_key)
                
                # Update state if provided
                if current_state:
                    worker_data['state'] = current_state.value
                else:
                    # Auto-determine state based on the live counter, not the
                    # caller snapshot (that snapshot races with slice end).
                    current_state_value = worker_data.get('state', WorkerState.READY.value)
                    max_concurrency = int(worker_data.get('max_concurrency', 6))
                    
                    if current_state_value in [WorkerState.READY.value, WorkerState.ACCEPTING.value, WorkerState.BUSY.value]:
                        if live_active >= max_concurrency:
                            worker_data['state'] = WorkerState.BUSY.value
                        elif live_active > 0:
                            worker_data['state'] = WorkerState.ACCEPTING.value
                        else:
                            worker_data['state'] = WorkerState.READY.value
                
                # Write only what the heartbeat owns. Writing back the whole row
                # read above would put back any field another writer changed in
                # between: a claim's assigned_tenant_id landing between this read
                # and write reverted to "unassigned" and never came back (dev, a
                # 30-tenant burst: the platform waited 330 s for the claim).
                sync_redis.hset(
                    worker_key,
                    mapping={"last_heartbeat": worker_data["last_heartbeat"], "state": worker_data["state"]},
                )
                
                # Set extended TTL (5x heartbeat interval for sleep resilience) - using synchronous Redis client
                # This gives us 10 minutes of TTL, enough to handle most sleep scenarios
                extended_ttl = self.WORKER_HEARTBEAT_TTL * 5  # 120 * 5 = 600 seconds (10 minutes)
                sync_redis.expire(worker_key, extended_ttl)
                self._mark_registered(sync_redis, worker_id, scope)
                
                # Real-time logging for immediate updates
                if live_active > 0:
                    logger.debug(
                        "worker_heartbeat_state_updated",
                        worker_id=worker_id,
                        state=worker_data.get("state"),
                        active_commands=live_active,
                    )
                
                # Get the current state for ready workers set management
                state = WorkerState(worker_data['state'])
            else:
                # Worker not registered - handle based on re_register_on_missing flag
                if re_register_on_missing:
                    logger.warning(
                        "worker_heartbeat_unregistered_reregistration_requested",
                        worker_id=worker_id,
                    )
                    # Re-registration should be handled by the caller (parent_coordinator)
                    return False
                else:
                    logger.warning("worker_heartbeat_unregistered_skipping", worker_id=worker_id)
                    return False
            
            # Update ready workers set based on state with TTL - using synchronous Redis client
            if state in [WorkerState.READY, WorkerState.ACCEPTING]:
                moved = sync_redis.sadd(self.ready_set(scope), worker_id)
                # The set's TTL is fleet maintenance: a seat could otherwise
                # shorten it and empty its tenant's routing.
                from motet.core.workers.worker_assignment import serves_whole_fleet

                if serves_whole_fleet():
                    sync_redis.expire(self.ready_set(scope), self.WORKER_HEARTBEAT_TTL * 4)
            else:
                moved = sync_redis.srem(self.ready_set(scope), worker_id)
            self._own_row_changed()
            if moved:
                self._roster_changed()

            return True
                
        except Exception as e:
            logger.error(
                "worker_heartbeat_failed",
                worker_id=worker_id,
                error=str(e),
                exc_info=True,
            )
            return False
    
    def _seat_view(self) -> Optional[tuple]:
        """(workers, ready ids) from the tenant's and the platform's roster, for a worker
        that does not serve the whole fleet; None for the platform worker and other fleet processes.

        A seat never reads the fleet roster: the platform publishes the part it
        may see (``tenant_roster``). Group copies are re-read when their version moves.
        """
        from motet.core.workers.worker_assignment import roster_tenant, serves_whole_fleet

        if serves_whole_fleet():
            return None
        from .tenant_roster import PLATFORM_GROUP

        tenant = roster_tenant()
        groups = [PLATFORM_GROUP] + ([tenant] if tenant else [])
        workers, ready = self._roster_reader.read(groups, self.redis_client, copy_in=tenant)
        workers, ready = self._with_own_row(workers, ready)
        if not workers:
            # Fail closed: no fleet read. The platform republishes every few seconds.
            logger.warning("tenant_roster_empty", tenant_id=tenant, note="no routable workers until the platform publishes")
        return workers, ready

    def routing_workers(self, tenant_id: Optional[str]) -> tuple:
        """(worker_id -> WorkerInfo, trusted) for routing a command of ``tenant_id``.

        ``trusted`` says the tenants are already the registry's (a published
        roster); the full-roster read leaves that to the router.
        """
        view = self._seat_view()
        if view is not None:
            return dict(view[0]), True
        from .tenant_roster import routing_groups

        published = self._roster_reader.read(routing_groups(tenant_id), self.redis_client, need_publisher=True)
        if published is not None:
            return published[0], True
        cached = _SEAT_STATE["fleet"]
        if cached is None or time.monotonic() - cached[0] >= _FLEET_COPY_SECONDS:
            unread: Set[str] = set()
            cached = (time.monotonic(), self.get_all_workers(unread=unread), unread)
            _SEAT_STATE["fleet"] = cached
        scope = seat_scope(tenant_id)
        if scope and scope in cached[2]:
            # Its workers were not read, which is not the same as having none.
            raise TenantValkeyUnreachable(f"tenant {scope!r}'s Valkey does not answer: its workers could not be read")
        return dict(cached[1]), False

    def _with_own_row(self, workers: Dict[str, WorkerInfo], ready: Any) -> tuple:
        """Add this seat's own registration to its roster view.

        The platform republishes rosters every few seconds, so a seat that has
        just woken is not in its tenant's roster yet; without its own row a
        command it runs cannot route a child to itself. A seat may read its
        own row and test its own membership of the ready set. A process that
        has not registered a row has none to add.
        """
        from motet.core.workers.worker_utils import get_worker_id

        own_id = self._own_worker_id
        if not own_id or own_id != get_worker_id() or own_id in workers:
            return workers, ready
        try:
            scope = self.scope_of(own_id)
            own = self._read_registration(own_id, scope)
            if own is None:
                return workers, ready
            workers = {**workers, own_id: own}
            if self.redis_client.sismember(self.ready_set(scope), own_id):
                ready = set(ready) | {own_id}
        except Exception as exc:
            logger.warning("seat_view_own_row_failed", worker_id=own_id, error=str(exc))
        return workers, ready

    def _note_own_row(self, worker_id: str) -> None:
        """Remember this process's worker id when it writes its own registration."""
        from motet.core.workers.worker_utils import get_worker_id

        if worker_id == get_worker_id():
            self._own_worker_id = worker_id

    def _own_row_changed(self) -> None:
        """Drop the full-roster copy after this process writes a registration or ready membership."""
        _SEAT_STATE["fleet"] = None

    def _roster_changed(self) -> None:
        """A fleet process changed what routing reads: the publisher republishes at once.

        A seat's writes do not signal (the gateway refuses the counter); the
        platform publishes when a wake it drives is ready.
        """
        from motet.core.workers.worker_assignment import serves_whole_fleet

        if serves_whole_fleet():
            from .tenant_roster import mark_roster_changed

            mark_roster_changed(self.redis_client)

    def get_ready_workers(self, *, unread: Optional[Set[str]] = None) -> List[str]:
        """The ready workers' ids (``unread``: as for ``get_all_workers``)."""
        return self._ready_workers_in(None, unread)

    def get_tenant_ready_workers(self, tenant_id: Optional[str]) -> List[str]:
        """The ready ids among ``get_tenant_workers(tenant_id)``."""
        return self._ready_workers_in(self.tenant_scopes(tenant_id))

    def _ready_workers_in(self, scopes: Optional[List[str]], unread: Optional[Set[str]] = None) -> List[str]:
        view = self._seat_view()
        if view is not None:
            return sorted(view[1])
        return [worker_id for _scope, ids in self._fleet_sets(self.ready_set, "ready_listing", scopes, unread)
                for worker_id in ids]

    def tenant_scopes(self, tenant_id: Optional[str]) -> List[str]:
        """The scopes one tenant's workers and the platform's are registered in: the unprefixed keys, then the tenant's.

        A worker's row is under the tenant it is assigned to (``scope_of``:
        ``seat_scope`` of its assignment), and routing trusts a row for a
        tenant only when the row says that tenant (``worker_tenancy.resolve``),
        so every worker routing may use for ``tenant_id`` is listed here.
        A tenant whose Valkey sleeps is left out unless this is its work,
        as the fleet's listing leaves it out (``for_each_tenant``): it runs
        no worker, and the read would only be told it sleeps.
        """
        from motet.core.distributed.tenant_valkey_sleep import passed_over
        from motet.core.tenancy.tenant_projection import fleet_seat_scopes

        scope = seat_scope(tenant_id)
        if scope and scope in passed_over():
            scope = ""
        return fleet_seat_scopes([scope])

    def _fleet_sets(self, set_key: Any, what: str, scopes: Optional[List[str]] = None,
                    unread: Optional[Set[str]] = None) -> List[tuple]:
        """(scope, worker ids) of the set ``set_key(scope)`` names in ``scopes``, every fleet scope when None.

        A tenant whose Valkey sleeps runs no worker: the listing is a sweep
        (``sweeping``), whatever work asks for it (a platform command's
        publish lists the fleet), so a sleeping one, in the asleep set or
        not, answers ``ASLEEP`` and is left out (``skipped_tenant``).

        One whose Valkey does not answer is left out of a fleet listing too
        and added to ``unread``: it may run workers this could not read. A
        listing of named ``scopes`` raises for it, since its caller asks
        about that tenant.
        """
        from motet.core.distributed.tenant_valkey_sleep import is_asleep_error, skipped_tenant, sweeping

        found: List[tuple] = []
        with sweeping():
            for scope in (self.fleet_scopes() if scopes is None else scopes):
                try:
                    listed = self.redis_client.smembers(set_key(scope))
                except Exception as exc:
                    if (scopes is None or is_asleep_error(exc)) and skipped_tenant(exc, what=what, tenant_id=scope):
                        if unread is not None and not is_asleep_error(exc):
                            unread.add(scope)
                        continue
                    logger.error("worker_readiness_scope_unreadable", scope=scope, what=what, error=str(exc))
                    raise
                found.append((scope, self._decode_worker_ids(listed)))
        return found
    
    def get_worker_info(self, worker_id: str, tenant_id: Optional[str] = None) -> Optional[WorkerInfo]:
        """A worker's registration; ``tenant_id`` is the tenant the caller works in (``worker_scope``)."""
        from motet.core.workers.worker_utils import get_worker_id

        if worker_id != get_worker_id():
            view = self._seat_view()
            if view is not None:
                # Another worker: only through the tenant's roster.
                roster: Dict[str, WorkerInfo] = view[0]
                return roster.get(worker_id)
        return self._locate(worker_id, tenant_id)[1]

    def _read_registration(self, worker_id: str, scope: str) -> Optional[WorkerInfo]:
        """A worker's registration hash under ``scope``, read directly (a seat reads only its own)."""
        from .redis_manager import retrieve_structured_data_sync

        key = self.registration_key(worker_id, scope)
        data = retrieve_structured_data_sync("worker_readiness", key, format_type="hash")
        
        if not data:
            return None
        
        if _is_partial_registration(data):
            logger.warning(
                "worker_info_corrupted_or_partial",
                worker_id=worker_id,
                available_fields=list(data.keys())[:50],
            )
            self._delete_corrupt_registration(worker_id, scope)
            return None

        try:
            # The standardized Redis manager handles type conversion automatically
            # We just need to handle the WorkerState enum conversion
            if 'state' in data and isinstance(data['state'], str):
                data['state'] = WorkerState(data['state'])
            
            return WorkerInfo.from_dict(data)
        except Exception as e:
            # If validation fails, treat as corrupted and delete the key
            logger.warning(
                "worker_info_validation_failed",
                worker_id=worker_id,
                error=str(e),
                available_fields=list(data.keys())[:50] if isinstance(data, dict) else None,
                exc_info=True,
            )
            self._delete_corrupt_registration(worker_id, scope)
            return None

    def get_worker_active_commands(self, worker_id: str, tenant_id: Optional[str] = None) -> int:
        """Get the current number of active commands for a specific worker (REAL-TIME)"""
        worker_info = self.get_worker_info(worker_id, tenant_id)
        if worker_info:
            return worker_info.active_commands
        return 0  # Default to 0 if worker not found
    
    def increment_active_commands(self, worker_id: str) -> None:
        """Increment active command count for a registered worker."""
        self._adjust_active_commands(worker_id, 1)
    
    def decrement_active_commands(self, worker_id: str) -> None:
        """Decrement active command count for a registered worker."""
        self._adjust_active_commands(worker_id, -1)

    def _adjust_active_commands(self, worker_id: str, delta: int) -> None:
        """Adjust active_commands only when the registration hash exists.

        ``HINCRBY`` / ``HSET`` on a missing key would invent an orphan hash that
        ``SMEMBERS`` of the registered set cannot see. One round trip: the
        readiness script (``readiness_scripts``) checks the row, moves the
        count (never below zero) and stamps it, in the same pipeline as the
        worker's own id added to the registered set. A row that is missing
        takes a second trip to take the id back out, so the set ends as it
        would have without the add.
        """
        from motet.core.distributed.readiness_scripts import (
            ADJUST_ACTIVE_COMMANDS_SCRIPT, ADJUST_ACTIVE_COMMANDS_SHA, ROW_MISSING,
        )
        from motet.core.distributed.redis_manager import get_portal_redis_client

        scope = self.scope_of(worker_id)
        key = self.registration_key(worker_id, scope)
        now = str(time.time())
        # Portal-aware: this runs at the start and the end of every command, on the worker's loop, where a
        # blocking call stalls every other command.
        client = get_portal_redis_client("worker_readiness", sync_client=self.redis_client)
        pipe = client.pipeline(transaction=False)
        pipe.evalsha(ADJUST_ACTIVE_COMMANDS_SHA, 1, key, delta, now)
        self._mark_registered(pipe, worker_id, scope)
        adjusted, marked = pipe.execute(raise_on_error=False)
        if isinstance(marked, Exception):
            raise marked
        if isinstance(adjusted, Exception):
            from redis.exceptions import NoScriptError

            if not isinstance(adjusted, NoScriptError) and "NOSCRIPT" not in str(adjusted):
                raise adjusted
            # The Valkey has not loaded the script yet (it started since): send it whole once.
            adjusted = client.eval(ADJUST_ACTIVE_COMMANDS_SCRIPT, 1, key, delta, now)
        new_active_count = int(adjusted)
        if new_active_count == ROW_MISSING:
            client.srem(self.registered_set(scope), worker_id)
            logger.warning(
                "worker_active_commands_unregistered",
                worker_id=worker_id,
                delta=delta,
            )
            return

        logger.debug(
            "worker_active_commands_adjusted",
            worker_id=worker_id,
            delta=delta,
            active_commands=new_active_count,
        )
    
    
    def get_all_workers(self, *, unread: Optional[Set[str]] = None) -> Dict[str, WorkerInfo]:
        """Get information about all registered workers.

        Lists each scope's registered set (the unprefixed one, then every
        tenant's) then ``HGETALL`` each registration in one pipeline. Empty
        hashes are skipped and dropped from their membership set. Does not
        scan the keyspace. A seat gets its tenant's and the platform's
        workers from the published rosters instead.

        A tenant whose Valkey does not answer is left out, so one failed
        host does not stop the listing for the rest. Its workers may still
        run: pass a set as ``unread`` to be told which tenants those are
        before acting on what is missing here.
        """
        return self._workers_in(None, unread)

    def get_tenant_workers(self, tenant_id: Optional[str]) -> Dict[str, WorkerInfo]:
        """The registered workers routing may use for ``tenant_id``: its own and the platform's (``tenant_scopes``).

        What ``get_all_workers`` answers for the tenant, read from two
        scopes instead of every tenant's: a seat start and its publish read
        this, so their cost does not grow with the fleet. Blank seats
        (unprefixed, unassigned) are among the rows.
        """
        return self._workers_in(self.tenant_scopes(tenant_id))

    def _workers_in(self, scopes: Optional[List[str]], unread: Optional[Set[str]] = None) -> Dict[str, WorkerInfo]:
        view = self._seat_view()
        if view is not None:
            return dict(view[0])
        return {worker_id: info for rows in self._all_workers_by_scope(scopes, unread).values()
                for worker_id, info in rows.items()}

    def _all_workers_by_scope(self, scopes: Optional[List[str]] = None,
                              unread: Optional[Set[str]] = None) -> Dict[str, Dict[str, WorkerInfo]]:
        """Every registered worker in ``scopes`` (every fleet scope when None), by the scope its row was listed from
        (fleet maintenance acts in that scope).

        Every scope that was read is there, one with no worker as an empty
        dict; one that was not read (its Valkey sleeps or does not answer)
        is not, so maintenance that acts on what is missing takes its
        scopes from here.
        """
        sets = self._fleet_sets(self.registered_set, "worker_listing", scopes, unread)
        members = [(scope, worker_id) for scope, ids in sets for worker_id in ids]
        logger.debug(
            "worker_readiness_get_all_workers_members",
            members_count=len(members),
            members_preview=[worker_id for _scope, worker_id in members[:50]],
        )

        from motet.core.distributed.tenant_valkey_sleep import is_asleep_error

        keys = [self.registration_key(worker_id, scope) for scope, worker_id in members]
        hashes = self._hgetall_many(keys, what="worker_listing" if scopes is None else "")

        by_scope: Dict[str, Dict[str, WorkerInfo]] = {scope: {} for scope, _ids in sets}
        stale: Dict[str, List[str]] = {}
        for (scope, worker_id), key, data in zip(members, keys, hashes):
            if isinstance(data, TenantNotRead):
                # Its Valkey went between the two reads: nothing is known of this scope.
                by_scope.pop(scope, None)
                if unread is not None and not is_asleep_error(data):
                    unread.add(scope)
                continue
            try:
                if not data:
                    stale.setdefault(scope, []).append(worker_id)
                    continue

                if _is_partial_registration(data):
                    # A late field write after the row was retired (a seat's
                    # tool-count update racing its hibernate): not a worker.
                    logger.warning("worker_info_corrupted_or_partial", worker_id=worker_id,
                                   available_fields=sorted(data)[:50])
                    self._delete_corrupt_registration(worker_id, scope)
                    continue
                decoded_data = dict(data)
                self._convert_worker_data_types(decoded_data)
                by_scope.setdefault(scope, {})[worker_id] = WorkerInfo.from_dict(decoded_data)
            except Exception as e:
                # One line, no traceback: this runs on every dispatch, and a
                # rendered traceback per row blocked the platform loop ~0.4 s.
                logger.warning(
                    "worker_readiness_load_worker_failed",
                    redis_key=key,
                    error=str(e)[:300],
                    error_type=type(e).__name__,
                )
                continue

        for scope, stale_ids in stale.items():
            self._forget_worker_membership(scope, *stale_ids)

        return by_scope
    
    def _convert_worker_data_types(self, data: Dict[str, Any]) -> None:
        """Convert string values from Redis to appropriate types for WorkerInfo"""
        # Convert numeric fields
        numeric_fields = [
            'active_commands', 'max_concurrency', 'tool_count', 'mcp_tool_count',
            'startup_time', 'last_heartbeat', 'warmup_duration_ms'
        ]
        
        for field in numeric_fields:
            if field in data and isinstance(data[field], str):
                try:
                    if field in ['startup_time', 'last_heartbeat']:
                        data[field] = float(data[field])
                    else:
                        data[field] = int(data[field])
                except (ValueError, TypeError):
                    # Keep as string if conversion fails
                    pass
        
        # Convert boolean fields
        boolean_fields = ['warmup_completed']
        for field in boolean_fields:
            if field in data and isinstance(data[field], str):
                data[field] = parse_flag(data[field])
        
        # Convert JSON fields
        json_fields = ['serves', 'implements']
        for field in json_fields:
            if field in data and isinstance(data[field], str):
                try:
                    data[field] = json.loads(data[field])
                except (json.JSONDecodeError, TypeError):
                    pass
    
    def remove_worker(self, worker_id: str, tenant_id: Optional[str] = None) -> None:
        """Remove worker from registry"""
        self._remove_in_scope(worker_id, self.scope_of(worker_id, tenant_id))

    def remove_worker_in_scope(self, worker_id: str, scope: str) -> None:
        """Remove ``worker_id``'s row from ``scope`` (a tenant, or "" for the unprefixed rows), where a listing found it.

        For fleet maintenance that read the row with ``all_workers_by_scope``:
        a seat whose record is gone has no tenant ``scope_of`` could find, so
        only the listing knows where its row is.
        """
        self._remove_in_scope(worker_id, scope)

    def all_workers_by_scope(self) -> Dict[str, Dict[str, WorkerInfo]]:
        """Every registered worker by the scope its row is in ("" for the unprefixed rows); fleet maintenance only."""
        return self._all_workers_by_scope()

    def _remove_in_scope(self, worker_id: str, scope: str) -> None:
        self.redis_client.delete(self.registration_key(worker_id, scope), self.tools_key(worker_id, scope))
        self._forget_worker_membership(scope, worker_id)
        logger.info("worker_removed", worker_id=worker_id)
    
    
    def get_readiness_stats(self) -> Dict[str, Any]:
        """Get overall system readiness statistics with validation"""
        # IMPROVEMENT 2: Validate data consistency before returning stats
        # (fleet maintenance: a seat only reads its roster).
        validation_stats = self._validate_ready_workers_set() if self._seat_view() is None else {}
        
        all_workers = self.get_all_workers()
        ready_workers = self.get_ready_workers()
        
        state_counts: Dict[str, int] = {}
        for worker_info in all_workers.values():
            state = worker_info.state.value
            state_counts[state] = state_counts.get(state, 0) + 1
        
        total_capacity = sum(w.max_concurrency for w in all_workers.values())
        active_commands = sum(w.active_commands for w in all_workers.values())
        
        stats = {
            'total_workers': len(all_workers),
            'ready_workers': len(ready_workers),
            'state_distribution': state_counts,
            'total_capacity': total_capacity,
            'active_commands': active_commands,
            'utilization_percent': (active_commands / total_capacity * 100) if total_capacity > 0 else 0,
            'average_tools_per_worker': sum(w.tool_count for w in all_workers.values()) / len(all_workers) if all_workers else 0
        }
        
        # Include validation info if there were fixes applied
        if validation_stats.get("validation_fixed"):
            stats['_validation_applied'] = True
            stats['_validation_stats'] = validation_stats
        
        return stats
    
    def wait_for_ready_workers(self,
                                   min_workers: int = 1,
                                   timeout_seconds: int = 30) -> bool:
        """Wait for at least ``min_workers`` ready workers."""
        start_time = time.time()
        
        while time.time() - start_time < timeout_seconds:
            ready_workers = self.get_ready_workers()
            
            if len(ready_workers) >= min_workers:
                return True
            
            worker_sleep(1)  # Check every second
        
        return False
    
    # Private methods
    
    def _read_active_commands(self, redis_client: Any, worker_key: str) -> int:
        """Live slot count from the registration hash (HINCRBY source of truth)."""
        raw = redis_client.hget(worker_key, "active_commands")
        if raw is None:
            return 0
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8")
        try:
            return max(0, int(raw))
        except (TypeError, ValueError):
            return 0

    def _store_worker_info(
        self,
        worker_info: WorkerInfo,
        *,
        scope: str,
        preserve_active_commands: bool = True,
        fields: Optional[Iterable[str]] = None,
    ) -> None:
        """Store worker information in Redis with enhanced TTL using UnifiedRedisManager.

        ``preserve_active_commands`` (default True) omits the field so a
        read-modify-write cannot clobber HINCRBY occupancy. Register is the
        only caller that writes the counter (initializes to 0).

        ``fields`` names the only fields written. Every updater passes the
        fields it owns: the row was read before the change, and writing it
        all back would put back what another writer changed in between (a
        claim's ``assigned_tenant_id`` reverted to ``unassigned``). Only
        register writes the whole row.
        """
        from .redis_manager import store_structured_data_sync
        
        key = self.registration_key(worker_info.worker_id, scope)
        data = worker_info.to_dict()
        if preserve_active_commands:
            data.pop("active_commands", None)
        if fields is not None:
            wanted = set(fields)
            data = {name: value for name, value in data.items() if name in wanted}
        logger.debug(
            "worker_info_store_start",
            redis_key=key,
            worker_id=worker_info.worker_id,
            fields=list(data.keys())[:50],
        )
        
        try:
            # Use standardized Redis manager method for consistent data storage
            store_structured_data_sync("worker_readiness", key, data, format_type="hash")
            logger.debug("worker_info_store_success", redis_key=key, worker_id=worker_info.worker_id)
            
            # IMPROVEMENT 3: Enhanced TTL - longer for worker info keys
            # Use 5x heartbeat interval to allow for sleep scenarios (10 minutes)
            # This provides resilience against laptop sleep/wake cycles
            enhanced_ttl = self.WORKER_HEARTBEAT_TTL * 5  # 120 * 5 = 600 seconds (10 minutes)
            self.redis_client.expire(key, enhanced_ttl)
            self._mark_registered(self.redis_client, worker_info.worker_id, scope)
            self._own_row_changed()
            self._roster_changed()
            logger.debug(
                "worker_info_store_ttl_set",
                redis_key=key,
                worker_id=worker_info.worker_id,
                ttl_seconds=enhanced_ttl,
            )
            
        except Exception as e:
            logger.error(
                "worker_info_store_failed",
                redis_key=key,
                worker_id=worker_info.worker_id,
                error=str(e),
                exc_info=True,
            )
            raise
    
    def _decode_worker_ids(self, raw_ids: Any) -> List[str]:
        """Normalize a Redis set (or empty) to worker id strings."""
        return [redis_text(member) for member in (raw_ids or [])]

    def _mark_registered(self, redis_client: Any, worker_id: str, scope: str) -> None:
        """Add a worker id to its scope's registered membership set."""
        redis_client.sadd(self.registered_set(scope), worker_id)

    def _delete_corrupt_registration(self, worker_id: str, scope: str) -> None:
        """Delete a bad registration hash and drop set membership."""
        self.redis_client.delete(self.registration_key(worker_id, scope), self.tools_key(worker_id, scope))
        self._forget_worker_membership(scope, worker_id)

    def _hgetall_many(self, keys: List[str], *, what: str = "") -> List[Any]:
        """Fetch many hashes, one non-transactional pipeline per Valkey (seat scopes span planes; ``what`` names a
        listing of every tenant, which goes on without one whose Valkey does not answer)."""
        from motet.core.distributed.plane_router import pipelined_by_valkey

        if not keys:
            return []
        return pipelined_by_valkey(self.redis_client, keys, lambda pipe, key: pipe.hgetall(key), what=what)

    def _forget_worker_membership(self, scope: str, *worker_ids: str) -> None:
        """Drop worker ids from their scope's ready and registered sets."""
        if not worker_ids:
            return
        self.redis_client.srem(self.ready_set(scope), *worker_ids)
        self.redis_client.srem(self.registered_set(scope), *worker_ids)
        self._own_row_changed()
        self._roster_changed()

    def _prune_set_missing_hashes(self, set_key: str, scope: str) -> None:
        """Remove set members whose registration hash (under ``scope``) no longer exists."""
        raw_ids = self.redis_client.smembers(set_key)
        if not raw_ids:
            return

        ids = self._decode_worker_ids(raw_ids)
        if not ids:
            return

        keys = [self.registration_key(decoded_id, scope) for decoded_id in ids]
        pipe = self.redis_client.pipeline(transaction=False)
        for key in keys:
            pipe.exists(key)
        flags = list(pipe.execute())
        stale_workers = [
            decoded_id
            for decoded_id, exists in zip(ids, flags)
            if not exists
        ]

        if stale_workers:
            self.redis_client.srem(set_key, *stale_workers)
            logger.debug(
                "worker_readiness_set_stale_entries_removed",
                set_key=set_key,
                stale_workers_count=len(stale_workers),
                stale_workers=stale_workers[:50],
            )
    
    def _cleanup_stale_worker_entries(self) -> None:
        """
        Remove worker IDs from ready and registered sets that have no
        corresponding registration hash.
        """
        from motet.core.distributed.tenant_valkey_sleep import skipped_tenant

        try:
            for scope in self.fleet_scopes():
                try:
                    self._prune_set_missing_hashes(self.ready_set(scope), scope)
                    self._prune_set_missing_hashes(self.registered_set(scope), scope)
                except Exception as exc:
                    if not skipped_tenant(exc, what="stale_worker_cleanup", tenant_id=scope):
                        raise
        except Exception as e:
            logger.warning("worker_readiness_stale_worker_cleanup_failed", error=str(e), exc_info=True)
    
    def _validate_ready_workers_set(self) -> Dict[str, Any]:
        """
        IMPROVEMENT 2: Validate set membership against actual worker data
        Returns validation statistics and fixes inconsistencies
        Uses distributed lock only for write operations (optimized)
        """
        try:
            by_scope = self._all_workers_by_scope()
            totals = {"ready_set_size": 0, "should_be_ready": 0, "missing_from_set": 0, "stale_in_set": 0}
            skipped = False
            # The scopes the listing read, never one it could not: that one's ready workers would all look stale.
            for scope in by_scope:
                # Read operations - no lock needed (Redis operations are atomic)
                ready_set_workers = set(
                    self._decode_worker_ids(self.redis_client.smembers(self.ready_set(scope)))
                )
                should_be_ready = {
                    worker_id for worker_id, worker_info in by_scope[scope].items()
                    if worker_info.state in [WorkerState.READY, WorkerState.ACCEPTING]
                }
                missing_from_set = should_be_ready - ready_set_workers
                stale_in_set = ready_set_workers - should_be_ready
                # Only acquire lock if we need to make changes
                if (missing_from_set or stale_in_set) and not self._apply_ready_set_fixes(
                    scope, missing_from_set, stale_in_set
                ):
                    skipped = True
                totals["ready_set_size"] += len(ready_set_workers)
                totals["should_be_ready"] += len(should_be_ready)
                totals["missing_from_set"] += len(missing_from_set)
                totals["stale_in_set"] += len(stale_in_set)
            if skipped:
                return {"error": "Could not acquire validation lock for write operations",
                        "validation_skipped": True, **totals}
            return {
                "total_workers": sum(len(rows) for rows in by_scope.values()),
                **totals,
                "validation_fixed": totals["missing_from_set"] + totals["stale_in_set"] > 0,
            }
            
        except Exception as e:
            logger.warning("worker_readiness_ready_workers_validation_failed", error=str(e), exc_info=True)
            return {"error": str(e)}
    
    def _apply_ready_set_fixes(self, scope: str, missing_from_set: set, stale_in_set: set) -> bool:
        """
        Apply fixes to ready workers set with distributed lock protection.
        Returns True if fixes were applied, False if lock could not be acquired.
        """
        from .redis_manager import acquire_distributed_lock_sync
        from .tenant_keys import scoped_lock_key

        # Acquire distributed lock only for write operations
        lock = acquire_distributed_lock_sync(
            "worker_readiness",
            scoped_lock_key(scope or None, "worker:readiness"),
            ttl_seconds=15  # Shorter TTL since we're only doing writes
        )
        
        if not lock:
            return False
        
        try:
            # Apply fixes under lock protection
            if missing_from_set:
                self.redis_client.sadd(self.ready_set(scope), *missing_from_set)
                logger.info(
                    "worker_readiness_ready_set_fixed_added_missing",
                    missing_count=len(missing_from_set),
                )
            
            if stale_in_set:
                self.redis_client.srem(self.ready_set(scope), *stale_in_set)
                logger.info(
                    "worker_readiness_ready_set_fixed_removed_stale",
                    stale_count=len(stale_in_set),
                )
            if missing_from_set or stale_in_set:
                self._roster_changed()
            return True
            
        except Exception as e:
            logger.warning("worker_readiness_ready_set_fix_failed", error=str(e), exc_info=True)
            return False
        finally:
            # Always release the distributed lock
            lock.release_sync()

    def _registration_key_is_live(self, worker_id: str, scope: str) -> bool:
        """True when heartbeat EXPIRE is still refreshing this registration.

        ``last_heartbeat`` is the worker's ``time.time()``. After a
        Firecracker restore that clock can lag the control plane by the
        snapshot age. Redis ``TTL`` uses server time, so a positive TTL
        means the process is still heartbeating.
        """
        ttl = self.redis_client.ttl(self.registration_key(worker_id, scope))
        try:
            return int(ttl) > 0
        except (TypeError, ValueError):
            return False

    def _cleanup_stale_workers(self):
        """Remove workers that haven't sent heartbeats recently.

        NOTE: Uses extended TTL (5x heartbeat interval) to match Redis key TTL.
        This prevents premature cleanup during laptop sleep scenarios.

        Lifecycle-managed states (STOPPED, STARTING, RESTARTING, TERMINATING) are
        excluded so we do not remove workers that are intentionally not heartbeating
        (e.g. stopped container, or container starting up). This prevents "all
        workers disappear" when starting a worker triggers a cleanup run that
        would otherwise remove workers based on stale heartbeat.

        A registration whose Redis key still has a positive TTL is live even
        when ``last_heartbeat`` looks old (guest clock lag after restore).
        """
        extended_ttl = self.WORKER_HEARTBEAT_TTL * 5  # 600 seconds (10 minutes)
        cutoff_time = time.time() - extended_ttl
        lifecycle_managed_states = {
            WorkerState.STOPPED,
            WorkerState.STARTING,
            WorkerState.RESTARTING,
            WorkerState.TERMINATING,
        }

        stale_workers = []
        for scope, rows in self._all_workers_by_scope().items():
            for worker_id, worker_info in rows.items():
                if worker_info.state in lifecycle_managed_states:
                    continue
                if worker_info.last_heartbeat <= 0:
                    continue
                if worker_info.last_heartbeat >= cutoff_time:
                    continue
                if self._registration_key_is_live(worker_id, scope):
                    continue
                stale_workers.append((worker_id, scope))

        for worker_id, scope in stale_workers:
            self._remove_in_scope(worker_id, scope)

        if stale_workers:
            logger.info("worker_readiness_stale_workers_cleaned", stale_workers_count=len(stale_workers))


def worker_scope(worker_id: str, tenant_id: Optional[str] = None, *, redis_client: Any = None) -> str:
    """The tenant ``worker_id``'s rows and command stream are under; "" for the unprefixed (platform) ones.

    ``tenant_id`` is the tenant the caller works in (a command's, a seat's):
    the worker is that tenant's seat or a platform one. This process's own
    keys follow its assignment, and the platform role's lanes are the
    platform's. A seat reaches only its own tenant's seats. A fleet process
    takes the tenant the published roster groups put the worker in (no
    round trip: the router just read them); a worker in no group (a blank,
    a seat being claimed) is where its registration is: under ``tenant_id``
    or the seat registry's tenant for it, else unprefixed.
    """
    from motet.core.workers.worker_assignment import get_worker_assignment, roster_tenant, serves_whole_fleet
    from motet.core.workers.worker_utils import PLATFORM_TARGET, get_worker_id

    wid = (worker_id or "").strip()
    if not wid or wid == PLATFORM_TARGET:
        return ""
    if wid == get_worker_id():
        return seat_scope(get_worker_assignment())
    reader = _SEAT_STATE["reader"]
    group = reader.group_of(wid) if reader is not None else None
    if group is not None:
        from .tenant_roster import PLATFORM_GROUP

        return "" if group == PLATFORM_GROUP else seat_scope(group)
    if not serves_whole_fleet():
        return seat_scope(roster_tenant())
    candidate = seat_scope(tenant_id)
    if not candidate:
        from .worker_tenancy import record_tenant

        candidate = seat_scope(record_tenant(wid))
    if not candidate:
        return ""
    client = redis_client if redis_client is not None else get_sync_redis_client("worker_readiness")
    if client.exists(worker_registration_key(candidate, wid)):
        return candidate
    if client.exists(worker_registration_key("", wid)):
        return ""
    return candidate


def worker_stream_for(worker_id: str, tenant_id: Optional[str] = None, *, redis_client: Any = None) -> str:
    """``worker_id``'s command stream (``[{tenant}:]worker.{id}``); ``tenant_id`` as for ``worker_scope``."""
    from .tenant_keys import worker_stream_name

    return worker_stream_name(worker_scope(worker_id, tenant_id, redis_client=redis_client), worker_id)


def command_stream_for(command: Any, worker_id: str) -> str:
    """The stream of the worker ``command`` was routed to, as the command's tenant sees it."""
    return worker_stream_for(worker_id, getattr(getattr(command, "distributed_context", None), "tenant_id", None))


# Global service instance
_readiness_service: Optional[WorkerReadinessService] = None


# Process-wide routing state (see the service's ``_roster_reader`` /
# ``_own_worker_id``). reader: the tenant_roster.RosterReader (group copies);
# fleet: (read at, workers), the full-roster copy a fleet process routes from
# until a publisher has published.
_SEAT_STATE: Dict[str, Any] = {"reader": None, "own_worker_id": None, "fleet": None}
_FLEET_COPY_SECONDS = 2.0


def get_readiness_service() -> WorkerReadinessService:
    """Get or create the global worker readiness service (synchronous)"""
    global _readiness_service
    
    if _readiness_service is None:
        # Use unified Redis manager - completely synchronous initialization!
        _readiness_service = WorkerReadinessService()
    
    return _readiness_service


# --- snapshot hygiene (ADR-0154 obligation 4) ---
from motet.core.distributed.snapshot_state import register_snapshot_unsafe  # noqa: E402


def _drop_for_snapshot() -> bool:
    """Forget the service and the seat's view state; the next use rebuilds them.

    The woken seat has a new worker id: its own row is the one it registers
    after the wake, not the one it had before the cut.
    """
    global _readiness_service
    service, _readiness_service = _readiness_service, None
    had_state = any(value is not None for value in _SEAT_STATE.values())
    _SEAT_STATE.update(reader=None, own_worker_id=None, fleet=None)
    return service is not None or had_state


register_snapshot_unsafe("readiness_service", _drop_for_snapshot)
